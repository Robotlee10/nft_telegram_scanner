"""Regression tests for the 2026-12-28 behaviour fixes.

Run: python -m unittest discover -s tests -v
No network, Telegram, wallet, or real credentials are used.
"""

import asyncio
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("TELEGRAM_CHAT_ID", "12345")
os.environ.setdefault(
    "MY_AGENTIC_WALLET", "0x1111111111111111111111111111111111111111"
)

import nft_telegram_scanner as scanner  # noqa: E402
import execution_worker as worker  # noqa: E402
from nft_chain_monitor import ERC721_TRANSFER, NftChainMonitor  # noqa: E402
from hexbytes import HexBytes  # noqa: E402
from web3 import Web3  # noqa: E402

AGENTIC = "0x1111111111111111111111111111111111111111"
CONTROL = "0x0000000000000000000000000000000000000001"
CONTRACT = "0x2222222222222222222222222222222222222222"


class SelectorTests(unittest.TestCase):
    def test_mint_selectors_match_signatures(self):
        special = {"mint(1)": "mint(uint256)", "mint(0)": "mint(uint256)"}
        for fn in scanner.MINT_FUNCTIONS:
            signature = special.get(fn["name"], fn["name"])
            expected = "0x" + Web3.keccak(text=signature).hex().removeprefix("0x")[:8]
            self.assertTrue(
                fn["data"].startswith(expected),
                f"{fn['name']} calldata {fn['data']} != selector {expected}",
            )
            self.assertEqual(
                worker.MINT_CALLDATA[fn["name"]], fn["data"],
                f"worker/scanner calldata mismatch for {fn['name']}",
            )

    def test_free_mint_selector_is_correct(self):
        self.assertEqual(worker.MINT_CALLDATA["freeMint()"], "0x5b70ea9f")

    def test_resolve_calldata_wallet_template(self):
        resolved = worker.resolve_calldata("0x6a627842{wallet}", AGENTIC)
        self.assertEqual(len(resolved), 2 + 8 + 64)
        self.assertTrue(resolved.endswith("11" * 20))


class RecipientTests(unittest.TestCase):
    def test_recipient_is_a_real_address(self):
        log = {
            "topics": [
                scanner.ERC721_TRANSFER_TOPIC,
                scanner.ZERO_ADDRESS_TOPIC,
                HexBytes("0x" + "00" * 12 + "ab" * 20),
                HexBytes("0x" + "00" * 31 + "01"),
            ]
        }
        recipient = scanner.get_mint_recipient(log)
        self.assertEqual(recipient, "0x" + "ab" * 20)
        self.assertEqual(len(recipient), 42)


class FakeEth:
    def __init__(self, behaviour):
        self.behaviour = behaviour  # fn(from_addr, data_hex) -> raise or None

    async def call(self, tx):
        self.behaviour(tx["from"], bytes(tx["data"]).hex())


class FakeW3:
    def __init__(self, behaviour):
        self.eth = FakeEth(behaviour)

    @staticmethod
    def to_checksum_address(address):
        return address

    @staticmethod
    def is_address(address):
        return Web3.is_address(address)


class MintAccessTests(unittest.IsolatedAsyncioTestCase):
    async def classify(self, behaviour):
        with patch.object(scanner, "w3_http", FakeW3(behaviour)), patch.object(
            scanner, "MY_AGENTIC_WALLET", AGENTIC
        ), patch.object(scanner, "CONTROL_WALLET_NO_ID", CONTROL):
            return await scanner.inspect_mint_access(CONTRACT)

    async def test_public_mint_is_classified_public_not_ignored(self):
        name, exclusive, _ = await self.classify(lambda frm, data: None)
        self.assertIsNotNone(name)
        self.assertFalse(exclusive)

    async def test_generic_control_failure_is_probable_exclusive(self):
        def behaviour(frm, data):
            if frm == CONTROL:
                raise Exception("execution reverted")

        name, exclusive, reason = await self.classify(behaviour)
        self.assertTrue(exclusive)
        self.assertIn("appears gated", reason)

    async def test_explicit_denial_is_exclusive(self):
        def behaviour(frm, data):
            if frm == CONTROL:
                raise Exception("not whitelisted")

        _, exclusive, reason = await self.classify(behaviour)
        self.assertTrue(exclusive)
        self.assertIn("explicit access denial", reason)

    async def test_no_simulating_function_returns_none(self):
        def behaviour(frm, data):
            raise Exception("execution reverted")

        name, exclusive, _ = await self.classify(behaviour)
        self.assertIsNone(name)
        self.assertFalse(exclusive)


class OwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_erc1155_does_not_block_candidate(self):
        contract = MagicMock()
        contract.functions.supportsInterface.return_value.call = AsyncMock(
            return_value=False
        )
        fake = FakeW3(lambda frm, data: None)
        fake.eth.contract = lambda address, abi: contract
        with patch.object(scanner, "w3_http", fake), patch.object(
            scanner, "MY_AGENTIC_WALLET", AGENTIC
        ):
            self.assertIs(await scanner.already_owns_nft(CONTRACT), False)


class ChainMonitorTests(unittest.IsolatedAsyncioTestCase):
    def make_monitor(self, tmp):
        monitor = NftChainMonitor.__new__(NftChainMonitor)
        monitor.web3 = Web3()
        monitor.wallet_address = AGENTIC
        monitor.wallet_lower = AGENTIC.lower()
        monitor.wallet_topic = HexBytes("0x" + AGENTIC[2:].zfill(64))
        monitor.database_path = str(Path(tmp) / "monitor.db")
        monitor.telegram_service = MagicMock()
        monitor.chain_name = "BNB Chain"
        monitor.explorer_base_url = "https://bscscan.com"
        monitor.token_metadata = {}
        monitor._scan_lock = asyncio.Lock()
        return monitor

    def test_erc20_transfer_log_is_skipped_not_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            monitor = self.make_monitor(tmp)
            erc20_log = {
                "address": CONTRACT,
                "topics": [
                    ERC721_TRANSFER,
                    HexBytes("0x" + "00" * 12 + "33" * 20),
                    HexBytes("0x" + "00" * 12 + "11" * 20),
                ],
                "data": HexBytes("0x" + "00" * 31 + "01"),
            }
            self.assertEqual(monitor._parse_log(erc20_log), [])

    async def test_initial_scan_is_bounded_without_api_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            monitor = self.make_monitor(tmp)
            latest = 60_000_000
            monitor.web3 = MagicMock()
            monitor.web3.eth.block_number = latest
            ranges = []

            async def fake_scan_range(start, end):
                ranges.append((start, end))
                return [], end

            monitor._scan_range = fake_scan_range
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ETHERSCAN_API_KEY", None)
                os.environ.pop("BSC_HISTORY_API_KEY", None)
                os.environ.pop("NFT_HISTORY_START_BLOCK", None)
                scan = await monitor.scan_now()
            self.assertGreaterEqual(ranges[0][0], latest - 500_000)
            self.assertEqual(scan["end_block"], latest)


