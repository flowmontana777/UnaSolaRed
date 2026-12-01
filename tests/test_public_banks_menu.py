import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


def function_block(name, next_name):
    start = SOURCE.index(f"def {name}(")
    end = SOURCE.index(chr(10) + chr(10) + f"def {next_name}(", start)
    return SOURCE[start:end]


class PublicBanksMenuTests(unittest.TestCase):
    def test_banks_menu_keeps_all_public_bank_routes_and_navigation(self):
        menu = function_block("banks_menu", "bank_services_menu")
        expected_callbacks = (
            "bank_chase",
            "bank_boa",
            "bank_wells",
            "bank_citi",
            "bank_capital",
            "bank_navy",
            "bank_pnc",
            "bank_discover",
            "bank_truist",
            "bank_citizens",
            "bank_santander",
            "bank_regions",
            "bank_dcu",
        )
        for callback in expected_callbacks:
            with self.subTest(callback=callback):
                self.assertIn(f'callback_data="{callback}"', menu)
        self.assertIn('more_button("banks")', menu)
        self.assertIn('back_button()', menu)

    def test_bank_service_screen_keeps_contact_and_return_to_bank_list(self):
        menu = function_block("bank_services_menu", "bank_limit_keyboard")
        self.assertIn('url="https://t.me/flowmontana777"', menu)
        self.assertIn('back_button("menu_banks")', menu)

    def test_bank_selection_handler_validates_ids_and_keeps_service_screen(self):
        marker = 'if choice.startswith("bank_"):'
        start = SOURCE.index(marker)
        handler = SOURCE[start:start + 3200]
        self.assertIn('bank_name = BANKS.get(bank_id)', handler)
        self.assertIn('if not bank_name:', handler)
        self.assertIn('reply_markup=bank_services_menu(bank_id)', handler)
        self.assertIn('await query.answer()', handler)


if __name__ == "__main__":
    unittest.main()
