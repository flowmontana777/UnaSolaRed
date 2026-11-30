import ast
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
TREE = ast.parse(BOT_PATH.read_text(encoding="utf-8"))
NODE = next(
    node for node in TREE.body
    if isinstance(node, ast.FunctionDef)
    and node.name == "update_invoice_delivery_status"
)
RESOLVER_NODE = next(
    node for node in TREE.body
    if isinstance(node, ast.FunctionDef)
    and node.name == "resolve_invoice_source"
)
RESERVE_NODE = next(
    node for node in TREE.body
    if isinstance(node, ast.FunctionDef)
    and node.name == "reserve_invoice_delivery"
)
ENSURE_NODE = next(
    node for node in TREE.body
    if isinstance(node, ast.FunctionDef)
    and node.name == "ensure_invoice_delivery_schema"
)
class TestLogger:
    @staticmethod
    def warning(*args, **kwargs):
        pass

NAMESPACE = {
    "datetime": datetime,
    "ZoneInfo": ZoneInfo,
    "sqlite3": sqlite3,
    "ensure_invoice_delivery_schema": lambda db: None,
    "logger": TestLogger(),
}
exec(compile(ast.Module(body=[NODE, RESOLVER_NODE, RESERVE_NODE, ENSURE_NODE], type_ignores=[]), str(BOT_PATH), "exec"), NAMESPACE)
update_status = NAMESPACE["update_invoice_delivery_status"]
resolve_source = NAMESPACE["resolve_invoice_source"]
reserve_delivery = NAMESPACE["reserve_invoice_delivery"]
NAMESPACE["INVOICE_TABLES"] = ("bill_invoices", "demo_bot_invoices")


