import ast
import sqlite3
import unittest
from pathlib import Path


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
TREE = ast.parse(BOT_PATH.read_text(encoding="utf-8"))


class WolvPayStaleClaimRecoveryTests(unittest.TestCase):
    def test_webhook_customer_and_admin_claims_recover_null_timestamps(self):
        webhook = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "wolvpay_webhook"
        )
        sql = "\\n".join(
            node.value for node in ast.walk(webhook)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "customer_sent=2" in node.value or
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "admin_sent=2" in node.value
        )
        self.assertIn("COALESCE(customer_claimed_at, '1970-01-01')", sql)
        self.assertIn("COALESCE(admin_claimed_at, '1970-01-01')", sql)

    def test_null_claim_timestamp_is_reclaimable_after_five_minutes(self):
        with sqlite3.connect(":memory:") as db:
            db.execute(
                "CREATE TABLE claims (customer_sent INTEGER, customer_claimed_at TEXT)"
            )
            db.execute("INSERT INTO claims VALUES (2, NULL)")
            cursor = db.execute(
                """UPDATE claims SET customer_sent=2, customer_claimed_at=CURRENT_TIMESTAMP
                   WHERE customer_sent=0 OR
                   (customer_sent=2 AND COALESCE(customer_claimed_at, '1970-01-01') < datetime('now','-5 minutes'))"""
            )
            self.assertEqual(cursor.rowcount, 1)


if __name__ == "__main__":
    unittest.main()
