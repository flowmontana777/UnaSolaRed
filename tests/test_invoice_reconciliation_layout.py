import ast
import unittest
from pathlib import Path

BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
SOURCE = BOT_PATH.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


class InvoiceReconciliationLayoutTests(unittest.TestCase):
    def test_report_uses_real_newlines_and_structured_sections(self):
        handler = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "admin_invoice_reconciliation"
        )
        source = ast.get_source_segment(SOURCE, handler)
        self.assertIn('"\\n".join(lines)', source)
        self.assertNotIn('admin_terminal_report("\\n".join(lines))', source)
        self.assertIn("RESUMEN GENERAL", source)
        self.assertIn("CASO {index:03d}", source)
        self.assertIn("SOLO LECTURA", source)
        self.assertIn('"DELIVERY_FAILED"', source)
        self.assertIn('"DELIVERY_REVIEW"', source)
        self.assertIn('"PENDIENTES / SIN ENTREGA"', source)

    def test_report_has_filter_pagination_and_csv_export_actions(self):
        handler = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "admin_invoice_reconciliation"
        )
        source = ast.get_source_segment(SOURCE, handler)
        self.assertIn("admin_invoice_reconciliation_export:{filter_key}", source)
        self.assertIn("admin_invoice_reconciliation:{filter_key}:{page-1}", source)
        self.assertIn("admin_invoice_reconciliation:{filter_key}:{page+1}", source)
        self.assertIn('style="success" if filter_key == key else None', source)
        self.assertIn("for offset in range(0, len(filter_buttons), 2)", source)
        self.assertIn('InlineKeyboardButton("▤ EXPORTAR CSV"', source)
        self.assertIn('InlineKeyboardButton("↻ ACTUALIZAR"', source)
        self.assertIn('InlineKeyboardButton("⌂ VOLVER AL PANEL"', source)
        self.assertIn('buttons.append([\n            InlineKeyboardButton("↻ ACTUALIZAR"', source)
        self.assertIn('buttons.append([\n            InlineKeyboardButton("⌂ VOLVER AL PANEL"', source)

    def test_reconciliation_does_not_write_to_database(self):
        handler = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "admin_invoice_reconciliation"
        )
        source = ast.get_source_segment(SOURCE, handler)
        self.assertNotIn("UPDATE ", source)
        self.assertNotIn("INSERT INTO ", source)
        self.assertNotIn("DELETE FROM ", source)


    def test_missing_delivery_csv_matches_screen_filter_states(self):
        handler = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "export_admin_invoice_reconciliation"
        )
        source = ast.get_source_segment(SOURCE, handler)
        for status in (
            "NO_DELIVERY_RECORD",
            "DELIVERY_FAILED",
            "DELIVERY_REVIEW",
            "DELIVERY_RETRY_READY",
            "DELIVERY_UNKNOWN",
            "DELIVERY_PENDING",
        ):
            with self.subTest(status=status):
                self.assertIn(status, source)

    def test_delivery_pending_has_a_friendly_label(self):
        handler = next(
            node for node in TREE.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "admin_invoice_reconciliation"
        )
        source = ast.get_source_segment(SOURCE, handler)
        self.assertIn('"DELIVERY_PENDING": "ENTREGA PENDIENTE"', source)



if __name__ == "__main__":
    unittest.main()


class InvoiceReconciliationCustomerIdentityTests(unittest.TestCase):
    def test_reconciliation_uses_saved_customer_identity(self):
        source = Path("bot.py").read_text(encoding="utf-8")
        self.assertIn("customer_identity = {}", source)
        self.assertIn('"customer_name": identity.get("full_name", "")', source)
        self.assertIn('"username": identity.get("username", "")', source)
        self.assertIn('f"│ USUARIO: @{username}"', source)
        self.assertIn('TELEGRAM ID:', source)
