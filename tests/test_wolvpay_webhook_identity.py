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


if __name__ == "__main__":
    unittest.main()
