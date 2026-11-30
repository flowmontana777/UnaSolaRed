import ast
import unittest
from pathlib import Path


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
TREE = ast.parse(BOT_PATH.read_text(encoding="utf-8"))


class WolvPayWebhookIdentityTests(unittest.TestCase):
    def test_webhook_checks_global_invoice_identity_before_table_lookup(self):
        webhook = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "wolvpay_webhook"
        )
        resolver_lines = [
            node.lineno
            for node in ast.walk(webhook)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "resolve_invoice_source"
        ]
        invoice_lookup_lines = [
            node.lineno
            for node in ast.walk(webhook)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
            and any(
                isinstance(arg, ast.Constant)
                and isinstance(arg.value, str)
                and "dayler_invoices" in arg.value
                for arg in node.args
            )
        ]
        self.assertTrue(resolver_lines, "Webhook must run the global invoice identity resolver.")
        self.assertTrue(invoice_lookup_lines, "Webhook must retain its supported invoice-table lookup.")
        self.assertLess(
            min(resolver_lines),
            min(invoice_lookup_lines),
            "Global identity validation must happen before selecting a source table.",
        )


    def test_ambiguous_notification_errors_keep_claim_until_stale_recovery(self):
        source = BOT_PATH.read_text(encoding="utf-8")
        self.assertNotIn(
            "SET customer_sent=0, customer_claimed_at=NULL WHERE invoice_id=? AND customer_sent=2",
            source,
        )
        self.assertNotIn(
            "SET admin_sent=0, admin_claimed_at=NULL WHERE invoice_id=? AND admin_sent=2",
            source,
        )
        self.assertIn(
            "COALESCE(customer_claimed_at, '1970-01-01') < datetime('now','-5 minutes')",
            source,
        )
        self.assertIn(
            "COALESCE(admin_claimed_at, '1970-01-01') < datetime('now','-5 minutes')",
            source,
        )

    def test_intermediate_status_errors_do_not_release_notification_claim(self):
        source = BOT_PATH.read_text(encoding="utf-8")
        self.assertNotIn(
            "f\"UPDATE wolvpay_status_notifications SET {flag_column}=0, \"",
            source,
        )

if __name__ == "__main__":
    unittest.main()
