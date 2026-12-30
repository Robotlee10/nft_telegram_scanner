import asyncio
import logging
import os
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from eth_abi.abi import decode, encode
from eth_typing import ChecksumAddress
from hexbytes import HexBytes
from web3 import Web3


ERC721_TRANSFER = HexBytes(
    "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
)
ERC1155_TRANSFER_SINGLE = HexBytes(
    "0xc3d58168c5ae7397731d063d5bbf3d657854427343f4c083240f7aacaa2d0f62"
)
ERC1155_TRANSFER_BATCH = HexBytes(
    "0x4a39dc06d4c0dbc64b70af90fd698a233a518aa5d07e595d983b8c0526c8f7fb"
)
ERC20_TRANSFER = HexBytes(
    "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
)
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
SUMMARY_INTERVAL = 24 * 60 * 60
# eth_getLogs range per query. Free/public RPCs commonly reject ranges
# far smaller than the old 100,000; _scan_range halves this on limit errors.
INITIAL_BLOCK_RANGE = 5_000
# When there is no checkpoint and no history API key, only scan this many
# recent blocks instead of from block 0 (which is tens of millions of
# blocks and thousands of getLogs calls). Override with
# NFT_HISTORY_START_BLOCK for an exact start, or set ETHERSCAN_API_KEY to
# load the wallet's full NFT history from the history API instead.
try:
    INITIAL_SCAN_BLOCKS = int(os.getenv("NFT_INITIAL_SCAN_BLOCKS", "500000"))
except ValueError:
    INITIAL_SCAN_BLOCKS = 500_000
HISTORY_API_URL = "https://api.etherscan.io/v2/api"
HISTORY_API_PAGE_SIZE = 1000
logger = logging.getLogger(__name__)


class LogQueryLimitError(RuntimeError):
    pass


