import ast
import unittest
from pathlib import Path

from invoice_reminders import REMINDER_COUNT, REMINDER_INTERVAL_SECONDS


ROOT = Path(__file__).resolve().parents[1]
BOT_PATH = ROOT / "bot.py"
SOURCE = BOT_PATH.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def function_source(name):
    node = next(
        item for item in TREE.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        and item.name == name
    )
    return ast.get_source_segment(SOURCE, node)


class PublicBotReleasePreflightTests(unittest.TestCase):
    def test_reminder_policy_is_three_alerts_with_three_minute_spacing(self):
        self.assertEqual(REMINDER_COUNT, 3)
        self.assertEqual(REMINDER_INTERVAL_SECONDS, 180)

    def test_new_hosted_invoice_paths_are_covered_by_reuse_and_reminder_registration(self):
        reuse_tables = set()
        notification_tables = set()
        for node in ast.walk(TREE):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id == "reuse_pending_invoice_if_available" and len(node.args) > 2:
                value = node.args[2]
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    reuse_tables.add(value.value)
            if node.func.id == "notify_invoice_pending" and len(node.args) > 5:
                value = node.args[5]
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    notification_tables.add(value.value)
        self.assertTrue(notification_tables)
        self.assertEqual(reuse_tables, notification_tables)

    def test_reminder_worker_verifies_provider_status_before_customer_send(self):
        worker = function_source("invoice_reminder_worker")
        provider_lookup = worker.index("session.get(")
        provider_status_check = worker.index('provider_status = str(invoice.get("status", "")).strip().upper().replace(" ", "_")')
        customer_send = worker.index("await notify_invoice_pending(")
        self.assertLess(provider_lookup, provider_status_check)
        self.assertLess(provider_status_check, customer_send)
        self.assertIn("invoice_reminder_claim_is_active(", worker)
        self.assertIn("send_admin=False", worker)

    def test_reminder_worker_is_started_only_on_main_bot_when_payment_api_exists(self):
        main = function_source("main")
        self.assertIn("if WOLVPAY_API_KEY:", main)
        self.assertIn("app.create_task(invoice_reminder_worker(app)", main)
        self.assertNotIn("admin_app.create_task(invoice_reminder_worker", main)

    def test_customer_cancel_request_stops_reminders_without_cancelling_hosted_invoice(self):
        notify = function_source("notify_invoice_pending")
        self.assertIn("if cancel_button_available:", notify)
        self.assertIn('"❌ CANCELAR PAGO"', notify)
        self.assertIn("if cancel_button_available else", notify)
        select = function_source("select_option")
        start = select.index('if choice.startswith("cancel_invoice:"):')
        end = select.index("if should_track_customer(", start)
        callback = select[start:end]
        self.assertIn("resolve_invoice_source(", callback)
        self.assertIn("telegram_id=telegram_id", callback)
        self.assertIn("stop_invoice_reminders(", callback)
        self.assertIn("Esto no cancela la factura alojada en WolvPay", callback)
        self.assertNotIn("SET status='CANCELLED'", callback)

    def test_verified_paid_webhook_stops_reminders_and_signature_is_checked_first(self):
        webhook = function_source("wolvpay_webhook")
        self.assertLess(
            webhook.index("hmac.compare_digest"),
            webhook.index("json.loads"),
        )
        self.assertIn(
            'stop_invoice_reminders_for_provider_status(db, invoice_id, "PAID")',
            webhook,
        )

    def test_main_bot_prepares_integrity_and_storage_before_startup(self):
        main = function_source("main")
        self.assertLess(main.index("verify_database_integrity()"), main.index("build_main_application()"))
        self.assertLess(main.index("configure_database_storage()"), main.index("build_main_application()"))
        builder = function_source("build_main_application")
        self.assertIn("public_bot_maintenance_gate", builder)
        self.assertIn("CallbackQueryHandler(select_option)", builder)


if __name__ == "__main__":
    unittest.main()
