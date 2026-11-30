"""Read-only Telegram Mini App endpoints for UnaRed."""
import hashlib
import hmac
import json
import logging
import sqlite3
import time
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web

logger = logging.getLogger(__name__)
MINIAPP_DIR = Path(__file__).resolve().parent


def validate_telegram_init_data(init_data: str, bot_token: str, max_age: int = 86400):
    """Validate Telegram WebApp initData using Telegram's documented HMAC scheme."""
    if not init_data or len(init_data) > 10_000 or not bot_token:
        return None

    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True, max_num_fields=64)
        values = dict(pairs)
        if len(values) != len(pairs):
            return None
        received_hash = values.pop("hash", "")
        if not received_hash or len(received_hash) != 64:
            return None

        data_check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(values.items())
        )
        secret_key = hmac.new(
            b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256
        ).digest()
        calculated_hash = hmac.new(
            secret_key, data_check_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        auth_date = int(values.get("auth_date", "0"))
        now = int(time.time())
        if auth_date <= 0 or auth_date > now + 30 or now - auth_date > max_age:
            return None

        user = json.loads(values.get("user", "{}"))
        if not isinstance(user, dict) or not isinstance(user.get("id"), int) or isinstance(user.get("id"), bool):
            return None
        return user
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


async def miniapp_index(request: web.Request):
    return web.FileResponse(MINIAPP_DIR / "index.html", headers={"Cache-Control": "no-store"})


async def miniapp_auth(request: web.Request):
    bot_token = request.app.get("miniapp_bot_token")
    if not bot_token:
        return web.json_response({"ok": False, "error": "Mini App auth is not configured."}, status=503)

    try:
        payload = await request.json()
    except (ValueError, json.JSONDecodeError, web.HTTPException):
        return web.json_response({"ok": False, "error": "Invalid JSON."}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"ok": False, "error": "Invalid JSON payload."}, status=400)

    user = validate_telegram_init_data(str(payload.get("initData", "")), bot_token)
    if not user:
        return web.json_response({"ok": False, "error": "Telegram session is invalid or expired."}, status=401)

    telegram_id = user["id"]
    database_path = request.app["miniapp_database_path"]
    balance = "0.00"
    customer = {"username": user.get("username", ""), "full_name": " ".join(
        part for part in (user.get("first_name", ""), user.get("last_name", "")) if part
    )}

    try:
        with sqlite3.connect(f"file:{database_path}?mode=ro", uri=True, timeout=5) as db:
            db.execute("PRAGMA busy_timeout=5000")
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('unared_wallets','unared_customers')"
            )}
            if "unared_customers" in tables:
                row = db.execute(
                    "SELECT username, full_name FROM unared_customers WHERE telegram_id=?",
                    (telegram_id,),
                ).fetchone()
                if row:
                    customer = {"username": row[0] or customer["username"], "full_name": row[1] or customer["full_name"]}
            if "unared_wallets" in tables:
                row = db.execute(
                    "SELECT balance FROM unared_wallets WHERE telegram_id=?",
                    (telegram_id,),
                ).fetchone()
                if row and row[0] is not None:
                    balance = str(row[0])
    except sqlite3.Error:
        logger.exception("Mini App could not read the UnaRed customer database.")
        return web.json_response({"ok": False, "error": "Account data is temporarily unavailable."}, status=503)

    return web.json_response({
        "ok": True,
        "user": {
            "id": telegram_id,
            "username": customer["username"],
            "full_name": customer["full_name"],
        },
        "wallet": {"balance": balance, "currency": "USD"},
    }, headers={"Cache-Control": "no-store"})


def register_miniapp_routes(app: web.Application, bot_token: str, database_path: str):
    app["miniapp_bot_token"] = bot_token
    app["miniapp_database_path"] = database_path
    app.router.add_get("/miniapp", miniapp_index)
    app.router.add_post("/api/miniapp/auth", miniapp_auth)