class NftChainMonitor:
    def __init__(
        self,
        web3: Web3,
        wallet_address: str,
        database_path: str | Path,
        telegram_service: Any,
        chain_name: str = "BNB Chain",
        explorer_base_url: str = "https://bscscan.com",
    ):
        self.web3 = web3
        self.wallet_address = web3.to_checksum_address(wallet_address)
        self.wallet_lower = self.wallet_address.lower()
        self.wallet_topic = HexBytes("0x" + self.wallet_lower[2:].zfill(64))
        self.database_path = str(database_path)
        self.telegram_service = telegram_service
        self.chain_name = chain_name
        self.explorer_base_url = explorer_base_url.rstrip("/")
        self.token_metadata: dict[str, tuple[str, int]] = {}
        self._scan_lock = asyncio.Lock()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=30.0)
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def initialize(self) -> None:
        connection = self._connect()
        try:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS nft_chain_monitor_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS nft_chain_holdings (
                    contract_address TEXT NOT NULL,
                    token_id TEXT NOT NULL,
                    nft_standard TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    PRIMARY KEY (contract_address, token_id, nft_standard)
                );
                """
            )
            connection.commit()
        finally:
            connection.close()

    def _get_state(self, key: str) -> str | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT value FROM nft_chain_monitor_state WHERE key = ?", (key,)
            ).fetchone()
            return row[0] if row else None
        finally:
            connection.close()

    def _set_state(self, key: str, value: str) -> None:
        connection = self._connect()
        try:
            connection.execute(
                """
                INSERT INTO nft_chain_monitor_state (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )
            connection.commit()
        finally:
            connection.close()

    def _query_logs(self, from_block: int, to_block: int) -> list:
        queries = (
            [ERC721_TRANSFER, self.wallet_topic],
            [ERC721_TRANSFER, None, self.wallet_topic],
            [ERC1155_TRANSFER_SINGLE, None, self.wallet_topic],
            [ERC1155_TRANSFER_SINGLE, None, None, self.wallet_topic],
            [ERC1155_TRANSFER_BATCH, None, self.wallet_topic],
            [ERC1155_TRANSFER_BATCH, None, None, self.wallet_topic],
        )
        logs = []
        seen: set[tuple[str, int]] = set()
        for topics in queries:
            result = self.web3.eth.get_logs(
                {
                    "fromBlock": from_block,
                    "toBlock": to_block,
                    "topics": topics,
                }
            )
            for log in result:
                key = (bytes(log["transactionHash"]).hex(), int(log["logIndex"]))
                if key not in seen:
                    logs.append(log)
                    seen.add(key)
        logs.sort(key=lambda log: (int(log["blockNumber"]), int(log["logIndex"])))
        return logs

    def _parse_log(self, log: Any) -> list[tuple[str, str, str, int]]:
        topics = log["topics"]
        event_signature = HexBytes(topics[0])
        contract = self.web3.to_checksum_address(log["address"])

        if event_signature == ERC721_TRANSFER:
            if len(topics) != 4:
                # ERC-20 Transfer has the same topic signature but only
                # 3 topics (no token ID). It is not an NFT movement;
                # skipping it is essential, otherwise one ERC-20
                # transfer stalls the holdings scan forever.
                return []
            sender = self._topic_address(topics[1])
            recipient = self._topic_address(topics[2])
            token_id = str(int.from_bytes(bytes(topics[3]), "big"))
            return [(contract, token_id, "ERC-721", self._wallet_delta(sender, recipient))]

        if event_signature == ERC1155_TRANSFER_SINGLE:
            if len(topics) < 4:
                logger.warning("Skipping malformed ERC-1155 TransferSingle log.")
                return []
            sender = self._topic_address(topics[2])
            recipient = self._topic_address(topics[3])
            token_id, quantity = decode(
                ["uint256", "uint256"], bytes(log["data"])
            )
            delta = self._wallet_delta(sender, recipient)
            return [(contract, str(token_id), "ERC-1155", delta * int(quantity))]

        if event_signature == ERC1155_TRANSFER_BATCH:
            if len(topics) < 4:
                logger.warning("Skipping malformed ERC-1155 TransferBatch log.")
                return []
            sender = self._topic_address(topics[2])
            recipient = self._topic_address(topics[3])
            token_ids, quantities = decode(
                ["uint256[]", "uint256[]"], bytes(log["data"])
            )
            delta = self._wallet_delta(sender, recipient)
            return [
                (contract, str(token_id), "ERC-1155", delta * int(quantity))
                for token_id, quantity in zip(token_ids, quantities, strict=True)
            ]

        return []

    def _wallet_delta(self, sender: str, recipient: str) -> int:
        delta = 0
        if recipient.lower() == self.wallet_lower:
            delta += 1
        if sender.lower() == self.wallet_lower:
            delta -= 1
        return delta

    @staticmethod
    def _topic_address(topic: Any) -> str:
        return "0x" + bytes(topic).hex()[-40:]

    def _apply_logs(self, logs: list, scanned_to: int) -> None:
        connection = self._connect()
        try:
            with connection:
                for log in logs:
                    for contract, token_id, standard, delta in self._parse_log(log):
                        if delta == 0:
                            continue
                        row = connection.execute(
                            """
                            SELECT quantity FROM nft_chain_holdings
                            WHERE contract_address = ? AND token_id = ? AND nft_standard = ?
                            """,
                            (contract.lower(), token_id, standard),
                        ).fetchone()
                        current = int(row[0]) if row else 0
                        updated = max(0, current + delta)
                        if updated == 0:
                            connection.execute(
                                """
                                DELETE FROM nft_chain_holdings
                                WHERE contract_address = ? AND token_id = ? AND nft_standard = ?
                                """,
                                (contract.lower(), token_id, standard),
                            )
                        else:
                            connection.execute(
                                """
                                INSERT INTO nft_chain_holdings
                                    (contract_address, token_id, nft_standard, quantity)
                                VALUES (?, ?, ?, ?)
                                ON CONFLICT(contract_address, token_id, nft_standard)
                                DO UPDATE SET quantity = excluded.quantity
                                """,
                                (contract.lower(), token_id, standard, str(updated)),
                            )
                connection.execute(
                    """
                    INSERT INTO nft_chain_monitor_state (key, value)
                    VALUES ('last_scanned_block', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (str(scanned_to),),
                )
        finally:
            connection.close()

    def _get_holdings(self) -> list[tuple[str, str, str, str]]:
        connection = self._connect()
        try:
            return connection.execute(
                """
                SELECT contract_address, token_id, nft_standard, quantity
                FROM nft_chain_holdings
                ORDER BY contract_address, token_id
                """
            ).fetchall()
        finally:
            connection.close()

    def _get_erc20_payment_logs(self, receipt: Any) -> list[tuple[str, int]]:
        wallet_topic = self.wallet_topic.hex().lower().removeprefix("0x")
        payment_logs = []
        for log in receipt.get("logs", []):
            topics = log.get("topics", [])
            if len(topics) != 3 or HexBytes(topics[0]) != ERC20_TRANSFER:
                continue
            recipient = bytes(topics[2]).hex().lower()
            sender = bytes(topics[1]).hex().lower()
            amount = int.from_bytes(bytes(log["data"]), "big")
            if recipient.endswith(wallet_topic) and not sender.endswith(wallet_topic) and amount:
                payment_logs.append(
                    (
                        self.web3.to_checksum_address(log["address"]),
                        amount,
                    )
                )
        return payment_logs

    def _token_details(self, token_address: str) -> tuple[str, int]:
        token_key = token_address.lower()
        if token_key in self.token_metadata:
            return self.token_metadata[token_key]

        checksum_token_address: ChecksumAddress = self.web3.to_checksum_address(
            token_address
        )
        contract = self.web3.eth.contract(
            address=checksum_token_address,
            abi=[
                {
                    "inputs": [],
                    "name": "symbol",
                    "outputs": [{"type": "string"}],
                    "stateMutability": "view",
                    "type": "function",
                },
                {
                    "inputs": [],
                    "name": "decimals",
                    "outputs": [{"type": "uint8"}],
                    "stateMutability": "view",
                    "type": "function",
                },
            ],
        )
        try:
            symbol = contract.functions.symbol().call()
            decimals = int(contract.functions.decimals().call())
            if not isinstance(symbol, str):
                raise ValueError("ERC-20 symbol did not return a string.")
        except Exception:
            logger.warning("Could not read payment-token metadata for %s.", token_address)
            symbol, decimals = token_address, 0
        self.token_metadata[token_key] = symbol, decimals
        return symbol, decimals

    def _payment_description(self, payment_logs: list[tuple[str, int]]) -> str:
        descriptions = []
        for token_address, amount in payment_logs:
            symbol, decimals = self._token_details(token_address)
            if decimals:
                token_amount = Decimal(amount) / Decimal(10**decimals)
                amount_text = f"{format(token_amount, f',.{min(decimals, 8)}f')} {symbol}"
            else:
                amount_text = f"{amount} units of {symbol}"
            descriptions.append(
                f"{amount_text} (<code>{token_address}</code>)"
            )
        if not descriptions:
            return ""
        return (
            "\nPossible sale proceeds transferred to this wallet in the same transaction: "
            + ", ".join(descriptions)
            + ". This is payment evidence, not definitive proof of a marketplace sale."
        )

    def _find_payment_logs(self, transaction_hash: Any) -> list[tuple[str, int]]:
        receipt = self.web3.eth.get_transaction_receipt(transaction_hash)
        if receipt is None or receipt.get("status") != 1:
            return []
        return self._get_erc20_payment_logs(receipt)

    async def _notify_movements(self, logs: list) -> None:
        for log in logs:
            parsed = self._parse_log(log)
            transaction_hash = log["transactionHash"]
            transaction_link = (
                f"{self.explorer_base_url}/tx/0x{bytes(transaction_hash).hex()}"
            )
            for contract, token_id, standard, delta in parsed:
                if not delta:
                    continue
                direction = "received" if delta > 0 else "sent"
                payment_note = ""
                if delta < 0:
                    try:
                        payment_logs = await asyncio.to_thread(
                            self._find_payment_logs, transaction_hash
                        )
                        payment_note = self._payment_description(payment_logs)
                    except Exception:
                        logger.exception(
                            "Could not inspect payment logs for NFT transaction %s.",
                            transaction_link,
                        )
                await self.telegram_service.send_message(
                    f"🎨 <b>NFT {direction} on {self.chain_name}</b>\n"
                    f"<b>Standard:</b> {standard}\n"
                    f"<b>Collection:</b> <code>{contract}</code>\n"
                    f"<b>Token ID:</b> <code>{token_id}</code>\n"
                    f"<b>Quantity:</b> {abs(delta)}"
                    f"{payment_note}\n"
                    f"<b>Transaction:</b> {transaction_link}"
                )

    async def _send_holdings_summary(self, initial: bool) -> None:
        holdings = self._get_holdings()
        if not holdings:
            text = (
                f"📊 <b>{'Initial' if initial else 'Daily'} on-chain NFT check complete</b>\n"
                f"No ERC-721/ERC-1155 NFTs were found for <code>{self.wallet_address}</code> "
                f"on {self.chain_name}."
            )
            await self.telegram_service.send_message(text)
            return

        header = [
            f"📊 <b>{'Initial' if initial else 'Daily'} on-chain NFT holdings "
            f"({len(holdings)} token IDs)</b>",
            f"<b>Wallet:</b> <code>{self.wallet_address}</code>",
            "<i>On-chain holdings only; this report does not include marketplace floor prices.</i>",
        ]
        messages = []
        current = "\n".join(header)
        for contract, token_id, standard, quantity in holdings:
            line = (
                f"• {standard} <code>{contract}</code> token "
                f"<code>{token_id}</code> × {quantity}"
            )
            if len(current) + len(line) + 1 > 3500:
                messages.append(current)
                current = f"📊 <b>Holdings (continued)</b>\n{line}"
            else:
                current += f"\n{line}"
        if current:
            messages.append(current)
        for message in messages:
            await self.telegram_service.send_message(message)

    async def scan_now(self) -> dict[str, int]:
        self.initialize()
        async with self._scan_lock:
            latest_block = await asyncio.to_thread(lambda: self.web3.eth.block_number)
            last_scanned = self._get_state("last_scanned_block")
            completed_initial_scan = self._get_state("initial_scan_complete") == "1"
            if last_scanned is None and not completed_initial_scan:
                # First run: prefer the history API (full wallet history
                # in a few paginated calls) when a key is configured.
                if os.getenv("BSC_HISTORY_API_KEY") or os.getenv("ETHERSCAN_API_KEY"):
                    try:
                        logs = await self._query_history_api(0, latest_block)
                        self._apply_logs(logs, latest_block)
                        self._set_state("initial_scan_complete", "1")
                        return {
                            "start_block": 0,
                            "end_block": latest_block,
                            "scanned_blocks": latest_block + 1,
                            "holding_count": len(self._get_holdings()),
                            "initial_scan_completed": 1,
                            "initial_scan_complete": 1,
                        }
                    except Exception as error:
                        logger.warning(
                            "History API initial scan failed (%s); falling "
                            "back to a bounded recent-block scan.",
                            error,
                        )
                start_env = os.getenv("NFT_HISTORY_START_BLOCK")
                if start_env and start_env.isdigit():
                    first_block = int(start_env)
                else:
                    first_block = max(0, latest_block - INITIAL_SCAN_BLOCKS)
                    logger.warning(
                        "No history API key: initial holdings scan starts "
                        "at block %s (last %s blocks). NFTs received before "
                        "that will not be listed. Set ETHERSCAN_API_KEY or "
                        "NFT_HISTORY_START_BLOCK for a fuller history.",
                        first_block,
                        INITIAL_SCAN_BLOCKS,
                    )
                last_scanned_block = first_block - 1
                self._set_state("last_scanned_block", str(last_scanned_block))
            else:
                last_scanned_block = int(last_scanned) if last_scanned is not None else -1
            start_block = last_scanned_block + 1

            while last_scanned_block < latest_block:
                try:
                    logs, scanned_to = await self._scan_range(
                        last_scanned_block + 1, latest_block
                    )
                except LogQueryLimitError:
                    logger.warning(
                        "RPC log-result limit persists for a single block; "
                        "falling back to the BNB Chain NFT transfer history API."
                    )
                    logs = await self._query_history_api(
                        last_scanned_block + 1, latest_block
                    )
                    scanned_to = latest_block
                self._apply_logs(logs, scanned_to)
                last_scanned_block = scanned_to
                if completed_initial_scan:
                    try:
                        await self._notify_movements(logs)
                    except Exception:
                        logger.exception(
                            "NFT movement notification failed; holdings "
                            "checkpoint was still saved."
                        )
                await self._send_progress(last_scanned_block, latest_block)

            initial_scan_completed = not completed_initial_scan
            if initial_scan_completed:
                self._set_state("initial_scan_complete", "1")

            return {
                "start_block": start_block,
                "end_block": latest_block,
                "scanned_blocks": max(0, latest_block - start_block + 1),
                "holding_count": len(self._get_holdings()),
                "initial_scan_completed": int(initial_scan_completed),
                "initial_scan_complete": int(
                    self._get_state("initial_scan_complete") == "1"
                ),
            }

    async def _query_history_api(self, start_block: int, end_block: int) -> list:
        api_key = os.getenv("BSC_HISTORY_API_KEY") or os.getenv("ETHERSCAN_API_KEY")
        if not api_key or api_key in {
            "YOUR_API_KEY",
            "replace-with-your-etherscan-api-key",
        }:
            raise RuntimeError(
                "The RPC provider rejected even a single-block log query and no "
                "history API key is configured. Set BSC_HISTORY_API_KEY or "
                "ETHERSCAN_API_KEY, or configure a BNB Chain RPC provider that "
                "supports eth_getLogs."
            )

        logs = []
        seen: set[tuple[str, int, str]] = set()
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            for action, standard in (
                ("tokennfttx", "ERC-721"),
                ("token1155tx", "ERC-1155"),
            ):
                page = 1
                while True:
                    try:
                        response = await client.get(
                            HISTORY_API_URL,
                            params={
                                "chainid": "56",
                                "module": "account",
                                "action": action,
                                "address": self.wallet_address,
                                "startblock": start_block,
                                "endblock": end_block,
                                "page": page,
                                "offset": HISTORY_API_PAGE_SIZE,
                                "sort": "asc",
                                "apikey": api_key,
                            },
                        )
                    except httpx.HTTPError as error:
                        raise RuntimeError(
                            "BNB Chain history API request failed "
                            f"({type(error).__name__})."
                        ) from None

                    if not response.is_success:
                        raise RuntimeError(
                            "BNB Chain history API returned HTTP "
                            f"{response.status_code}."
                        )
                    try:
                        payload = response.json()
                    except ValueError as error:
                        raise RuntimeError(
                            "BNB Chain history API returned invalid JSON."
                        ) from error

                    if not isinstance(payload, dict):
                        raise RuntimeError(
                            "BNB Chain history API returned an unexpected response."
                        )
                    result = payload.get("result")
                    response_message = (
                        f"{payload.get('message', '')} {result or ''}".lower()
                    )
                    if (
                        payload.get("status") == "0"
                        and "no transactions found" in response_message
                    ):
                        break
                    if payload.get("status") != "1" or not isinstance(result, list):
                        message = (
                            result
                            if isinstance(result, str)
                            else payload.get("message", "Unknown API error")
                        )
                        raise RuntimeError(
                            f"BNB Chain history API error for {action}: {message}"
                        )

                    for transfer in result:
                        normalized_log = self._history_transfer_to_log(
                            transfer, standard, seen
                        )
                        if normalized_log is not None:
                            logs.append(normalized_log)
                    if len(result) < HISTORY_API_PAGE_SIZE:
                        break
                    page += 1

        logs.sort(
            key=lambda log: (int(log["blockNumber"]), int(log["logIndex"]))
        )
        return logs

    def _history_transfer_to_log(
        self,
        transfer: dict,
        standard: str,
        seen: set[tuple[str, int, str]],
    ) -> dict | None:
        try:
            contract = self.web3.to_checksum_address(transfer["contractAddress"])
            sender = self.web3.to_checksum_address(transfer["from"])
            recipient = self.web3.to_checksum_address(transfer["to"])
            token_id = int(transfer["tokenID"])
            quantity = int(transfer.get("tokenValue", "1"))
            block_number = int(transfer["blockNumber"])
            log_index = int(transfer["logIndex"])
            transaction_hash = HexBytes(transfer["hash"])
        except Exception as error:
            raise RuntimeError(
                "BNB Chain history API returned a malformed NFT transfer record."
            ) from error

        if token_id < 0 or quantity <= 0 or block_number < 0 or log_index < 0:
            raise RuntimeError(
                "BNB Chain history API returned invalid NFT transfer values."
            )

        identity = (transaction_hash.hex(), log_index, str(token_id))
        if identity in seen:
            return None
        seen.add(identity)

        sender_topic = HexBytes("0x" + sender[2:].lower().zfill(64))
        recipient_topic = HexBytes("0x" + recipient[2:].lower().zfill(64))
        if standard == "ERC-721":
            topics = [
                ERC721_TRANSFER,
                sender_topic,
                recipient_topic,
                HexBytes("0x" + format(token_id, "064x")),
            ]
            data = HexBytes("0x")
        else:
            topics = [
                ERC1155_TRANSFER_SINGLE,
                HexBytes("0x" + "0" * 64),
                sender_topic,
                recipient_topic,
            ]
            data = HexBytes(encode(["uint256", "uint256"], [token_id, quantity]))

        return {
            "address": contract,
            "topics": topics,
            "data": data,
            "blockNumber": block_number,
            "logIndex": log_index,
            "transactionHash": transaction_hash,
        }

    async def send_scan_report(self, scan: dict[str, int]) -> None:
        holdings = self._get_holdings()
        block_summary = (
            f"<b>Blocks scanned:</b> {scan['scanned_blocks']} "
            f"({scan['start_block']}–{scan['end_block']})\n"
            if scan["scanned_blocks"]
            else "<b>Blocks scanned:</b> No new blocks\n"
        )
        header = (
            "📊 <b>NFT scan complete</b>\n"
            f"<b>Wallet:</b> <code>{self.wallet_address}</code>\n"
            f"<b>Network:</b> {self.chain_name}\n"
            f"<b>Latest block:</b> {scan['end_block']}\n"
            f"{block_summary}"
            f"<b>NFT token IDs held:</b> {scan['holding_count']}\n"
            "<i>On-chain holdings only; floor prices are not included.</i>"
        )
        if not holdings:
            await self.telegram_service.send_message(
                f"{header}\n\nNo ERC-721/ERC-1155 holdings were found."
            )
            return

        messages = []
        current = header
        for contract, token_id, standard, quantity in holdings:
            line = (
                f"• {standard} <code>{contract}</code> token "
                f"<code>{token_id}</code> × {quantity}"
            )
            if len(current) + len(line) + 1 > 3500:
                messages.append(current)
                current = f"📊 <b>Holdings (continued)</b>\n{line}"
            else:
                current += f"\n{line}"
        if current:
            messages.append(current)
        for message in messages:
            await self.telegram_service.send_message(message)

    async def _send_progress(self, current: int, end: int) -> None:
        if current == 0 or current >= end or current % 1_000_000 < INITIAL_BLOCK_RANGE:
            logger.info(
                "NFT history scan for %s: block %s / %s.",
                self.wallet_address,
                current,
                end,
            )

    async def _scan_range(self, start: int, end: int) -> tuple[list, int]:
        range_size = min(INITIAL_BLOCK_RANGE, end - start + 1)
        while True:
            range_end = min(start + range_size - 1, end)
            try:
                logs = await asyncio.to_thread(self._query_logs, start, range_end)
                return logs, range_end
            except Exception as error:
                if not self._is_log_limit_error(error):
                    raise
                if range_size <= 1:
                    raise LogQueryLimitError(
                        "The BNB RPC provider rejected NFT log queries for a single "
                        f"block ({start}) even after splitting filters by NFT event and "
                        "wallet direction."
                    ) from error
                range_size = max(1, range_size // 2)
                logger.warning(
                    "BNB RPC log-result limit reached for blocks %s-%s; retrying with "
                    "a %s-block range.",
                    start,
                    range_end,
                    range_size,
                )

    @staticmethod
    def _is_log_limit_error(error: Exception) -> bool:
        message = str(error).lower()
        code = getattr(error, "code", None)
        if code == -32005:
            return True
        return any(
            phrase in message
            for phrase in (
                "limit exceeded",
                "too many results",
                "response size exceeded",
                "query returned more than",
                "block range is too wide",
                "block range too large",
            )
        )

    async def run(self) -> None:
        self.initialize()
        next_summary_at = 0.0
        logger.info(
            "Starting on-chain NFT monitor for %s (%s).",
            self.wallet_address,
            self.chain_name,
        )
        while True:
            try:
                scan = await self.scan_now()
                if scan["initial_scan_completed"]:
                    await self._send_holdings_summary(initial=True)
                    next_summary_at = time.monotonic() + SUMMARY_INTERVAL
                elif not scan["initial_scan_complete"]:
                    next_summary_at = 0.0
                elif next_summary_at == 0.0:
                    next_summary_at = time.monotonic() + SUMMARY_INTERVAL
                elif time.monotonic() >= next_summary_at:
                    await self._send_holdings_summary(initial=False)
                    next_summary_at = time.monotonic() + SUMMARY_INTERVAL
                await asyncio.sleep(15)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.error(
                    "On-chain NFT scan failed (%s); retrying after 60 seconds.",
                    error,
                )
                await asyncio.sleep(60)
