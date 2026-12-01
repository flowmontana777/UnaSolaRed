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

    def test_public_messages_keep_consistent_terminal_frame(self):
        start = SOURCE.index("def public_terminal_message(")
        end = SOURCE.index("\n\n\ndef more_button", start)
        helper = SOURCE[start:end]
        self.assertIn('"╔════════════════════════════╗\\n"', helper)
        self.assertIn('f"║ UNARED // {module_label:<16} ║\\n"', helper)
        self.assertIn('"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\\n"', helper)
        self.assertIn('+ str(body or "").strip()', helper)
        self.assertIn('+ "\\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━"', helper)

    def test_public_service_screens_use_terminal_message_wrapper(self):
        for marker in (
            '"BANKING"', '"AMAZON"', '"APPLE"', '"VUELOS"',
            '"APP REMESAS"', '"DIGITAL"', '"PROFILE"',
        ):
            with self.subTest(module=marker):
                self.assertIn(f'public_terminal_message({marker}', SOURCE)


if __name__ == "__main__":
    unittest.main()
