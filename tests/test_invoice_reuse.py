import sqlite3
import tempfile
import unittest
from pathlib import Path

from invoice_reuse import find_reusable_invoice, _ALLOWED_TABLES
from invoice_reminders import _ALLOWED_INVOICE_TABLES


class FakeResponse:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self, content_type=None):
        return self.payload


class FakeSession:
    response_payload = None
    response_status = 200
    response_queue = []
    requested_urls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, headers=None, timeout=None):
        type(self).requested_urls.append(url)
        if type(self).response_queue:
            payload, status = type(self).response_queue.pop(0)
            return FakeResponse(payload, status)
        return FakeResponse(type(self).response_payload, type(self).response_status)


class InvoiceReuseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = str(Path(self.temp_dir.name) / "invoices.sqlite3")
        with sqlite3.connect(self.database_path) as db:
            db.execute(
                """CREATE TABLE demo_bot_invoices (
                    invoice_id TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL,
                    product TEXT NOT NULL,
                    username TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'PENDING'
                )"""
            )
            db.execute(
                "INSERT INTO demo_bot_invoices VALUES ('INV-1', 77, '35.00', 'otp', 'buyer', 'PENDING')"
            )
        FakeSession.requested_urls = []
        FakeSession.response_payload = None
        FakeSession.response_status = 200
        FakeSession.response_queue = []

    def tearDown(self):
        self.temp_dir.cleanup()

    async def _find(self):
        return await find_reusable_invoice(
            self.database_path,
            "https://wolvpay.com/api/v1",
            "test-key",
            "demo_bot_invoices",
            77,
            "35",
            {"product": "otp"},
            session_factory=FakeSession,
        )

    def test_reminder_ledger_supports_every_hosted_invoice_reuse_table(self):
        self.assertEqual(set(_ALLOWED_TABLES), _ALLOWED_INVOICE_TABLES)

    async def test_active_invoice_is_reused(self):
        FakeSession.response_payload = {
            "success": True,
            "data": {
                "invoice_id": "INV-1",
                "status": "AWAITING_PAYMENT",
                "amount": 35,
                "url": "https://invoices.wolvpay.com/INV-1",
                "expires_at": "2026-12-02 12:00:00",
            },
        }
        result = await self._find()
        self.assertEqual(result["state"], "active")
        self.assertEqual(result["invoice_id"], "INV-1")
        self.assertEqual(FakeSession.requested_urls, ["https://wolvpay.com/api/v1/invoices/INV-1"])

    async def test_expired_invoice_is_marked_and_allows_new_creation(self):
        FakeSession.response_payload = {"success": True, "data": {"invoice_id": "INV-1", "status": "EXPIRED"}}
        result = await self._find()
        self.assertIsNone(result)
        with sqlite3.connect(self.database_path) as db:
            status = db.execute("SELECT status FROM demo_bot_invoices WHERE invoice_id='INV-1'").fetchone()[0]
        self.assertEqual(status, "EXPIRED")

    async def test_paid_invoice_is_marked_and_blocks_duplicate_purchase(self):
        FakeSession.response_payload = {"success": True, "data": {"invoice_id": "INV-1", "status": "PAID"}}
        result = await self._find()
        self.assertEqual(result, {"state": "paid", "invoice_id": "INV-1"})
        with sqlite3.connect(self.database_path) as db:
            status = db.execute("SELECT status FROM demo_bot_invoices WHERE invoice_id='INV-1'").fetchone()[0]
        self.assertEqual(status, "PAID")

    async def test_active_invoice_older_than_twenty_pending_rows_is_still_reused(self):
        with sqlite3.connect(self.database_path) as db:
            for index in range(2, 22):
                db.execute(
                    "INSERT INTO demo_bot_invoices VALUES (?, 77, '35.00', 'otp', 'buyer', 'PENDING')",
                    (f"INV-{index}",),
                )

        expired = {"success": True, "data": {"status": "EXPIRED"}}
        active = {
            "success": True,
            "data": {
                "invoice_id": "INV-1",
                "status": "AWAITING_PAYMENT",
                "amount": 35,
                "url": "https://invoices.wolvpay.com/INV-1",
            },
        }
        FakeSession.response_queue = [(expired, 200)] * 20 + [(active, 200)]
        result = await self._find()
        self.assertEqual(result["state"], "active")
        self.assertEqual(result["invoice_id"], "INV-1")
        self.assertEqual(len(FakeSession.requested_urls), 21)

    async def test_different_product_does_not_reuse_invoice(self):
        result = await find_reusable_invoice(
            self.database_path, "https://wolvpay.com/api/v1", "test-key",
            "demo_bot_invoices", 77, "35", {"product": "ssn"},
            session_factory=FakeSession,
        )
        self.assertIsNone(result)
        self.assertEqual(FakeSession.requested_urls, [])

    async def test_provider_error_fails_closed(self):
        FakeSession.response_payload = {"success": False, "message": "temporary error"}
        FakeSession.response_status = 503
        result = await self._find()
        self.assertEqual(result["state"], "blocked")

    async def test_unknown_table_is_rejected(self):
        with self.assertRaises(ValueError):
            await find_reusable_invoice(
                self.database_path, "https://wolvpay.com/api/v1", "test-key",
                "not_a_table", 77, "35", session_factory=FakeSession,
            )


    async def test_wallet_topup_active_invoice_is_reused(self):
        with sqlite3.connect(self.database_path) as db:
            db.execute(
                """CREATE TABLE wallet_topup_invoices (
                    invoice_id TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                )"""
            )
            db.execute(
                "INSERT INTO wallet_topup_invoices VALUES ('TOPUP-1', 77, '25.00', 'PENDING')"
            )
        FakeSession.response_payload = {
            "success": True,
            "data": {
                "invoice_id": "TOPUP-1",
                "status": "AWAITING_PAYMENT",
                "amount": 25,
                "currency": "USD",
                "url": "https://invoices.wolvpay.com/TOPUP-1",
            },
        }
        result = await find_reusable_invoice(
            self.database_path, "https://wolvpay.com/api/v1", "test-key",
            "wallet_topup_invoices", 77, "25.00", session_factory=FakeSession,
        )
        self.assertEqual(result["state"], "active")
        self.assertEqual(result["invoice_id"], "TOPUP-1")

    async def test_wallet_topup_provider_amount_mismatch_fails_closed(self):
        with sqlite3.connect(self.database_path) as db:
            db.execute(
                """CREATE TABLE wallet_topup_invoices (
                    invoice_id TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                )"""
            )
            db.execute(
                "INSERT INTO wallet_topup_invoices VALUES ('TOPUP-2', 77, '25.00', 'PENDING')"
            )
        FakeSession.response_payload = {
            "success": True,
            "data": {
                "invoice_id": "TOPUP-2",
                "status": "AWAITING_PAYMENT",
                "amount": 24,
                "currency": "USD",
                "url": "https://invoices.wolvpay.com/TOPUP-2",
            },
        }
        result = await find_reusable_invoice(
            self.database_path, "https://wolvpay.com/api/v1", "test-key",
            "wallet_topup_invoices", 77, "25.00", session_factory=FakeSession,
        )
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["reason"], "amount_mismatch")

    async def test_concurrent_wallet_topup_lookups_reuse_the_same_pending_invoice(self):
        import asyncio

        with sqlite3.connect(self.database_path) as db:
            db.execute(
                """CREATE TABLE wallet_topup_invoices (
                    invoice_id TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                )"""
            )
            db.execute(
                "INSERT INTO wallet_topup_invoices VALUES ('TOPUP-3', 77, '25.00', 'PENDING')"
            )
        FakeSession.response_payload = {
            "success": True,
            "data": {
                "invoice_id": "TOPUP-3",
                "status": "AWAITING_PAYMENT",
                "amount": 25,
                "currency": "USD",
                "url": "https://invoices.wolvpay.com/TOPUP-3",
            },
        }

        async def lookup():
            return await find_reusable_invoice(
                self.database_path, "https://wolvpay.com/api/v1", "test-key",
                "wallet_topup_invoices", 77, "25.00", session_factory=FakeSession,
            )

        first, second = await asyncio.gather(lookup(), lookup())
        self.assertEqual(first["invoice_id"], "TOPUP-3")
        self.assertEqual(second["invoice_id"], "TOPUP-3")
        self.assertEqual(first["state"], "active")
        self.assertEqual(second["state"], "active")


if __name__ == "__main__":
    unittest.main()