class DeliveryStatusIdentityTests(unittest.TestCase):
    def test_customer_status_index_is_idempotent_and_preserves_legacy_rows(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("""
                CREATE TABLE invoice_delivery_status (
                    invoice_id TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL,
                    delivered_by INTEGER NOT NULL DEFAULT 0,
                    delivered_at TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'SENT'
                )
            """)
            db.execute(
                "INSERT INTO invoice_delivery_status "
                "(invoice_id, telegram_id, status) VALUES ('INV-INDEX', 321, 'REVIEW')"
            )
            NAMESPACE["ensure_invoice_delivery_schema"](db)
            NAMESPACE["ensure_invoice_delivery_schema"](db)
            indexes = {row[1] for row in db.execute("PRAGMA index_list(invoice_delivery_status)")}
            self.assertIn("idx_invoice_delivery_customer_status", indexes)
            self.assertEqual(
                db.execute("SELECT telegram_id, status FROM invoice_delivery_status WHERE invoice_id='INV-INDEX'").fetchone(),
                (321, "REVIEW"),
            )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        NAMESPACE["DATABASE_PATH"] = str(Path(self.temp.name) / "test.sqlite3")
        with sqlite3.connect(NAMESPACE["DATABASE_PATH"]) as db:
            db.execute("""
                CREATE TABLE invoice_delivery_status (
                    invoice_id TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL,
                    delivered_by INTEGER NOT NULL DEFAULT 0,
                    delivered_at TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'SENDING',
                    attempted_at TEXT,
                    last_error TEXT
                )
            """)
            db.execute("""
                CREATE TABLE invoice_delivery_attempts (
                    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    invoice_id TEXT NOT NULL,
                    telegram_id INTEGER NOT NULL,
                    delivered_by INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    attempted_at TEXT,
                    finished_at TEXT,
                    last_error TEXT
                )
            """)
            db.execute(
                "INSERT INTO invoice_delivery_status "
                "(invoice_id, telegram_id, status) VALUES ('INV-A', 101, 'SENDING')"
            )
            db.execute(
                "INSERT INTO invoice_delivery_attempts "
                "(invoice_id, telegram_id, status) VALUES ('INV-A', 101, 'SENDING')"
            )
            db.execute("CREATE TABLE bill_invoices (invoice_id TEXT, telegram_id INTEGER, status TEXT)")
            db.execute("CREATE TABLE demo_bot_invoices (invoice_id TEXT, telegram_id INTEGER, status TEXT)")

    def tearDown(self):
        self.temp.cleanup()

    def test_matching_customer_status_and_attempt_are_updated(self):
        update_status("INV-A", "SENT", 101)
        with sqlite3.connect(NAMESPACE["DATABASE_PATH"]) as db:
            status = db.execute(
                "SELECT status, delivered_at FROM invoice_delivery_status WHERE invoice_id='INV-A'"
            ).fetchone()
            attempt = db.execute(
                "SELECT status, finished_at FROM invoice_delivery_attempts WHERE invoice_id='INV-A'"
            ).fetchone()
        self.assertEqual(status[0], "SENT")
        self.assertTrue(status[1])
        self.assertEqual(attempt[0], "SENT")
        self.assertTrue(attempt[1])

    def test_wrong_customer_cannot_change_delivery_or_attempt(self):
        update_status("INV-A", "REVIEW", 202, "wrong customer")
        with sqlite3.connect(NAMESPACE["DATABASE_PATH"]) as db:
            status = db.execute(
                "SELECT status, last_error FROM invoice_delivery_status WHERE invoice_id='INV-A'"
            ).fetchone()
            attempt = db.execute(
                "SELECT status, finished_at, last_error FROM invoice_delivery_attempts WHERE invoice_id='INV-A'"
            ).fetchone()
        self.assertEqual(status, ("SENDING", None))
        self.assertEqual(attempt, ("SENDING", None, None))

    def test_duplicate_invoice_id_across_customers_is_ambiguous_globally(self):
        with sqlite3.connect(NAMESPACE["DATABASE_PATH"]) as db:
            db.execute("INSERT INTO bill_invoices VALUES ('DUP-1', 101, 'PAID')")
            db.execute("INSERT INTO demo_bot_invoices VALUES ('DUP-1', 202, 'PAID')")
            resolved, error = resolve_source(db, "DUP-1", required_status="PAID")
        self.assertIsNone(resolved)
        self.assertEqual(error, "AMBIGUOUS")

    def test_unique_invoice_id_resolves_to_one_customer(self):
        with sqlite3.connect(NAMESPACE["DATABASE_PATH"]) as db:
            db.execute("INSERT INTO bill_invoices VALUES ('UNIQUE-1', 101, 'PAID')")
            resolved, error = resolve_source(db, "UNIQUE-1", required_status="PAID")
        self.assertIsNone(error)
        self.assertEqual(resolved[1]["telegram_id"], 101)

    def test_reservation_blocks_duplicate_id_when_other_record_is_not_paid(self):
        with sqlite3.connect(NAMESPACE["DATABASE_PATH"]) as db:
            db.execute("INSERT INTO bill_invoices VALUES ('DUP-MIXED', 101, 'PAID')")
            db.execute("INSERT INTO demo_bot_invoices VALUES ('DUP-MIXED', 202, 'PENDING')")
            reserved = reserve_delivery(db, "DUP-MIXED", 101, 9001)
            status_count = db.execute(
                "SELECT COUNT(*) FROM invoice_delivery_status WHERE invoice_id='DUP-MIXED'"
            ).fetchone()[0]
            attempt_count = db.execute(
                "SELECT COUNT(*) FROM invoice_delivery_attempts WHERE invoice_id='DUP-MIXED'"
            ).fetchone()[0]
        self.assertFalse(reserved)
        self.assertEqual(status_count, 0)
        self.assertEqual(attempt_count, 0)

    def test_reservation_blocks_duplicate_invoice_id_across_customers(self):
        with sqlite3.connect(NAMESPACE["DATABASE_PATH"]) as db:
            db.execute("INSERT INTO bill_invoices VALUES ('DUP-2', 101, 'PAID')")
            db.execute("INSERT INTO demo_bot_invoices VALUES ('DUP-2', 202, 'PAID')")
            reserved = reserve_delivery(db, "DUP-2", 101, 9001)
            status_count = db.execute(
                "SELECT COUNT(*) FROM invoice_delivery_status WHERE invoice_id='DUP-2'"
            ).fetchone()[0]
            attempt_count = db.execute(
                "SELECT COUNT(*) FROM invoice_delivery_attempts WHERE invoice_id='DUP-2'"
            ).fetchone()[0]
        self.assertFalse(reserved)
        self.assertEqual(status_count, 0)
        self.assertEqual(attempt_count, 0)

    def test_reservation_rejects_invoice_owned_by_another_customer(self):
        with sqlite3.connect(NAMESPACE["DATABASE_PATH"]) as db:
            db.execute("INSERT INTO bill_invoices VALUES ('UNIQUE-2', 101, 'PAID')")
            reserved = reserve_delivery(db, "UNIQUE-2", 202, 9001)
        self.assertFalse(reserved)

    def test_unique_invoice_reserves_status_and_attempt(self):
        with sqlite3.connect(NAMESPACE["DATABASE_PATH"]) as db:
            db.execute("INSERT INTO bill_invoices VALUES ('UNIQUE-3', 101, 'PAID')")
            reserved = reserve_delivery(db, "UNIQUE-3", 101, 9001)
            status = db.execute(
                "SELECT telegram_id, status FROM invoice_delivery_status WHERE invoice_id='UNIQUE-3'"
            ).fetchone()
            attempt = db.execute(
                "SELECT telegram_id, status FROM invoice_delivery_attempts WHERE invoice_id='UNIQUE-3'"
            ).fetchone()
        self.assertTrue(reserved)
        self.assertEqual(status, (101, "SENDING"))
        self.assertEqual(attempt, (101, "SENDING"))

    def test_invalid_status_is_rejected(self):
        with self.assertRaises(ValueError):
            update_status("INV-A", "UNKNOWN", 101)


if __name__ == "__main__":
    unittest.main()
