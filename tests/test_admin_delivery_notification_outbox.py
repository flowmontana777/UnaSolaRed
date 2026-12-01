import ast
import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def function_node(name):
    return next(
        node for node in TREE.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    )


def function_source(name):
    return ast.get_source_segment(SOURCE, function_node(name))


class AdminDeliveryNotificationOutboxTests(unittest.TestCase):
    def test_notification_is_persisted_once_per_invoice(self):
        schema = function_source("ensure_admin_delivery_notification_schema")
        enqueue = function_source("notify_admin_delivery_completed")
        self.assertIn("admin_delivery_notifications", schema)
        self.assertIn("invoice_id TEXT PRIMARY KEY", schema)
        self.assertIn("INSERT OR IGNORE", enqueue)
        self.assertIn("status, attempts, next_attempt_at, created_at", enqueue)
        self.assertNotIn(".send_message(", enqueue)

    def test_worker_claims_pending_notifications_atomically(self):
        worker = function_source("admin_delivery_notification_worker")
        self.assertIn("BEGIN IMMEDIATE", worker)
        self.assertIn("status='PENDING'", worker)
        self.assertIn("status='SENDING'", worker)
        self.assertIn("attempts=attempts+1", worker)
        self.assertIn("status='SENT'", worker)

    def test_ambiguous_send_results_are_reviewed_not_resent(self):
        worker = function_source("admin_delivery_notification_worker")
        self.assertIn('{"BadRequest", "RetryAfter"}', worker)
        self.assertIn('else "REVIEW"', worker)
        self.assertIn("status='REVIEW'", worker)
        self.assertIn("claimed_at < datetime('now', '-5 minutes')", worker)

    def test_confirmed_rejections_have_bounded_retries(self):
        worker = function_source("admin_delivery_notification_worker")
        self.assertIn('claim["attempts"] < 3', worker)
        self.assertIn("next_attempt_at", worker)
        self.assertIn("timedelta(seconds=delay)", worker)

    def test_worker_is_started_by_main_application(self):
        main = function_source("main")
        self.assertIn("admin_delivery_notification_worker(app)", main)
        self.assertIn('name="unared-admin-delivery-notifications"', main)

    def test_delivery_paths_still_call_the_outbox_enqueue_function(self):
        callsites = [
            node for node in ast.walk(TREE)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "notify_admin_delivery_completed"
        ]
        self.assertGreaterEqual(len(callsites), 5)


if __name__ == "__main__":
    unittest.main()
