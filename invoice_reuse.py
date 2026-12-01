"""Safe reuse of an existing unpaid WolvPay invoice for the same purchase."""

from decimal import Decimal, InvalidOperation
from urllib.parse import quote
import sqlite3


# Only these application invoice tables can be checked by this helper.
_ALLOWED_TABLES = {
    "bank_statement_invoices": {"category"},
    "bill_invoices": {"category"},
    "pyp_invoices": set(),
    "dayler_invoices": {"username"},
    "demo_bot_invoices": {"product"},
    "pages_invoices": {"quantity"},
    "loans_invoices": {"quantity"},
    "icloud_invoices": {"quantity"},
    "edit_upload_invoices": set(),
    "wallet_topup_invoices": set(),
}
_LOCAL_PENDING = ("PENDING", "WAITING_PAYMENT", "CONFIRMING_PAYMENT", "UNDERPAID")
_PROVIDER_ACTIVE = {
    "AWAITING_SELECTION",
    "AWAITING_PAYMENT",
    "CONFIRMING_PAYMENT",
    "UNDERPAID",
}


def _same_amount(left, right):
    try:
        return Decimal(str(left)).quantize(Decimal("0.01")) == Decimal(str(right)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return False


async def find_reusable_invoice(
    database_path,
    api_url,
    api_key,
    table_name,
    telegram_id,
    amount,
    match_fields=None,
    session_factory=None,
):
    """Return an active invoice, None when none is reusable, or a fail-closed result.

    WolvPay is the source of truth for expiry/payment status. A network/API error
    must never cause a second invoice to be created while an old pending record
    exists.
    """
    if table_name not in _ALLOWED_TABLES:
        raise ValueError("Unsupported invoice table")
    match_fields = dict(match_fields or {})
    if not set(match_fields).issubset(_ALLOWED_TABLES[table_name]):
        raise ValueError("Unsupported invoice match field")

    with sqlite3.connect(database_path, timeout=20) as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
        if not exists:
            return None
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({table_name})")}
        if not {"invoice_id", "telegram_id", "amount", "status"}.issubset(columns):
            return {"state": "blocked", "reason": "local_schema"}
        if not set(match_fields).issubset(columns):
            return {"state": "blocked", "reason": "local_schema"}

        conditions = ["telegram_id = ?", "UPPER(status) IN (?, ?, ?, ?)"]
        params = [int(telegram_id), *_LOCAL_PENDING]
        for column, value in match_fields.items():
            # Column names are constrained by _ALLOWED_TABLES above.
            conditions.append(f'"{column}" = ?')
            params.append(value)
        rows = db.execute(
            f"SELECT invoice_id, amount FROM {table_name} WHERE "
            + " AND ".join(conditions)
            + " ORDER BY rowid DESC",
            params,
        ).fetchall()

    if session_factory is None:
        import aiohttp
        session_factory = aiohttp.ClientSession

    for invoice_id, stored_amount in rows:
        if not _same_amount(stored_amount, amount):
            continue
        try:
            async with session_factory() as session:
                async with session.get(
                    f"{api_url.rstrip('/')}/invoices/{quote(str(invoice_id), safe='')}",
                    headers={"Authorization": f"Bearer {api_key}"},
                    timeout=20,
                ) as response:
                    payload = await response.json(content_type=None)
                    status_code = response.status
        except Exception:
            return {"state": "blocked", "reason": "provider_unreachable", "invoice_id": str(invoice_id)}

        if status_code != 200 or not isinstance(payload, dict) or payload.get("success") is False:
            return {"state": "blocked", "reason": "provider_unverified", "invoice_id": str(invoice_id)}

        invoice = payload.get("data") or payload
        provider_status = str(invoice.get("status", "")).upper()

        # Validate provider identity and financial details before trusting ANY
        # status, including PAID. A mismatched response must never close a local
        # invoice or allow a second checkout to be created.
        provider_invoice_id = invoice.get("invoice_id")
        if provider_invoice_id is not None and str(provider_invoice_id) != str(invoice_id):
            return {"state": "blocked", "reason": "invoice_id_mismatch", "invoice_id": str(invoice_id)}
        provider_currency = invoice.get("currency")
        if provider_currency is not None and str(provider_currency).upper() != "USD":
            return {"state": "blocked", "reason": "currency_mismatch", "invoice_id": str(invoice_id)}
        provider_amount = invoice.get("amount")
        if provider_amount is not None and not _same_amount(provider_amount, amount):
            return {"state": "blocked", "reason": "amount_mismatch", "invoice_id": str(invoice_id)}
        if provider_status == "PAID" and provider_invoice_id is None:
            return {"state": "blocked", "reason": "provider_identity_missing", "invoice_id": str(invoice_id)}

        if provider_status == "EXPIRED":
            with sqlite3.connect(database_path, timeout=20) as db:
                db.execute(
                    f"UPDATE {table_name} SET status='EXPIRED' "
                    "WHERE invoice_id=? AND telegram_id=? AND UPPER(status) IN (?, ?, ?, ?)",
                    (str(invoice_id), int(telegram_id), *_LOCAL_PENDING),
                )
            continue

        if provider_status == "PAID":
            with sqlite3.connect(database_path, timeout=20) as db:
                db.execute(
                    f"UPDATE {table_name} SET status='PAID' WHERE invoice_id=? AND telegram_id=?",
                    (str(invoice_id), int(telegram_id)),
                )
            # Do not return None: the caller must block invoice creation and
            # tell the customer that the provider already reports this invoice paid.
            return {"state": "paid", "invoice_id": str(invoice_id)}

        if provider_status not in _PROVIDER_ACTIVE:
            return {
                "state": "blocked",
                "reason": "provider_status",
                "invoice_id": str(invoice_id),
                "provider_status": provider_status or "UNKNOWN",
            }

        invoice_url = invoice.get("url") or invoice.get("payment_url")
        if not invoice_url:
            return {"state": "blocked", "reason": "missing_checkout_url", "invoice_id": str(invoice_id)}

        return {
            "state": "active",
            "invoice_id": str(invoice_id),
            "invoice_url": str(invoice_url),
            "status": provider_status,
            "expires_at": invoice.get("expires_at"),
        }

    return None
