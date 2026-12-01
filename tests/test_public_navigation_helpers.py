import unittest
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class PublicNavigationHelpersTests(unittest.TestCase):
    def test_more_button_keeps_service_specific_callback_prefix(self):
        start = SOURCE.index("def more_button(")
        end = SOURCE.index("\n\ndef back_button(", start)
        block = SOURCE[start:end]
        self.assertIn('"ℹ️ Necesito saber de la Vuelta"', block)
        self.assertIn('callback_data=f"more_{service_id}"', block)

    def test_back_button_keeps_default_and_custom_destination(self):
        start = SOURCE.index("def back_button(")
        end = SOURCE.index("# =====================================\n# MODO DIGITAL", start)
        block = SOURCE[start:end]
        self.assertIn('def back_button(destination="menu_home")', block)
        self.assertIn("callback_data=destination", block)
        self.assertIn('"⬅️ Volver al menú principal"', block)


if __name__ == "__main__":
    unittest.main()
