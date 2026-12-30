#!/usr/bin/env python3
"""
execution_worker.py - Standalone Microservice Execution Worker (Pure Python 3.12)
Network: BNB Chain (BSC Mainnet - Chain ID 56)
Environment: Pterodactyl / Docker on bot-hosting.net
"""

import os
import re
import sys
import io
import html
import json
import time
import asyncio
import sqlite3
import logging
import shutil
import subprocess
from typing import Any, Optional, Tuple

import httpx
import qrcode
from hexbytes import HexBytes
from web3 import Web3
from dotenv import load_dotenv
import nft_telegram_scanner as nft_scanner
from nft_chain_monitor import NftChainMonitor
from telegram_nft_features import (
    TelegramNftFeatures,
    _preview_matches_mint,
    developer_mode_is_active,
)

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

# ==========================================
# CONFIGURATION & ENVIRONMENT VARIABLES
# ==========================================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
MY_AGENTIC_WALLET = os.getenv("MY_AGENTIC_WALLET")
BSC_HTTP_URL = os.getenv("BSC_HTTP_URL", "https://bsc-rpc.publicnode.com")

DB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agentic_mints.db")
BSC_CHAIN_ID = 56
WALLET_NOT_CONNECTED_ERROR = "Binance Agentic Wallet is not connected."
RPC_RECEIPT_TIMEOUT = 36  # Seconds to poll for transaction receipt
RPC_POLL_INTERVAL = 2  # Seconds between receipt checks
BAW_PACKAGE_ENTRY = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "node_modules",
    "@binance",
    "agentic-wallet",
    "dist",
    "index.js",
)

# Keep in sync with MINT_FUNCTIONS in nft_telegram_scanner.py.
# "{wallet}" is replaced with the wallet address padded to 32 bytes.
MINT_CALLDATA = {
    "mint(1)": "0xa0712d680000000000000000000000000000000000000000000000000000000000000001",
    "mint()": "0x1249c58b",
    "freeMint()": "0x5b70ea9f",
    "claim()": "0x4e71d92d",
    "publicMint()": "0x26092b83",
    "mintNFT()": "0x14f710fe",
    "safeMint()": "0x6871ee40",
    "claimNFT()": "0x672756ad",
    "mint(address)": "0x6a627842{wallet}",
    "safeMint(address)": "0x40d097c3{wallet}",
    "mint(address,uint256)": (
        "0x40c10f19{wallet}"
        "0000000000000000000000000000000000000000000000000000000000000001"
    ),
    "mint(0)": "0xa0712d680000000000000000000000000000000000000000000000000000000000000000",
}


def resolve_calldata(template: str, wallet_address: str) -> str:
    return template.format(
        wallet=wallet_address.lower().removeprefix("0x").zfill(64)
    )

# Configure Logging
logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("ExecutionWorker")

_config_problems = []
if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN":
    _config_problems.append("TELEGRAM_BOT_TOKEN is not set in .env")
if not TELEGRAM_CHAT_ID or TELEGRAM_CHAT_ID == "YOUR_CHAT_ID":
    _config_problems.append("TELEGRAM_CHAT_ID is not set in .env")
if not MY_AGENTIC_WALLET or not Web3.is_address(MY_AGENTIC_WALLET):
    _config_problems.append("MY_AGENTIC_WALLET is not a valid address in .env")
if _config_problems:
    for _problem in _config_problems:
        logger.critical("Configuration error: %s", _problem)
    sys.exit(1)

w3 = Web3(Web3.HTTPProvider(BSC_HTTP_URL))
wallet_ready = asyncio.Event()
wallet_login_required = asyncio.Event()

# Current Binance sign-in attempt. The Wallet App shows a 6-character
# pairing code after scanning the QR; the user replies to the bot with
# that code and ensure_wallet_connected() submits it via
# `auth verify --qrCodeId <id> --code <code>`.
_pending_signin: dict[str, str | None] = {"qr_code_id": None, "code": None}
_pairing_code_received = asyncio.Event()


def submit_pairing_code(code: str) -> bool:
    """Record a pairing code received from the authorized Telegram chat."""
    if not wallet_login_required.is_set() or not _pending_signin["qr_code_id"]:
        return False
    _pending_signin["code"] = code.strip().upper()
    _pairing_code_received.set()
    return True

# Keep strong references to fire-and-forget tasks so they aren't garbage collected
_background_tasks: set = set()


def spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)

    def report_task_result(completed_task: asyncio.Task) -> None:
        _background_tasks.discard(completed_task)
        if completed_task.cancelled():
            return
        error = completed_task.exception()
        if error is not None:
            logger.error(
                "Background task failed.",
                exc_info=(type(error), error, error.__traceback__),
            )

    task.add_done_callback(report_task_result)
    return task


