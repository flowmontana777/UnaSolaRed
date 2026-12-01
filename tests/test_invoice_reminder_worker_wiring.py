import ast
import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


class InvoiceReminderWorkerWiringTests(unittest.TestCase):
    def test_pending_invoice_notification_registers_reminder_once(self):
        function = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "notify_invoice_pending"
        )
        source = ast.get_source_segment(SOURCE, function)
        self.assertIn("reminder_number is None and invoice_url", source)
        self.assertIn("schedule_invoice_reminders(", source)
        self.assertIn("customer_delivery_ok = False", source)
        self.assertIn("return customer_delivery_ok", source)

    def test_worker_checks_wolvpay_before_sending_reminder(self):
        function = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "invoice_reminder_worker"
        )
        source = ast.get_source_segment(SOURCE, function)
        self.assertIn("claim_due_invoice_reminder(", source)
        self.assertIn("/invoices/{quote(", source)
        self.assertIn("provider_status in {\"PAID\", \"EXPIRED\"}", source)
        self.assertIn("invoice_reminder_claim_is_active(", source)
        self.assertIn("send_customer=True", source)
        self.assertIn("send_admin=False", source)
        self.assertIn("mark_invoice_reminder_delivery_unknown(", source)

    def test_ambiguous_telegram_send_is_never_retried_as_a_fresh_reminder(self):
        source = function_source = next(
            ast.get_source_segment(SOURCE, node)
            for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "invoice_reminder_worker"
        )
        self.assertIn("send_attempted = True", source)
        self.assertIn("if send_attempted:", source)
        self.assertIn("mark_invoice_reminder_delivery_unknown(", source)
        self.assertIn("Telegram accepted the reminder but ledger completion was not confirmed", source)

    def test_worker_is_started_only_by_the_main_application(self):
        main = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "main"
        )
        source = ast.get_source_segment(SOURCE, main)
        self.assertIn('app.create_task(invoice_reminder_worker(app)', source)
        self.assertIn('if WOLVPAY_API_KEY:', source)

    def test_reminder_worker_does_not_use_admin_application_or_admin_token(self):
        function = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "invoice_reminder_worker"
        )
        source = ast.get_source_segment(SOURCE, function)
        self.assertNotIn("build_admin_application", source)
        self.assertNotIn("ADMIN_BOT_TOKEN", source)
        self.assertNotIn("admin_bot_callbacks", source)


if __name__ == "__main__":
    unittest.main()
