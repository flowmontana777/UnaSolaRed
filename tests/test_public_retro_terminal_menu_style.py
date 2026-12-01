import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class PublicRetroTerminalMenuStyleTests(unittest.TestCase):
    def test_primary_public_sections_use_neon_success_accent(self):
        start = SOURCE.index("def public_menu_button(")
        end = SOURCE.index("\n\ndef public_terminal_message", start)
        helper = SOURCE[start:end]
        self.assertIn('"menu_banks", "remesas", "pagos", "amazon", "apple"', helper)
        self.assertIn('"vuelos", "digital", "menu_tools", "my_profile"', helper)
        self.assertIn('if style is None and action in primary_sections:', helper)
        self.assertIn('elif style is None and callback_data and not action.startswith(', helper)
        self.assertIn('("av:", "ap:", "view_customer:", "notify_customer:", "admin_")', helper)
        self.assertIn('style = "success"', helper)

    def test_main_menu_keeps_original_callbacks_and_labels(self):
        start = SOURCE.index("def main_menu(user=None):")
        end = SOURCE.index("\n\n# =====================================", start)
        menu = SOURCE[start:end]
        for callback in (
            "menu_banks", "remesas", "pagos", "amazon", "apple",
            "vuelos", "digital", "menu_tools", "my_profile",
        ):
            with self.subTest(callback=callback):
                self.assertIn(f'callback_data="{callback}"', menu)
        self.assertIn('"💸 Remesas"', menu)
        self.assertIn('"💡 Pago de servicios"', menu)


if __name__ == "__main__":
    unittest.main()
