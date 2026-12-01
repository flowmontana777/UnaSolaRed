import ast
import sqlite3
import unittest
from pathlib import Path


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
TREE = ast.parse(BOT_PATH.read_text(encoding="utf-8"))
HELPER_NODE = next(
    node for node in TREE.body
    if isinstance(node, ast.FunctionDef)
    and node.name == "insert_demo_bot_invoice"
)
NAMESPACE = {"sqlite3": sqlite3}
exec(
    compile(ast.Module(body=[HELPER_NODE], type_ignores=[]), str(BOT_PATH), "exec"),
    NAMESPACE,
)
insert_invoice = NAMESPACE["insert_demo_bot_invoice"]


class DemoInvoiceSchemaCompatibilityTests(unittest.TestCase):
    def _assert_invoice_insert_succeeds(self, extra_column):
        with sqlite3.connect(":memory:") as db:
            db.execute(
                """CREATE TABLE demo_bot_invoices (
                    invoice_id TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL,
                    product TEXT NOT NULL,
                    username TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                    %s
                )""" % extra_column
            )
            insert_invoice(
                db, "INV-DEMO-1", 12345, "35.00", "otp", "cliente"
            )
            row = db.execute(
                """SELECT invoice_id, telegram_id, amount, product, username, status
                   FROM demo_bot_invoices WHERE invoice_id = 'INV-DEMO-1'"""
            ).fetchone()
        self.assertEqual(
            row, ("INV-DEMO-1", 12345, "35.00", "otp", "cliente", "PENDING")
        )

    def test_insert_supports_current_six_column_schema(self):
        self._assert_invoice_insert_succeeds("")

    def test_insert_supports_legacy_seven_column_schema_with_default(self):
        self._assert_invoice_insert_succeeds(", legacy_reference TEXT NOT NULL DEFAULT ''")


if __name__ == "__main__":
    unittest.main()
