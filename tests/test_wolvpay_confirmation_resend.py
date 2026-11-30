import ast
import unittest
from pathlib import Path


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
TREE = ast.parse(BOT_PATH.read_text(encoding="utf-8"))


class WolvPayConfirmationResendTests(unittest.TestCase):
    def test_resend_requires_global_invoice_resolution_and_paid_status(self):
        handler = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "admin_resend_payment_confirmation"
        )
        resolver_calls = [
            node for node in ast.walk(handler)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "resolve_invoice_source"
        ]
        self.assertEqual(len(resolver_calls), 1)
        self.assertEqual(len(resolver_calls[0].args), 2,
                         "Global resolver must not be filtered by customer or status.")
        source = ast.get_source_segment(BOT_PATH.read_text(encoding="utf-8"), handler)
        self.assertIn("payment_status", source)
        self.assertIn("!= \"PAID\"", source)
        self.assertIn("resolve_error == \"AMBIGUOUS\"", source)

    def test_resend_claim_is_atomic_and_only_allows_failed_unsent_notifications(self):
        handler = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "admin_resend_payment_confirmation"
        )
        source = ast.get_source_segment(BOT_PATH.read_text(encoding="utf-8"), handler)
        self.assertIn('db.execute("BEGIN IMMEDIATE")', source)
        self.assertIn("image_status='FAILED'", source)
        self.assertIn("customer_sent=0 AND admin_sent=0", source)
        self.assertIn("image_status='SENDING'", source)
        self.assertIn("image_status='SENT'", source)

    def test_resend_records_admin_audit_and_is_registered_only_on_admin_app(self):
        handler = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "admin_resend_payment_confirmation"
        )
        source = ast.get_source_segment(BOT_PATH.read_text(encoding="utf-8"), handler)
        self.assertIn("wolvpay_resend_audit", source)
        self.assertIn("admin_id", source)
        self.assertIn("admin_username", source)
        build_admin = next(
            node for node in TREE.body
            if isinstance(node, ast.FunctionDef) and node.name == "build_admin_application"
        )
        registered = [
            node for node in ast.walk(build_admin)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_handler"
        ]
        self.assertTrue(any(
            any(isinstance(arg, ast.Call)
                and isinstance(arg.func, ast.Name)
                and arg.func.id == "CommandHandler"
                and len(arg.args) >= 2
                and isinstance(arg.args[0], ast.Constant)
                and arg.args[0].value == "reenviarconfirmacion"
                for arg in call.args)
            for call in registered
        ))


    def test_ambiguous_resend_error_keeps_notification_in_sending(self):
        handler = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "admin_resend_payment_confirmation"
        )
        source = ast.get_source_segment(BOT_PATH.read_text(encoding="utf-8"), handler)
        self.assertNotIn("SET image_status='FAILED', image_claimed_at=NULL", source)
        self.assertIn("outcome='UNKNOWN'", source)
        self.assertIn("reserva SENDING", source)

    def test_manual_confirmation_error_does_not_release_sending_claim(self):
        handler = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "admin_invoice_action"
        )
        source = ast.get_source_segment(BOT_PATH.read_text(encoding="utf-8"), handler)
        self.assertNotIn("SET image_status='FAILED', image_claimed_at=NULL", source)
        self.assertIn("La reserva se conserva", source)
        self.assertIn("5 minutos", source)

if __name__ == "__main__":
    unittest.main()
