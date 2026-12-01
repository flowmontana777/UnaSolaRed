import ast
import unittest
from pathlib import Path


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
SOURCE = BOT_PATH.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


class HostedInvoiceCreationCoverageTests(unittest.TestCase):
    def test_every_invoice_notification_flow_is_guarded_by_reuse_check(self):
        reuse_tables = set()
        notification_tables = set()
        for node in ast.walk(TREE):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id == "reuse_pending_invoice_if_available" and len(node.args) > 2:
                table = node.args[2]
                if isinstance(table, ast.Constant) and isinstance(table.value, str):
                    reuse_tables.add(table.value)
            if node.func.id == "notify_invoice_pending" and len(node.args) > 5:
                table = node.args[5]
                if isinstance(table, ast.Constant) and isinstance(table.value, str):
                    notification_tables.add(table.value)
        self.assertTrue(notification_tables)
        self.assertEqual(notification_tables, reuse_tables)

    def test_ssn_profile_requests_are_wallet_debit_requests_not_hosted_invoices(self):
        self.assertIn("WALLET-SSN-", SOURCE)
        self.assertIn("entry_type, amount", SOURCE)
        self.assertIn("'SERVICE'", SOURCE)


if __name__ == "__main__":
    unittest.main()
