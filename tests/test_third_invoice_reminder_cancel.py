import ast
import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def function_source(name):
    node = next(
        item for item in TREE.body
        if isinstance(item, ast.AsyncFunctionDef) and item.name == name
    )
    return ast.get_source_segment(SOURCE, node)


class ThirdInvoiceReminderCancelTests(unittest.TestCase):
    def test_cancel_button_is_only_added_to_third_reminder(self):
        source = function_source("notify_invoice_pending")
        self.assertIn("if reminder_number == REMINDER_COUNT", source)
        self.assertIn('"❌ CANCELAR PAGO"', source)
        self.assertIn('callback_data=f"cancel_invoice:{invoice_id}"', source)

    def test_third_reminder_text_matches_actual_button_availability(self):
        source = function_source("notify_invoice_pending")
        self.assertIn("cancel_button_available =", source)
        self.assertIn("if cancel_button_available:", source)
        self.assertIn("if cancel_button_available else", source)
        self.assertIn('len(f"cancel_invoice:{invoice_id}".encode("utf-8")) <= 64', source)

    def test_first_and_second_reminders_do_not_offer_cancel_button(self):
        source = function_source("notify_invoice_pending")
        button_condition = source.index("if reminder_number == REMINDER_COUNT")
        button_creation = source.index('"❌ CANCELAR PAGO"', button_condition)
        self.assertGreater(button_creation, button_condition)
        self.assertIn("REMINDER_COUNT = 3", (
            Path(__file__).resolve().parents[1] / "invoice_reminders.py"
        ).read_text(encoding="utf-8"))

    def test_cancel_callback_validates_invoice_owner_before_stopping_reminders(self):
        source = function_source("select_option")
        start = source.index('if choice.startswith("cancel_invoice:"):')
        end = source.index("if should_track_customer(", start)
        callback = source[start:end]
        self.assertIn("resolve_invoice_source(", callback)
        self.assertIn("telegram_id=telegram_id", callback)
        self.assertIn("stop_invoice_reminders(", callback)
        self.assertIn("ensure_invoice_reminder_schema(db)", callback)

    def test_cancel_callback_never_marks_wolvpay_invoice_cancelled(self):
        source = function_source("select_option")
        start = source.index('if choice.startswith("cancel_invoice:"):')
        end = source.index("if should_track_customer(", start)
        callback = source[start:end]
        self.assertNotIn("SET status='CANCELLED'", callback)
        self.assertNotIn("SET status = 'CANCELLED'", callback)
        self.assertIn("Esto no cancela la factura alojada en WolvPay", callback)

    def test_legacy_callback_shape_is_still_parsed_safely(self):
        source = function_source("select_option")
        self.assertIn("elif len(parts) == 3:", source)
        self.assertIn("legacy_table != table_name", source)


if __name__ == "__main__":
    unittest.main()
