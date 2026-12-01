import ast
import unittest
from pathlib import Path


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
TREE = ast.parse(BOT_PATH.read_text(encoding="utf-8"))


class WolvPayReminderReconciliationTests(unittest.TestCase):
    def test_paid_webhook_stops_active_reminders_after_local_paid_confirmation(self):
        webhook = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "wolvpay_webhook"
        )
        source = ast.get_source_segment(
            BOT_PATH.read_text(encoding="utf-8"), webhook
        )
        self.assertIn("ensure_invoice_reminder_schema(db)", source)
        self.assertIn(
            'stop_invoice_reminders_for_provider_status(db, invoice_id, "PAID")',
            source,
        )
        paid_update = source.index("SET status = 'PAID'")
        reminder_stop = source.index(
            'stop_invoice_reminders_for_provider_status(db, invoice_id, "PAID")'
        )
        self.assertLess(paid_update, reminder_stop)

    def test_reminder_reconciliation_does_not_change_invoice_cancel_state(self):
        source = BOT_PATH.read_text(encoding="utf-8")
        webhook = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "wolvpay_webhook"
        )
        webhook_source = ast.get_source_segment(source, webhook)
        self.assertNotIn("SET status='CANCELLED'", webhook_source)
        self.assertIn("stop_invoice_reminders_for_provider_status", webhook_source)


if __name__ == "__main__":
    unittest.main()
