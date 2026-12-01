import ast
import sqlite3
import unittest
from decimal import Decimal
from pathlib import Path


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
TREE = ast.parse(BOT_PATH.read_text(encoding="utf-8"))
HELPERS = {
    node.name: node
    for node in TREE.body
    if isinstance(node, ast.FunctionDef)
    and node.name in {"ensure_wallet_tables", "credit_wallet_topup"}
}
MODULE = ast.Module(
    body=[HELPERS["ensure_wallet_tables"], HELPERS["credit_wallet_topup"]],
    type_ignores=[],
)
NAMESPACE = {"sqlite3": sqlite3, "Decimal": Decimal, "RuntimeError": RuntimeError, "ValueError": ValueError}
exec(compile(MODULE, str(BOT_PATH), "exec"), NAMESPACE)
ensure_wallet_tables = NAMESPACE["ensure_wallet_tables"]
credit_wallet_topup = NAMESPACE["credit_wallet_topup"]


class WalletTopupIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        ensure_wallet_tables(self.db)
        self.db.execute(
            "INSERT INTO wallet_topup_invoices (invoice_id, telegram_id, amount, status) "
            "VALUES ('INV-100', 77, '25.00', 'PAID')"
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_same_paid_invoice_is_credited_only_once(self):
        self.db.execute("BEGIN IMMEDIATE")
        first = credit_wallet_topup(self.db, "INV-100", 77, "25.00")
        self.db.commit()

        self.db.execute("BEGIN IMMEDIATE")
        second = credit_wallet_topup(self.db, "INV-100", 77, "25.00")
        self.db.commit()

        balance = self.db.execute(
            "SELECT balance FROM unared_wallets WHERE telegram_id=77"
        ).fetchone()[0]
        ledger_count = self.db.execute(
            "SELECT COUNT(*) FROM unared_wallet_ledger WHERE invoice_id='INV-100'"
        ).fetchone()[0]
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(Decimal(balance), Decimal("25.00"))
        self.assertEqual(ledger_count, 1)

    def test_wrong_customer_cannot_receive_topup(self):
        self.db.execute("BEGIN IMMEDIATE")
        with self.assertRaises(ValueError):
            credit_wallet_topup(self.db, "INV-100", 88, "25.00")
        self.db.rollback()
        self.assertIsNone(
            self.db.execute("SELECT balance FROM unared_wallets WHERE telegram_id=88").fetchone()
        )

    def test_wrong_amount_cannot_receive_topup(self):
        self.db.execute("BEGIN IMMEDIATE")
        with self.assertRaises(ValueError):
            credit_wallet_topup(self.db, "INV-100", 77, "250.00")
        self.db.rollback()
        self.assertIsNone(
            self.db.execute("SELECT balance FROM unared_wallets WHERE telegram_id=77").fetchone()
        )

    def test_unpaid_invoice_cannot_receive_topup(self):
        self.db.execute(
            "UPDATE wallet_topup_invoices SET status='PENDING' WHERE invoice_id='INV-100'"
        )
        self.db.commit()
        self.db.execute("BEGIN IMMEDIATE")
        with self.assertRaises(ValueError):
            credit_wallet_topup(self.db, "INV-100", 77, "25.00")
        self.db.rollback()
        self.assertIsNone(
            self.db.execute("SELECT balance FROM unared_wallets WHERE telegram_id=77").fetchone()
        )

    def test_credit_requires_an_existing_transaction(self):
        with self.assertRaises(RuntimeError):
            credit_wallet_topup(self.db, "INV-100", 77, "25.00")


if __name__ == "__main__":
    unittest.main()
