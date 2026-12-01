import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from invoice_reuse import find_reusable_invoice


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
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, *args, **kwargs):
        return FakeResponse(self.payload, self.status)


class WolvPayPaidInvoiceReuseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.database_path = str(Path(self.tmp.name) / "payments.sqlite3")
        with sqlite3.connect(self.database_path) as db:
            db.execute(
                "CREATE TABLE pages_invoices (invoice_id TEXT, telegram_id INTEGER, amount TEXT, status TEXT, quantity INTEGER)"
            )
            db.execute(
                "INSERT INTO pages_invoices VALUES ('inv-123', 77, '17.00', 'PENDING', 1)"
            )

    def tearDown(self):
        self.tmp.cleanup()

    async def test_paid_provider_invoice_is_returned_as_paid_and_not_as_no_match(self):
        payload = {"success": True, "data": {
            "invoice_id": "inv-123", "amount": "17.00",
            "currency": "USD", "status": "PAID",
        }}
        result = await find_reusable_invoice(
            self.database_path, "https://payments.example", "test-key",
            "pages_invoices", 77, "17.00",
            session_factory=lambda: FakeSession(payload),
        )
        self.assertEqual(result, {"state": "paid", "invoice_id": "inv-123"})
        with sqlite3.connect(self.database_path) as db:
            status = db.execute(
                "SELECT status FROM pages_invoices WHERE invoice_id='inv-123'"
            ).fetchone()[0]
        self.assertEqual(status, "PAID")

    async def test_paid_status_with_amount_mismatch_does_not_mark_local_invoice_paid(self):
        payload = {"success": True, "data": {
            "invoice_id": "inv-123", "amount": "1.00",
            "currency": "USD", "status": "PAID",
        }}
        result = await find_reusable_invoice(
            self.database_path, "https://payments.example", "test-key",
            "pages_invoices", 77, "17.00",
            session_factory=lambda: FakeSession(payload),
        )
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["reason"], "amount_mismatch")
        with sqlite3.connect(self.database_path) as db:
            status = db.execute(
                "SELECT status FROM pages_invoices WHERE invoice_id='inv-123'"
            ).fetchone()[0]
        self.assertEqual(status, "PENDING")


if __name__ == "__main__":
    unittest.main()