class QueueRetryTests(unittest.TestCase):
    def test_blocked_retries_with_backoff_then_stops(self):
        status, count, delay = worker.retry_decision("blocked", 0)
        self.assertEqual((status, count, delay), ("pending", 1, 60.0))
        status, count, delay = worker.retry_decision("blocked", 2)
        self.assertEqual((status, count, delay), ("pending", 3, 240.0))
        status, count, delay = worker.retry_decision(
            "blocked", worker.MAX_MINT_RETRIES
        )
        self.assertEqual(status, "blocked")
        self.assertIsNone(delay)

    def test_success_and_failure_are_terminal(self):
        self.assertEqual(worker.retry_decision("success", 0)[0], "success")
        self.assertEqual(worker.retry_decision("failed", 0)[0], "failed")

    def test_init_db_resets_stuck_processing_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "mints.db"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE mints (id INTEGER PRIMARY KEY, "
                "contract_address TEXT, function_name TEXT, "
                "quality_score INTEGER, status TEXT, tx_hash TEXT, "
                "order_id TEXT, error_log TEXT, created_at TIMESTAMP, "
                "executed_at TIMESTAMP)"
            )
            conn.execute(
                "INSERT INTO mints VALUES (1, ?, 'mint()', 7, "
                "'processing', NULL, NULL, NULL, NULL, NULL)",
                (CONTRACT,),
            )
            conn.commit()
            conn.close()
            with patch.object(worker, "DB_FILE", str(db)):
                worker.init_db()
            conn = sqlite3.connect(db)
            status = conn.execute(
                "SELECT status FROM mints WHERE id = 1"
            ).fetchone()[0]
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(mints)")
            }
            conn.close()
            self.assertEqual(status, "pending")
            self.assertIn("retry_count", columns)
            self.assertIn("next_retry_at", columns)


class CandidatePipelineTests(unittest.IsolatedAsyncioTestCase):
    async def run_candidate(self, *, exclusive, score):
        alerts = []

        async def fake_alert(*args, **kwargs):
            alerts.append(kwargs)

        quality = {
            "passed_count": score,
            "score_str": f"{score}/7 checks",
            "score_checks": {f"c{i}": i < score for i in range(7)},
            "auto_mint_blockers": [],
            "details": {},
        }
        with patch.object(
            scanner, "verify_is_nft_contract",
            AsyncMock(return_value=(True, "ERC-721")),
        ), patch.object(
            scanner, "already_owns_nft", AsyncMock(return_value=False)
        ), patch.object(
            scanner, "inspect_mint_access",
            AsyncMock(return_value=("mint()", exclusive, "reason")),
        ), patch.object(
            scanner, "run_quality_checks", AsyncMock(return_value=dict(quality))
        ), patch.object(
            scanner, "inspect_mint_conditions",
            AsyncMock(return_value={"safe": True, "blockers": []}),
        ), patch.object(
            scanner, "get_local_record", return_value=None
        ), patch.object(
            scanner, "save_local_record"
        ), patch.object(
            scanner, "queue_auto_mint", return_value="not_eligible"
        ), patch.object(
            scanner, "send_telegram_alert", side_effect=fake_alert
        ), patch.object(
            scanner.asyncio, "sleep", AsyncMock()
        ):
            await scanner.process_contract_candidate(
                MagicMock(), CONTRACT, "0x" + "00" * 32
            )
        return alerts

    async def test_public_mint_above_alert_threshold_alerts(self):
        alerts = await self.run_candidate(exclusive=False, score=5)
        self.assertEqual(len(alerts), 1)
        self.assertFalse(alerts[0]["is_exclusive"])

    async def test_public_mint_below_alert_threshold_stays_quiet(self):
        alerts = await self.run_candidate(exclusive=False, score=2)
        self.assertEqual(alerts, [])

    async def test_exclusive_mint_always_alerts(self):
        alerts = await self.run_candidate(exclusive=True, score=2)
        self.assertEqual(len(alerts), 1)
        self.assertTrue(alerts[0]["is_exclusive"])


class ConfigTests(unittest.TestCase):
    def test_defaults_are_usable(self):
        self.assertTrue(scanner.BSC_WSS_URL.startswith("wss://"))
        self.assertTrue(scanner.BSC_HTTP_URL.startswith("https://"))
        self.assertEqual(scanner.AUTO_MINT_THRESHOLD, 4)

    def test_validate_config_flags_placeholders(self):
        with patch.object(scanner, "TELEGRAM_BOT_TOKEN", "YOUR_BOT_TOKEN"), \
            patch.object(scanner, "TELEGRAM_CHAT_ID", "YOUR_CHAT_ID"), \
            patch.object(scanner, "MY_AGENTIC_WALLET", "0xYourWallet"):
            problems = scanner.validate_config()
        self.assertEqual(len(problems), 3)


class QrDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_photo_rejection_falls_back_to_text_link(self):
        fake = MagicMock()
        fake.send_photo = AsyncMock(return_value={"ok": False, "description": "bad caption"})
        fake.send_message = AsyncMock(return_value={"ok": True})
        with patch.object(worker, "telegram_service", fake):
            delivered = await worker.send_qr_to_telegram(
                "https://example.com/signin?a=1&b=2", "qr123", "123456"
            )
        self.assertTrue(delivered)
        fake.send_message.assert_awaited_once()
        # URL must be HTML-escaped in the caption (& -> &amp;)
        caption = fake.send_photo.await_args.args[1]
        self.assertIn("a=1&amp;b=2", caption)


class QueueDedupTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_contract_events_queue_once(self):
        message = {
            "method": "eth_subscription",
            "params": {"result": {
                "address": CONTRACT,
                "transactionHash": "0x" + "00" * 32,
                "blockNumber": "0x1",
            }},
        }
        scanner._QUEUED_CANDIDATES.clear()
        scanner._PENDING_CANDIDATES = 0
        with patch.object(scanner, "get_local_record", return_value=None), \
            patch.object(
                scanner, "process_contract_candidate_logged",
                new=AsyncMock(),
            ) as process:
            for _ in range(50):
                scanner.queue_candidate_from_notification(MagicMock(), message)
            await asyncio.sleep(0.05)
        self.assertEqual(process.call_count, 1)
        self.assertEqual(scanner._PENDING_CANDIDATES, 1)
        scanner._QUEUED_CANDIDATES.clear()
        scanner._PENDING_CANDIDATES = 0


class LiveBugRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_alert_without_button_omits_reply_markup(self):
        captured = {}

        class FakeResponse:
            is_success = True
            status_code = 200

            @staticmethod
            def json():
                return {"ok": True}

        class FakeClient:
            async def post(self, url, json=None, timeout=None):
                captured.update(json or {})
                return FakeResponse()

        quality = {
            "passed_count": 5, "score_str": "5/7 checks",
            "score_checks": {}, "auto_mint_blockers": [],
            "details": {}, "required_checks": {},
        }
        await scanner.send_telegram_alert(
            FakeClient(), CONTRACT, "ERC-721", "mint()",
            "0x" + "00" * 32, quality, "exclusive",
            queue_status="queued", manual_mint_available=False,
        )
        self.assertNotIn("reply_markup", captured)

    async def test_numeric_pairing_code_is_accepted(self):
        responses = [
            {"status": "UNCONNECTED"},
            {
                "urlForWeb": "https://example.com/signin",
                "qrCodeId": "qr-1",
                "pairingCode": 654321,
            },
            {"status": "SUCCESS"},
            {"status": "CONNECTED"},
            {"addresses": [{"binanceChainId": "56", "address": AGENTIC}]},
        ]

        verify_args = []

        async def fake_run_baw(arguments, timeout=30.0):
            if arguments[:2] == ["auth", "verify"]:
                verify_args.extend(arguments)
            return responses.pop(0)

        async def fake_send_qr(*args, **kwargs):
            # Simulate the user replying with the app pairing code.
            worker.wallet_login_required.set()
            assert worker.submit_pairing_code("ab12cd")
            return True

        with patch.object(worker, "run_baw", side_effect=fake_run_baw), \
            patch.object(
                worker, "send_qr_to_telegram",
                new=AsyncMock(side_effect=fake_send_qr),
            ) as send_qr, \
            patch.object(worker, "clear_wallet_login_markers"):
            await worker.ensure_wallet_connected()
        self.assertEqual(send_qr.await_args.args[2], "654321")
        self.assertIn("--code", verify_args)
        self.assertIn("AB12CD", verify_args)


if __name__ == "__main__":
    unittest.main()