# ==========================================
# DATABASE HELPER (SQLite WAL Mode)
# ==========================================
def init_db():
    try:
        conn = sqlite3.connect(DB_FILE, timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS mints (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                contract_address TEXT NOT NULL,
                function_name TEXT NOT NULL,
                quality_score INTEGER DEFAULT 0,
                status TEXT DEFAULT 'pending',
                tx_hash TEXT,
                order_id TEXT,
                error_log TEXT,
                scarcity_source_override INTEGER NOT NULL DEFAULT 0,
                safety_approved INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                executed_at TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS verified_mints (
                transaction_hash TEXT NOT NULL,
                contract_address TEXT NOT NULL,
                wallet_address TEXT NOT NULL,
                token_id TEXT NOT NULL,
                block_number INTEGER,
                verified_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (transaction_hash, contract_address, wallet_address, token_id)
            )
        """)
        columns = {
            row[1] for row in cursor.execute("PRAGMA table_info(mints)").fetchall()
        }
        if "order_id" not in columns:
            cursor.execute("ALTER TABLE mints ADD COLUMN order_id TEXT")
        if "scarcity_source_override" not in columns:
            cursor.execute(
                "ALTER TABLE mints ADD COLUMN scarcity_source_override INTEGER NOT NULL DEFAULT 0"
            )
        if "safety_approved" not in columns:
            cursor.execute(
                "ALTER TABLE mints ADD COLUMN safety_approved INTEGER NOT NULL DEFAULT 0"
            )
        if "retry_count" not in columns:
            cursor.execute(
                "ALTER TABLE mints ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0"
            )
        if "next_retry_at" not in columns:
            cursor.execute("ALTER TABLE mints ADD COLUMN next_retry_at REAL")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS worker_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        # A crash/restart mid-mint must not strand rows in 'processing'.
        cursor.execute(
            "UPDATE mints SET status = 'pending', next_retry_at = NULL "
            "WHERE status = 'processing'"
        )
        conn.commit()
        conn.close()
        logger.info(f"Database initialized successfully ({DB_FILE}).")
    except Exception as e:
        logger.error(f"Failed to initialize database: {e}")


def get_db_connection():
    conn = sqlite3.connect(DB_FILE, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def clear_wallet_login_markers():
    conn = None
    try:
        conn = get_db_connection()
        conn.execute(
            """
            UPDATE mints
            SET error_log = NULL
            WHERE status = 'pending' AND error_log = ?
            """,
            (WALLET_NOT_CONNECTED_ERROR,),
        )
        conn.commit()
    except sqlite3.Error as e:
        logger.error(f"Failed to clear stale wallet sign-in markers: {e}")
    finally:
        if conn is not None:
            conn.close()


# ==========================================
# TELEGRAM SERVICE
# ==========================================
class TelegramService:
    def __init__(self, token: str, chat_id: str):
        self.bot_token = token
        self.chat_id = chat_id
        self.api_base = f"https://api.telegram.org/bot{self.bot_token}"

    async def send_message(self, text: str, reply_markup: Optional[dict] = None) -> Optional[dict]:
        async with httpx.AsyncClient(timeout=10.0) as client:
            payload = {
                "chat_id": self.chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            if reply_markup:
                payload["reply_markup"] = reply_markup
            try:
                resp = await client.post(f"{self.api_base}/sendMessage", json=payload)
                try:
                    result = resp.json()
                except ValueError:
                    logger.error(
                        "Telegram sendMessage returned invalid JSON (HTTP %s).",
                        resp.status_code,
                    )
                    return None
                if (
                    resp.status_code != 200
                    or not isinstance(result, dict)
                    or result.get("ok") is not True
                ):
                    description = (
                        result.get("description", "Telegram API rejected the message.")
                        if isinstance(result, dict)
                        else "Telegram API returned an invalid response."
                    )
                    logger.error(
                        "Telegram sendMessage failed (HTTP %s): %s",
                        resp.status_code,
                        description,
                    )
                    return result if isinstance(result, dict) else None
                return result
            except Exception as e:
                logger.error(f"Failed to send Telegram message: {e}")
                return None

    async def send_photo(self, photo_bytes: bytes, caption: str, reply_markup: Optional[dict] = None) -> Optional[dict]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            files = {"photo": ("qrcode.png", photo_bytes, "image/png")}
            data = {
                "chat_id": self.chat_id,
                "caption": caption,
                "parse_mode": "HTML",
            }
            if reply_markup:
                data["reply_markup"] = json.dumps(reply_markup)
            try:
                resp = await client.post(f"{self.api_base}/sendPhoto", data=data, files=files)
                try:
                    result = resp.json()
                except ValueError:
                    logger.error(
                        "Telegram sendPhoto returned invalid JSON (HTTP %s).",
                        resp.status_code,
                    )
                    return None
                if resp.status_code != 200 or result.get("ok") is not True:
                    logger.error(
                        "Telegram sendPhoto failed (HTTP %s): %s",
                        resp.status_code,
                        result.get("description", "Telegram API rejected the photo."),
                    )
                return result
            except Exception as e:
                logger.error(f"Failed to send Telegram photo: {e}")
                return None

    async def delete_message(self, message_id: int) -> None:
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                await client.post(
                    f"{self.api_base}/deleteMessage",
                    json={"chat_id": self.chat_id, "message_id": message_id},
                )
            except Exception as e:
                logger.debug(f"Could not delete Telegram message: {e}")

    async def answer_callback(self, callback_query_id: str, text: str):
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                await client.post(
                    f"{self.api_base}/answerCallbackQuery",
                    json={"callback_query_id": callback_query_id, "text": text},
                )
            except Exception as e:
                logger.error(f"Failed to answer callback query: {e}")


telegram_service = TelegramService(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)


# ==========================================
# TRANSACTION EXECUTION PIPELINE
# ==========================================
class WalletCLIError(RuntimeError):
    pass


def _baw_command(arguments: list[str]) -> list[str]:
    if os.path.isfile(BAW_PACKAGE_ENTRY):
        node = shutil.which("node")
        if not node:
            raise WalletCLIError("Node.js is required to run the Binance Agentic Wallet CLI.")
        return [node, BAW_PACKAGE_ENTRY, *arguments]

    executable = shutil.which("baw")
    if executable and not executable.lower().endswith((".cmd", ".bat")):
        return [executable, *arguments]

    raise WalletCLIError(
        "Binance Agentic Wallet CLI is missing. Install project dependencies with `npm install`."
    )


async def run_baw(arguments: list[str], timeout: float = 30.0) -> dict:
    command = _baw_command(arguments)

    def run_command() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            check=False,
        )

    try:
        result = await asyncio.to_thread(run_command)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise WalletCLIError(f"Binance Agentic Wallet CLI failed: {e}") from e

    response = None
    decoder = json.JSONDecoder()
    for output in (result.stdout, result.stderr):
        for index, character in enumerate(output):
            if character != "{":
                continue
            try:
                candidate, _ = decoder.raw_decode(output[index:])
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict):
                response = candidate
                break
        if response is not None:
            break

    if response is None:
        # Capture the actual stderr text if available to debug exit code 1 instantly
        err_output = result.stderr.strip() or result.stdout.strip() or "Unknown CLI crash"
        raise WalletCLIError(
            f"CLI Error (Exit Code {result.returncode}): {err_output[:200]}"
        )

    if result.returncode != 0 or not response.get("success"):
        error = response.get("error", {})
        message = error.get("message") if isinstance(error, dict) else None
        raise WalletCLIError(message or "Binance Agentic Wallet CLI command failed.")

    data = response.get("data")
    if not isinstance(data, dict):
        raise WalletCLIError("Binance Agentic Wallet CLI returned an unexpected response.")
    return data


def generate_qr_bytes(url: str) -> bytes:
    qr = qrcode.QRCode(border=2)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG") # type: ignore
    return buf.getvalue()


async def send_qr_to_telegram(
    qr_url: str,
    qr_code_id: str,
    pairing_code: str | None,
    title: str = "Binance Agentic Wallet Sign-In Required",
) -> bool:
    """Send the sign-in QR photo; fall back to a text link if Telegram
    rejects the photo, so sign-in never fails silently."""
    qr_bytes = generate_qr_bytes(qr_url)
    markup = {
        "inline_keyboard": [[
            {"text": "🔄 Regenerate QR Code", "callback_data": f"auth:regen:{qr_code_id}"}
        ]]
    }
    safe_url = html.escape(qr_url, quote=True)
    if pairing_code:
        code_line = (
            f"🔢 <b>Pairing Code:</b> "
            f"<code>{html.escape(str(pairing_code))}</code>\n"
        )
    else:
        code_line = (
            "🔢 After scanning, the Binance app shows a 6-character code. "
            "<b>Reply to this bot with that code</b> to finish sign-in.\n"
        )
    caption = (
        f"🔐 <b>{html.escape(title)}</b>\n\n"
        f"Scan the QR code above or open the direct sign-in link below:\n"
        f"🔗 <b>Sign-In Link:</b> <a href='{safe_url}'>{html.escape(qr_url)}</a>\n\n"
        f"{code_line}"
        f"⏱️ <i>Expires in 5 minutes. Tap below to regenerate if needed.</i>"
    )
    result = await telegram_service.send_photo(qr_bytes, caption, reply_markup=markup)
    if isinstance(result, dict) and result.get("ok") is True:
        return True
    logger.warning("QR photo was not delivered; sending the sign-in link as text.")
    fallback = await telegram_service.send_message(
        "🔐 <b>Binance Agentic Wallet Sign-In Required</b>\n\n"
        f"🔗 <b>Sign-In Link:</b> <a href='{safe_url}'>{html.escape(qr_url)}</a>\n\n"
        f"{code_line}"
        "⏱️ <i>Expires in 5 minutes.</i>",
        reply_markup=markup,
    )
    return isinstance(fallback, dict) and fallback.get("ok") is True


async def ensure_wallet_connected():
    status = await run_baw(["wallet", "status", "--json"])
    if status.get("status") != "CONNECTED":
        if not MY_AGENTIC_WALLET:
            raise WalletCLIError("MY_AGENTIC_WALLET is not configured in .env.")
        wallet_login_required.set()
        signin = await run_baw(["auth", "signin", "--json"])
        if signin.get("status") != "ALREADY_CONNECTED":
            qr_url = signin.get("urlForWeb")
            qr_code_id = signin.get("qrCodeId")
            pairing_code = signin.get("pairingCode")
            if pairing_code is not None:
                # The CLI may return the pairing code as a number.
                pairing_code = str(pairing_code)
            if not isinstance(qr_url, str) or not qr_url or not qr_code_id:
                # Log field names/types only, never the sign-in values.
                logger.error(
                    "Unexpected sign-in response fields: %s",
                    {k: type(v).__name__ for k, v in signin.items()},
                )
                raise WalletCLIError(
                    "Sign-in response did not contain a QR URL / code ID."
                )
            qr_code_id = str(qr_code_id)

            _pending_signin["qr_code_id"] = qr_code_id
            _pending_signin["code"] = None
            _pairing_code_received.clear()
            delivered = await send_qr_to_telegram(qr_url, qr_code_id, pairing_code)
            if not delivered:
                raise WalletCLIError(
                    "Could not deliver the wallet sign-in QR/link to Telegram. "
                    "Check TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID and that you "
                    "have pressed Start on the bot."
                )

            logger.info(
                "Wallet sign-in QR sent to Telegram; waiting for the "
                "pairing code reply from the authorized chat."
            )
            try:
                await asyncio.wait_for(_pairing_code_received.wait(), timeout=270.0)
            except TimeoutError as error:
                raise WalletCLIError(
                    "No pairing code received from Telegram within 4.5 "
                    "minutes; a fresh QR code will be sent."
                ) from error
            # A regenerated QR may have replaced the pending attempt.
            verify_qr_id = _pending_signin["qr_code_id"] or qr_code_id
            verify_code = _pending_signin["code"] or ""
            await run_baw(
                [
                    "auth", "verify",
                    "--qrCodeId", verify_qr_id,
                    "--code", verify_code,
                    "--json",
                ],
                timeout=120.0,
            )
            _pending_signin["qr_code_id"] = None
            _pending_signin["code"] = None

        status = await run_baw(["wallet", "status", "--json"])
        if status.get("status") != "CONNECTED":
            raise WalletCLIError("Wallet sign-in did not reach CONNECTED status.")
        wallet_login_required.clear()
    else:
        wallet_login_required.clear()

    clear_wallet_login_markers()

    if not MY_AGENTIC_WALLET:
        raise WalletCLIError("MY_AGENTIC_WALLET is not configured in .env.")

    logger.info(
        "Automatic mint score threshold configured to %s/%s checks.",
        nft_scanner.AUTO_MINT_THRESHOLD,
        nft_scanner.MAX_QUALITY_CHECKS,
    )

    address_data = await run_baw(["wallet", "address", "--json"])
    bsc_address = next(
        (
            entry.get("address")
            for entry in address_data.get("addresses", [])
            if entry.get("binanceChainId") == str(BSC_CHAIN_ID)
        ),
        None,
    )
    if not isinstance(bsc_address, str) or bsc_address.lower() != MY_AGENTIC_WALLET.lower():
        raise WalletCLIError("MY_AGENTIC_WALLET does not match the connected BSC wallet.")

    logger.info("Binance Agentic Wallet is connected and matches MY_AGENTIC_WALLET.")


async def execute_agentic_mint(
    contract_address: str,
    function_name: str,
    trigger_source: str = "AUTO",
) -> Tuple[str, str]:
    logger.info(f"[{trigger_source}] Processing autonomous mint: Contract={contract_address}, Function={function_name}")

    calldata_template = MINT_CALLDATA.get(function_name)
    if not calldata_template:
        return "failed", f"Unsupported mint function: {function_name}"
    if not wallet_ready.is_set():
        return "blocked", WALLET_NOT_CONNECTED_ERROR
    if not Web3.is_address(contract_address):
        return "failed", "Invalid contract address."

    wallet_address = MY_AGENTIC_WALLET
    if not wallet_address:
        return "blocked", "MY_AGENTIC_WALLET is not configured in .env."
    calldata = resolve_calldata(calldata_template, wallet_address)

    try:
        preflight = await preflight_mint(contract_address, function_name, 0)
        quality_report = preflight.get("quality_report")
        if (
            not isinstance(quality_report, dict)
            or not nft_scanner.quality_score_meets_threshold(quality_report)
        ):
            score = (
                quality_report.get("passed_count", "unknown")
                if isinstance(quality_report, dict)
                else "unknown"
            )
            reason = (
                f"Quality score {score}/{nft_scanner.MAX_QUALITY_CHECKS} is below "
                f"the configured auto-mint threshold "
                f"{nft_scanner.AUTO_MINT_THRESHOLD}/"
                f"{nft_scanner.MAX_QUALITY_CHECKS}."
            )
            await telegram_service.send_message(
                f"⛔ <b>Auto-mint blocked by score threshold.</b>\n"
                f"<b>Contract:</b> <code>{contract_address}</code>\n"
                f"<b>Reason:</b> {html.escape(reason)}"
            )
            return "blocked", reason

        if (
            preflight.get("safe") is not True
            or preflight.get("auto_mint_eligible") is not True
        ):
            reasons = preflight.get("blockers") or preflight.get("warnings") or [
                "Fresh automatic-mint safety checks did not pass."
            ]
            reason = "; ".join(str(item) for item in reasons)
            await telegram_service.send_message(
                f"⛔ <b>Auto-mint blocked by fresh safety checks.</b>\n"
                f"<b>Contract:</b> <code>{contract_address}</code>\n"
                f"<b>Reason:</b> {html.escape(reason)}"
            )
            return "blocked", reason

        settings = await run_baw(["wallet", "settings", "--json"])
        if not developer_mode_is_active(settings):
            error = (
                "Developer Mode is off or expired. Enable it in the Binance App "
                "(Agentic Wallet → Settings → Developer Mode); no mint was executed."
            )
            await telegram_service.send_message(
                f"❌ <b>Mint paused ({trigger_source}):</b> {error}",
                reply_markup={
                    "inline_keyboard": [[
                        {
                            "text": "🪙 Retry mint",
                            "callback_data": f"mint:{contract_address}:{function_name}",
                        }
                    ]]
                },
            )
            return "blocked", error

        # 1. Preview the contract call to guarantee it is valid and safe
        preview = await run_baw([
            "contract-call", "preview",
            "--binanceChainId", str(BSC_CHAIN_ID),
            "--from", wallet_address,
            "--to", contract_address,
            "--value", "0",
            "--inputData", calldata,
            "--json",
        ])
        request_id = preview.get("requestId")
        simulation = preview.get("simulationResult")
        if (
            not isinstance(request_id, str)
            or not request_id
            or not isinstance(preview.get("parsedTx"), dict)
            or not isinstance(simulation, dict)
            or simulation.get("simulationErrorDetail")
            or simulation.get("simulationCode") not in {"000000000", "0", 0}
        ):
            error = "Preview did not clearly confirm a successful simulation; nothing was executed."
            await telegram_service.send_message(
                f"❌ <b>Mint preview rejected ({trigger_source}).</b>\n"
                f"<b>Contract:</b> <code>{contract_address}</code>\n{error}"
            )
            return "failed", error
        if not _preview_matches_mint(
            preview["parsedTx"],
            contract_address,
            wallet_address,
            calldata,
            0,
            BSC_CHAIN_ID,
        ):
            error = (
                "Preview transaction did not match the configured wallet, NFT contract, "
                "mint function, zero value, and BNB Chain."
            )
            await telegram_service.send_message(
                f"❌ <b>Mint preview rejected ({trigger_source}).</b>\n"
                f"<b>Contract:</b> <code>{contract_address}</code>\n{error}"
            )
            return "failed", error
        if _preview_reports_risk(preview):
            error = (
                "Wallet preview reported risk details or authority changes; "
                "automatic minting requires manual review."
            )
            await telegram_service.send_message(
                f"⛔ <b>Auto-mint blocked by wallet preview.</b>\n"
                f"<b>Contract:</b> <code>{contract_address}</code>\n{error}"
            )
            return "blocked", error

        logger.info(f"Preview passed for {contract_address}. Executing autonomously...")

        # 2. Execute immediately without waiting for manual app confirmation
        execution = await run_baw([
            "contract-call", "execute",
            "--requestId", request_id,
            "--json",
        ])

        tx_hash = execution.get("txHash")
        if not isinstance(tx_hash, str) or not tx_hash.startswith("0x"):
            execution_status = execution.get("status")
            return "failed", f"Execution did not broadcast. Status: {execution_status}"

        # 3. Verify the transaction outcome and expected NFT transfer on-chain.
        receipt_success, block_num, err_detail = await verify_mint_transaction(
            tx_hash, contract_address, wallet_address
        )

        if receipt_success:
            return "success", tx_hash
        else:
            await telegram_service.send_message(
                f"🔴 <b>AUTONOMOUS MINT REVERTED!</b>\n\n"
                f"<b>Contract:</b> <code>{contract_address}</code>\n"
                f"<b>TX Hash:</b> <code>{tx_hash}</code>\n"
                f"<b>Reason:</b> {err_detail}"
            )
            return "failed", err_detail

    except WalletCLIError as e:
        err_msg = str(e)
        logger.error(f"Agentic Wallet CLI error: {err_msg}")
        await telegram_service.send_message(f"❌ <b>Mint Error ({trigger_source}):</b>\n<code>{err_msg}</code>")
        # CLI/network failures are usually transient: let the queue retry
        # with backoff instead of killing the mint permanently.
        return "blocked", err_msg
    except Exception as e:
        logger.exception("Unexpected error during autonomous execution.")
        return "failed", str(e)


async def verify_tx_on_chain(tx_hash: str) -> Tuple[bool, Optional[int], str]:
    start_time = time.time()
    while time.time() - start_time < RPC_RECEIPT_TIMEOUT:
        try:
            if not w3.is_connected():
                await asyncio.sleep(RPC_POLL_INTERVAL)
                continue
            receipt = w3.eth.get_transaction_receipt(HexBytes(tx_hash))
            if receipt is not None:
                if receipt.get("status") == 1:
                    return True, receipt.get("blockNumber"), "Success"
                else:
                    return False, receipt.get("blockNumber"), "Execution Reverted on-chain"
        except Exception as error:
            logger.debug("Receipt check failed for %s: %s", tx_hash, error)
        await asyncio.sleep(RPC_POLL_INTERVAL)
    return False, None, f"Receipt Timeout ({RPC_RECEIPT_TIMEOUT}s expired)"


ERC721_TRANSFER_TOPIC = HexBytes(
    "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
)
ERC1155_TRANSFER_SINGLE_TOPIC = HexBytes(
    "0xc3d58168c5ae7397731d063d5bbf3d657854427343f4c083240f7aacaa2d0f62"
)
ERC1155_TRANSFER_BATCH_TOPIC = HexBytes(
    "0x4a39dc06d4c0dbc64b70af90fd698a233a518aa5d07e595d983b8c0526c8f7fb"
)


def _topic_address(topic: Any) -> str:
    return "0x" + bytes(topic)[-20:].hex()


def _preview_reports_risk(preview: dict) -> bool:
    simulation = preview.get("simulationResult")
    values = (
        preview.get("risks"),
        preview.get("authorityChanges"),
        simulation.get("authorityChanges") if isinstance(simulation, dict) else None,
    )
    return any(value not in (None, [], {}, "", False) for value in values)


def _mint_transfers_from_receipt(
    receipt: Any, contract_address: str, wallet_address: str
) -> list[int]:
    token_ids = []
    target = contract_address.lower()
    wallet = wallet_address.lower()
    zero = "0x" + "0" * 40
    for log in receipt.get("logs", []):
        if str(log.get("address", "")).lower() != target:
            continue
        topics = log.get("topics", [])
        if not topics:
            continue
        event_topic = HexBytes(topics[0])
        if event_topic == ERC721_TRANSFER_TOPIC and len(topics) == 4:
            if _topic_address(topics[1]) == zero and _topic_address(topics[2]) == wallet:
                token_ids.append(int.from_bytes(bytes(topics[3]), "big"))
        elif (
            event_topic == ERC1155_TRANSFER_SINGLE_TOPIC
            and len(topics) == 4
            and _topic_address(topics[2]) == zero
            and _topic_address(topics[3]) == wallet
        ):
            decoded = w3.codec.decode(
                ["uint256", "uint256"], bytes(HexBytes(log.get("data", "0x")))
            )
            if int(decoded[1]) > 0:
                token_ids.append(int(decoded[0]))
        elif (
            event_topic == ERC1155_TRANSFER_BATCH_TOPIC
            and len(topics) == 4
            and _topic_address(topics[2]) == zero
            and _topic_address(topics[3]) == wallet
        ):
            decoded = w3.codec.decode(
                ["uint256[]", "uint256[]"], bytes(HexBytes(log.get("data", "0x")))
            )
            token_ids.extend(
                int(token_id)
                for token_id, amount in zip(decoded[0], decoded[1])
                if int(amount) > 0
            )
    return token_ids


def _record_verified_mint(
    tx_hash: str,
    contract_address: str,
    wallet_address: str,
    token_ids: list[int],
    block_number: int | None,
) -> None:
    conn = sqlite3.connect(DB_FILE, timeout=10.0)
    try:
        conn.executemany(
            """
            INSERT OR IGNORE INTO verified_mints (
                transaction_hash, contract_address, wallet_address, token_id, block_number
            ) VALUES (?, ?, ?, ?, ?)
            """,
            [
                (
                    tx_hash.lower(),
                    contract_address.lower(),
                    wallet_address.lower(),
                    str(token_id),
                    block_number,
                )
                for token_id in sorted(set(token_ids))
            ],
        )
        conn.commit()
    finally:
        conn.close()


async def verify_mint_transaction(
    tx_hash: str, contract_address: str, wallet_address: str
) -> Tuple[bool, Optional[int], str]:
    receipt_success, block_num, detail = await verify_tx_on_chain(tx_hash)
    if not receipt_success:
        return False, block_num, detail
    try:
        receipt = await asyncio.to_thread(
            w3.eth.get_transaction_receipt, HexBytes(tx_hash)
        )
        token_ids = _mint_transfers_from_receipt(
            receipt, contract_address, wallet_address
        )
    except Exception as error:
        logger.exception("Could not verify NFT transfer logs for %s.", tx_hash)
        return False, block_num, f"Receipt NFT-transfer verification failed: {error}"
    if not token_ids:
        return (
            False,
            block_num,
            "Receipt succeeded but contains no NFT mint transfer from zero address "
            "to the configured wallet for this contract.",
        )
    unique_ids = sorted(set(token_ids))
    try:
        await asyncio.to_thread(
            _record_verified_mint,
            tx_hash,
            contract_address,
            wallet_address,
            unique_ids,
            block_num,
        )
    except sqlite3.Error as error:
        logger.exception("Could not persist verified mint audit for %s.", tx_hash)
        return False, block_num, f"On-chain mint transfer verified, but audit persistence failed: {error}"
    ids_text = ", ".join(map(str, unique_ids))
    return True, block_num, f"Mint transfer confirmed; token ID(s): {ids_text}."


async def assess_contract(
    contract_address: str,
    function_name: str | None = None,
    mint_value_wei: int = 0,
) -> dict:
    is_nft, nft_standard = await nft_scanner.verify_is_nft_contract(contract_address)
    if not is_nft:
        return {
            "is_nft": False,
            "nft_standard": nft_standard,
            "already_owned": None,
            "blockers": ["NFT standard could not be verified."],
            "safe": False,
        }

    already_owned = await nft_scanner.already_owns_nft(contract_address)
    simulated_function, is_exclusive, access_reason = await nft_scanner.inspect_mint_access(
        contract_address, mint_value_wei
    )
    function_matches = bool(
        simulated_function
        and (function_name is None or simulated_function == function_name)
    )
    if function_name is None:
        function_name = simulated_function
    mint_conditions = (
        await nft_scanner.inspect_mint_conditions(
            contract_address, mint_value_wei
        )
        if function_matches
        else {"safe": False, "blockers": ["Requested mint function did not simulate."]}
    )
    async with httpx.AsyncClient(follow_redirects=False) as client:
        quality_report = await nft_scanner.run_quality_checks(
            client,
            contract_address,
            tx_hash=None,
        )

    nft_scanner.add_required_mint_checks(
        quality_report,
        ownership_verified=already_owned is False,
        access_gate_verified=is_exclusive and function_matches,
        live_conditions_safe=bool(mint_conditions["safe"]),
        mint_cost_allowed=nft_scanner.is_mint_cost_allowed(mint_value_wei),
    )
    blockers = []
    if already_owned is True:
        blockers.append("Configured wallet already owns an NFT from this contract.")
    elif already_owned is None:
        # Not a blocker: auto-mint still requires verified non-ownership
        # via required_checks, and manual mint gets a preview + confirm.
        pass
    if not function_matches:
        blockers.append("The requested mint function did not pass a current wallet simulation.")
    if not nft_scanner.is_mint_cost_allowed(mint_value_wei):
        blockers.append("Mint value exceeds the configured cost policy.")
    blockers.extend(mint_conditions.get("blockers", []))
    if nft_scanner.FREE_MINT_ONLY and mint_value_wei != 0:
        blockers.append("Only free mints are allowed by configuration.")
    safe_for_manual = not blockers
    auto_mint_eligible = bool(
        safe_for_manual
        and is_exclusive
        and nft_scanner.is_auto_mint_eligible(quality_report)
    )
    return {
        "is_nft": True,
        "nft_standard": nft_standard,
        "already_owned": already_owned,
        "access_gate": (
            f"Explicitly verified agent-wallet gate ({access_reason})"
            if is_exclusive
            else f"Not verified ({access_reason})"
        ),
        "function_name": function_name,
        "is_exclusive": is_exclusive,
        "function_matches": function_matches,
        "access_reason": access_reason,
        "mint_conditions": mint_conditions,
        "mint_cost_policy": nft_scanner.mint_cost_policy_description(),
        "quality_report": quality_report,
        "safe": safe_for_manual,
        "blockers": blockers,
        "warnings": quality_report["auto_mint_blockers"],
        "auto_mint_eligible": auto_mint_eligible,
    }


async def preflight_mint(
    contract_address: str, function_name: str, mint_value_wei: int
) -> dict:
    assessment = await assess_contract(
        contract_address, function_name, mint_value_wei
    )
    blockers = list(assessment.get("blockers", []))
    assessment["blockers"] = blockers
    assessment["safe"] = assessment.get("is_nft") is True and not blockers
    return assessment


async def scan_telegram_contract(contract_address: str, queue: bool = True) -> dict:
    assessment = await assess_contract(contract_address)
    if not assessment.get("is_nft"):
        return assessment
    function_name = assessment.get("function_name")
    queue_status = None
    if (
        queue
        and assessment.get("auto_mint_eligible")
        and isinstance(function_name, str)
    ):
        queue_status = nft_scanner.queue_auto_mint(
            contract_address, function_name, assessment["quality_report"]
        )
    assessment.update(
        auto_mint_threshold=nft_scanner.AUTO_MINT_THRESHOLD,
        queue_status=queue_status,
    )
    return assessment


telegram_nft_features = TelegramNftFeatures(
    telegram_service=telegram_service,
    run_baw=run_baw,
    wallet_ready=wallet_ready,
    wallet_address=MY_AGENTIC_WALLET,
    web3=w3,
    mint_calldata=MINT_CALLDATA,
    verify_transaction=verify_tx_on_chain,
    chat_id=TELEGRAM_CHAT_ID,
    scan_contract=scan_telegram_contract,
    chain_id=BSC_CHAIN_ID,
    mint_preflight=preflight_mint,
    verify_mint_transaction=verify_mint_transaction,
    free_mint_only=nft_scanner.FREE_MINT_ONLY,
    max_mint_cost_wei=nft_scanner.MAX_MINT_COST_WEI,
)

nft_chain_monitor = (
    NftChainMonitor(
        web3=w3,
        wallet_address=MY_AGENTIC_WALLET,
        database_path=DB_FILE,
        telegram_service=telegram_service,
    )
    if MY_AGENTIC_WALLET and Web3.is_address(MY_AGENTIC_WALLET)
    else None
)


# ==========================================
# AUTO-MINT ENGINE & TELEGRAM POLLER
# ==========================================
MAX_MINT_RETRIES = 5


def retry_decision(status: str, retry_count: int) -> tuple[str, int, float | None]:
    """Map an execution result to (new_status, new_retry_count, delay_s).

    'blocked' results (wallet/Developer Mode off, score dip, transient
    CLI error) are retried with exponential backoff up to
    MAX_MINT_RETRIES, instead of dying permanently on first block.
    """
    if status != "blocked":
        return status, retry_count, None
    new_count = retry_count + 1
    if new_count > MAX_MINT_RETRIES:
        return "blocked", new_count, None
    return "pending", new_count, min(3600.0, 60.0 * (2 ** (new_count - 1)))


async def poll_db_auto_mints():
    logger.info(
        "Safety-approved mint queue active; legacy queue rows without fresh approval are ignored."
    )
    while True:
        if not wallet_ready.is_set():
            conn = None
            try:
                if wallet_login_required.is_set():
                    conn = get_db_connection()
                    conn.execute(
                        """
                        UPDATE mints
                        SET error_log = ?
                        WHERE status = 'pending'
                          AND safety_approved = 1
                          AND error_log IS NULL
                          AND quality_score >= ?
                        """,
                        (
                            WALLET_NOT_CONNECTED_ERROR,
                            nft_scanner.AUTO_MINT_THRESHOLD,
                        ),
                    )
                    conn.commit()
            except Exception as e:
                logger.error(f"Failed to record wallet sign-in requirement for queued mints: {e}")
            finally:
                if conn is not None:
                    conn.close()
            await asyncio.sleep(3)
            continue

        conn = None
        try:
            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, contract_address, function_name, quality_score,
                       retry_count
                FROM mints
                WHERE status = 'pending'
                  AND safety_approved = 1
                  AND quality_score >= ?
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                ORDER BY id ASC LIMIT 5
            """, (nft_scanner.AUTO_MINT_THRESHOLD, time.time()))
            rows = cursor.fetchall()

            for row in rows:
                mint_id = row["id"]
                contract = row["contract_address"]
                func_name = row["function_name"]
                score = row["quality_score"]
                logger.info(
                    "Auto-minting safety-approved queue record #%s (quality checks: %s/%s).",
                    mint_id,
                    score,
                    nft_scanner.AUTO_MINT_THRESHOLD,
                )
                cursor.execute(
                    "UPDATE mints SET status = 'processing', error_log = NULL WHERE id = ?",
                    (mint_id,),
                )
                conn.commit()

                status, result = await execute_agentic_mint(
                    contract,
                    func_name,
                    trigger_source=f"AUTO (Quality checks: {score}/{nft_scanner.MAX_QUALITY_CHECKS})",
                )

                now = time.strftime("%Y-%m-%d %H:%M:%S")
                tx_hash = result if status == "success" else None
                order_id = result if status == "awaiting_confirmation" else None
                error_log = result if status in {"failed", "blocked", "declined"} else None
                new_status, new_retry_count, retry_delay = retry_decision(
                    status, int(row["retry_count"] or 0)
                )
                next_retry_at = (
                    time.time() + retry_delay if retry_delay else None
                )
                if new_status == "pending":
                    logger.info(
                        "Mint #%s blocked (%s); retry %s/%s in %ss.",
                        mint_id,
                        result,
                        new_retry_count,
                        MAX_MINT_RETRIES,
                        int(retry_delay or 0),
                    )
                cursor.execute(
                    """
                    UPDATE mints
                    SET status = ?, tx_hash = ?, order_id = ?, error_log = ?,
                        executed_at = ?, retry_count = ?, next_retry_at = ?
                    WHERE id = ?
                    """,
                    (
                        new_status,
                        tx_hash,
                        order_id,
                        error_log,
                        now,
                        new_retry_count,
                        next_retry_at,
                        mint_id,
                    ),
                )
                conn.commit()
                if status == "success":
                    await send_auto_mint_notification(
                        contract,
                        func_name,
                        score,
                        result,
                    )
        except Exception as e:
            logger.error(f"Error in DB Poller: {e}")
        finally:
            if conn is not None:
                conn.close()
        await asyncio.sleep(3)


async def send_auto_mint_notification(
    contract_address: str,
    function_name: str,
    quality_score: int,
    tx_hash: str,
) -> None:
    message = (
        "🟢 <b>AUTOMINT SUCCESSFUL — NFT VERIFIED</b>\n\n"
        f"<b>Contract:</b> <code>{html.escape(contract_address)}</code>\n"
        f"<b>Function:</b> <code>{html.escape(function_name)}</code>\n"
        f"<b>Quality score:</b> {quality_score}/{nft_scanner.MAX_QUALITY_CHECKS}\n"
        f"<b>Transaction:</b> <a href='https://bscscan.com/tx/{html.escape(tx_hash)}'>"
        "View on BscScan</a>"
    )
    for attempt in range(3):
        try:
            response = await telegram_service.send_message(message)
        except Exception:
            logger.exception(
                "Telegram automint notification attempt %s failed for contract %s.",
                attempt + 1,
                contract_address,
            )
            response = None
        if response and response.get("ok") is True:
            logger.info(
                "Telegram automint notification sent for contract %s (tx %s).",
                contract_address,
                tx_hash,
            )
            return
        if attempt < 2:
            await asyncio.sleep(attempt + 1)

    logger.error(
        "Telegram automint notification failed after 3 attempts for contract %s (tx %s).",
        contract_address,
        tx_hash,
    )


def _load_telegram_offset() -> int:
    try:
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT value FROM worker_state WHERE key = 'telegram_offset'"
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:
        return 0


def _save_telegram_offset(offset: int) -> None:
    try:
        conn = get_db_connection()
        try:
            conn.execute(
                "INSERT INTO worker_state (key, value) VALUES ('telegram_offset', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(offset),),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f"Could not persist Telegram offset: {e}")


async def poll_telegram_updates():
    global manual_nft_scan_requested
    offset = _load_telegram_offset()
    logger.info("Telegram Callback Listener active.")
    while True:
        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
                response = await client.get(url, params={"offset": offset, "timeout": 20})
                if response.status_code != 200:
                    await asyncio.sleep(5)
                    continue
                data = response.json()
                if not data.get("ok"):
                    await asyncio.sleep(5)
                    continue
                for update in data.get("result", []):
                    offset = update["update_id"] + 1
                    _save_telegram_offset(offset)
                    if "callback_query" in update:
                        cq = update["callback_query"]
                        cq_id, cb_data = cq["id"], cq.get("data", "")

                        if cb_data.startswith("mint:") or cb_data.startswith("direct:"):
                            await telegram_nft_features.handle_callback(cq)

                        elif cb_data.startswith("auth:regen"):
                            if str(((cq.get("message") or {}).get("chat") or {}).get("id")) != str(TELEGRAM_CHAT_ID):
                                await telegram_service.answer_callback(cq_id, "This action is not authorized.")
                                continue
                            await telegram_service.answer_callback(cq_id, "🔄 Generating fresh QR code...")
                            try:
                                signin = await run_baw(["auth", "signin", "--json"])
                                qr_url = signin.get("urlForWeb")
                                qr_code_id = signin.get("qrCodeId")
                                pairing_code = signin.get("pairingCode")
                                if qr_url:
                                    _pending_signin["qr_code_id"] = str(qr_code_id or "")
                                    _pending_signin["code"] = None
                                    _pairing_code_received.clear()
                                    await send_qr_to_telegram(
                                        qr_url,
                                        str(qr_code_id or ""),
                                        pairing_code,
                                        title="Regenerated Binance Sign-In QR Code",
                                    )
                            except Exception as ex:
                                logger.error(f"Failed to regenerate QR code: {ex}")
                    elif "message" in update:
                        message = update["message"]
                        text = message.get("text", "")
                        command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text else ""
                        if (
                            wallet_login_required.is_set()
                            and str((message.get("chat") or {}).get("id")) == str(TELEGRAM_CHAT_ID)
                            and re.fullmatch(r"[A-Za-z0-9]{6}", text.strip())
                        ):
                            if submit_pairing_code(text):
                                # Best effort: remove the code from chat.
                                if message.get("message_id"):
                                    await telegram_service.delete_message(
                                        message["message_id"]
                                    )
                                await telegram_service.send_message(
                                    "🔐 Pairing code received; confirming wallet sign-in…"
                                )
                            continue
                        if command == "/scannft":
                            if str((message.get("chat") or {}).get("id")) != str(TELEGRAM_CHAT_ID):
                                continue
                            if nft_chain_monitor is None:
                                await telegram_service.send_message(
                                    "❌ NFT monitor is disabled. Configure a valid MY_AGENTIC_WALLET address first."
                                )
                                continue
                            if manual_nft_scan_lock.locked() or manual_nft_scan_requested:
                                await telegram_service.send_message(
                                    "⏳ An NFT scan is already running; please wait for its report."
                                )
                                continue
                            manual_nft_scan_requested = True
                            spawn(run_manual_nft_scan())
                        else:
                            await telegram_nft_features.handle_message(message)
        except Exception as e:
            logger.error(f"Error in Telegram Polling: {e}")
            await asyncio.sleep(5)


manual_nft_scan_lock = asyncio.Lock()
manual_nft_scan_requested = False


async def run_manual_nft_scan() -> None:
    global manual_nft_scan_requested
    if nft_chain_monitor is None:
        manual_nft_scan_requested = False
        return
    try:
        async with manual_nft_scan_lock:
            await telegram_service.send_message(
                "🔎 Starting an on-chain NFT scan. The first run may take longer while it indexes the wallet's history."
            )
            scan = await nft_chain_monitor.scan_now()
            await nft_chain_monitor.send_scan_report(scan)
    except Exception as error:
        logger.exception("Manual NFT scan failed.")
        await telegram_service.send_message(
            "❌ NFT scan failed. Check the worker logs for details.\n"
            f"<code>{html.escape(str(error))}</code>"
        )
    finally:
        manual_nft_scan_requested = False


async def main():
    logger.info("Starting Binance Agentic Wallet mint review worker.")
    init_db()
    clear_wallet_login_markers()

    async def connect_wallet():
        while not wallet_ready.is_set():
            try:
                await ensure_wallet_connected()
                wallet_ready.set()
                return
            except WalletCLIError as e:
                logger.error(f"Wallet setup is not ready: {e}")
                await asyncio.sleep(60)

    spawn(connect_wallet())
    spawn(poll_db_auto_mints())
    if nft_chain_monitor is not None:
        spawn(nft_chain_monitor.run())
    else:
        logger.error("On-chain NFT monitor is disabled: MY_AGENTIC_WALLET is not a valid address.")
    await poll_telegram_updates()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Worker stopped gracefully.")
