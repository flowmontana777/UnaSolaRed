"""Durable, idempotent state for customer invoice reminders."""

import sqlite3
import uuid


REMINDER_COUNT = 3
REMINDER_INTERVAL_SECONDS = 180
REMINDER_CLAIM_SECONDS = 90

_ALLOWED_INVOICE_TABLES = {
    "bank_statement_invoices",
    "bill_invoices",
    "pyp_invoices",
    "dayler_invoices",
    "demo_bot_invoices",
    "pages_invoices",
    "loans_invoices",
    "icloud_invoices",
    "edit_upload_invoices",
    "wallet_topup_invoices",
}


def ensure_invoice_reminder_schema(db):
    """Create the reminder ledger without changing any existing invoice table."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS unared_invoice_reminders (
            invoice_id TEXT PRIMARY KEY,
            table_name TEXT NOT NULL,
            telegram_id INTEGER NOT NULL,
            amount TEXT NOT NULL,
            service TEXT NOT NULL,
            invoice_url TEXT NOT NULL,
            sent_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            next_at TEXT NOT NULL,
            claimed_until TEXT,
            claim_token TEXT,
            cancel_requested_at TEXT,
            stop_reason TEXT NOT NULL DEFAULT '',
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_unared_invoice_reminders_due "
        "ON unared_invoice_reminders(status, next_at, claimed_until)"
    )


def schedule_invoice_reminders(
    db, invoice_id, table_name, telegram_id, amount, service, invoice_url,
    interval_seconds=REMINDER_INTERVAL_SECONDS,
):
    """Schedule three reminders once; never reactivate an existing invoice entry."""
    if table_name not in _ALLOWED_INVOICE_TABLES:
        raise ValueError("Unsupported invoice table")
    if not str(invoice_id or "").strip() or not str(invoice_url or "").strip():
        raise ValueError("Invoice ID and checkout URL are required")
    interval_seconds = int(interval_seconds)
    if interval_seconds < 1:
        raise ValueError("Reminder interval must be positive")
    ensure_invoice_reminder_schema(db)
    cursor = db.execute(
        """INSERT OR IGNORE INTO unared_invoice_reminders
           (invoice_id, table_name, telegram_id, amount, service, invoice_url,
            sent_count, status, next_at)
           VALUES (?, ?, ?, ?, ?, ?, 0, 'ACTIVE',
                   datetime('now', '+' || ? || ' seconds'))""",
        (
            str(invoice_id), table_name, int(telegram_id), str(amount),
            str(service), str(invoice_url), interval_seconds,
        ),
    )
    return cursor.rowcount == 1


def claim_due_invoice_reminder(db, claim_seconds=REMINDER_CLAIM_SECONDS):
    """Atomically claim one due reminder, safe across overlapping bot processes."""
    ensure_invoice_reminder_schema(db)
    token = uuid.uuid4().hex
    db.execute("BEGIN IMMEDIATE")
    row = db.execute(
        """SELECT invoice_id, table_name, telegram_id, amount, service,
                  invoice_url, sent_count
           FROM unared_invoice_reminders
           WHERE status='ACTIVE' AND next_at <= CURRENT_TIMESTAMP
             AND (claimed_until IS NULL OR claimed_until < CURRENT_TIMESTAMP)
           ORDER BY next_at, created_at
           LIMIT 1"""
    ).fetchone()
    if not row:
        db.commit()
        return None
    cursor = db.execute(
        """UPDATE unared_invoice_reminders
           SET claimed_until=datetime('now', '+' || ? || ' seconds'),
               claim_token=?, updated_at=CURRENT_TIMESTAMP
           WHERE invoice_id=? AND status='ACTIVE'
             AND (claimed_until IS NULL OR claimed_until < CURRENT_TIMESTAMP)""",
        (int(claim_seconds), token, row[0]),
    )
    db.commit()
    if cursor.rowcount != 1:
        return None
    keys = (
        "invoice_id", "table_name", "telegram_id", "amount",
        "service", "invoice_url", "sent_count",
    )
    result = dict(zip(keys, row))
    result["claim_token"] = token
    return result


def invoice_reminder_claim_is_active(db, invoice_id, claim_token):
    row = db.execute(
        """SELECT 1 FROM unared_invoice_reminders
           WHERE invoice_id=? AND status='ACTIVE' AND claim_token=?""",
        (str(invoice_id), str(claim_token)),
    ).fetchone()
    return row is not None


def complete_invoice_reminder(
    db, invoice_id, claim_token, sent_count,
    interval_seconds=REMINDER_INTERVAL_SECONDS,
):
    """Record one delivered reminder and schedule the next, or complete at three."""
    sent_count = int(sent_count)
    if sent_count < 1 or sent_count > REMINDER_COUNT:
        raise ValueError("Invalid reminder count")
    if sent_count >= REMINDER_COUNT:
        cursor = db.execute(
            """UPDATE unared_invoice_reminders
               SET sent_count=?, status='COMPLETED', claimed_until=NULL,
                   claim_token=NULL, last_error='', updated_at=CURRENT_TIMESTAMP
               WHERE invoice_id=? AND status='ACTIVE' AND claim_token=?""",
            (sent_count, str(invoice_id), str(claim_token)),
        )
    else:
        cursor = db.execute(
            """UPDATE unared_invoice_reminders
               SET sent_count=?, next_at=datetime('now', '+' || ? || ' seconds'),
                   claimed_until=NULL, claim_token=NULL, last_error='',
                   updated_at=CURRENT_TIMESTAMP
               WHERE invoice_id=? AND status='ACTIVE' AND claim_token=?""",
            (sent_count, int(interval_seconds), str(invoice_id), str(claim_token)),
        )
    return cursor.rowcount == 1


def defer_invoice_reminder(
    db, invoice_id, claim_token, error, interval_seconds=REMINDER_INTERVAL_SECONDS,
):
    """Retry a provider lookup later without counting it as a sent reminder."""
    cursor = db.execute(
        """UPDATE unared_invoice_reminders
           SET next_at=datetime('now', '+' || ? || ' seconds'),
               claimed_until=NULL, claim_token=NULL, last_error=?,
               updated_at=CURRENT_TIMESTAMP
           WHERE invoice_id=? AND status='ACTIVE' AND claim_token=?""",
        (int(interval_seconds), str(error)[:500], str(invoice_id), str(claim_token)),
    )
    return cursor.rowcount == 1


def stop_invoice_reminders(db, invoice_id, telegram_id, reason="customer_request"):
    """Stop future reminders for the owning customer without cancelling WolvPay."""
    cursor = db.execute(
        """UPDATE unared_invoice_reminders
           SET status='STOPPED', cancel_requested_at=CURRENT_TIMESTAMP,
               stop_reason=?, claimed_until=NULL, claim_token=NULL,
               updated_at=CURRENT_TIMESTAMP
           WHERE invoice_id=? AND telegram_id=?
             AND status IN ('ACTIVE', 'COMPLETED')""",
        (str(reason)[:100], str(invoice_id), int(telegram_id)),
    )
    return cursor.rowcount == 1


def mark_invoice_reminder_delivery_unknown(db, invoice_id, claim_token, error):
    """Stop after an ambiguous Telegram send so a possibly delivered alert is not duplicated."""
    cursor = db.execute(
        """UPDATE unared_invoice_reminders
           SET status='DELIVERY_UNKNOWN', last_error=?, claimed_until=NULL,
               claim_token=NULL, updated_at=CURRENT_TIMESTAMP
           WHERE invoice_id=? AND status='ACTIVE' AND claim_token=?""",
        (str(error)[:500], str(invoice_id), str(claim_token)),
    )
    return cursor.rowcount == 1


def stop_invoice_reminders_for_provider_status(db, invoice_id, provider_status):
    """Stop reminders after a verified provider status is no longer payable."""
    status = str(provider_status or "").upper()
    active_statuses = {
        "AWAITING_SELECTION", "AWAITING_PAYMENT",
        "CONFIRMING_PAYMENT", "UNDERPAID",
    }
    if not status or status in active_statuses:
        raise ValueError("Provider status is not terminal")
    cursor = db.execute(
        """UPDATE unared_invoice_reminders
           SET status='STOPPED', stop_reason=?, claimed_until=NULL,
               claim_token=NULL, updated_at=CURRENT_TIMESTAMP
           WHERE invoice_id=? AND status='ACTIVE'""",
        ("provider_" + status.lower(), str(invoice_id)),
    )
    return cursor.rowcount
