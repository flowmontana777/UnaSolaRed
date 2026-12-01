import ast
import unittest
from pathlib import Path


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
SOURCE = BOT_PATH.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


class ReusedInvoiceReminderCoverageTests(unittest.TestCase):
    def test_active_reused_invoice_is_registered_with_idempotent_reminder_ledger(self):
        function = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "reuse_pending_invoice_if_available"
        )
        source = ast.get_source_segment(SOURCE, function)
        active_branch = source[source.index('if existing.get("state") != "active":'):]
        self.assertIn("schedule_invoice_reminders(", active_branch)
        self.assertIn('invoice_url = existing["invoice_url"]', active_branch)
        self.assertIn("INSERT OR IGNORE", (
            (Path(__file__).resolve().parents[1] / "invoice_reminders.py")
            .read_text(encoding="utf-8")
        ))

    def test_reuse_helper_does_not_reactivate_a_customer_stopped_sequence(self):
        module = (Path(__file__).resolve().parents[1] / "invoice_reminders.py").read_text(encoding="utf-8")
        schedule_start = module.index("def schedule_invoice_reminders(")
        claim_start = module.index("def claim_due_invoice_reminder(", schedule_start)
        schedule_source = module[schedule_start:claim_start]
        self.assertIn("INSERT OR IGNORE", schedule_source)
        self.assertNotIn("ON CONFLICT", schedule_source)
        self.assertNotIn("status='ACTIVE' WHERE invoice_id", schedule_source)


if __name__ == "__main__":
    unittest.main()
