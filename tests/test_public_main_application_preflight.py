import ast
import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


class PublicMainApplicationPreflightTests(unittest.TestCase):
    def test_main_application_registers_public_callback_router(self):
        builder = next(
            node for node in TREE.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "build_main_application"
        )
        source = ast.get_source_segment(SOURCE, builder)
        self.assertIn("CallbackQueryHandler(select_option)", source)
        self.assertIn("public_bot_maintenance_gate", source)
        self.assertIn('CommandHandler("start", start)', source)

    def test_invoice_reminder_worker_is_started_by_main_application_not_admin_application(self):
        main = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "main"
        )
        source = ast.get_source_segment(SOURCE, main)
        self.assertIn("app.create_task(invoice_reminder_worker(app)", source)
        self.assertNotIn("admin_app.create_task(invoice_reminder_worker", source)

    def test_cancel_callback_is_reachable_from_the_public_callback_router(self):
        builder = next(
            node for node in TREE.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "build_main_application"
        )
        source = ast.get_source_segment(SOURCE, builder)
        self.assertIn("CallbackQueryHandler(select_option)", source)
        self.assertIn('if choice.startswith("cancel_invoice:"):', SOURCE)


if __name__ == "__main__":
    unittest.main()
