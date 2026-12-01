import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


def function_block(name, next_name):
    start = SOURCE.index(f"def {name}(")
    end = SOURCE.index(chr(10) + chr(10) + f"def {next_name}(", start)
    return SOURCE[start:end]


class PublicServicePaymentsMenuTests(unittest.TestCase):
    def test_payment_types_menu_keeps_all_public_categories(self):
        menu = function_block("payment_types_menu", "tools_menu")
        for callback in (
            "pay_house", "pay_car", "pay_phone", "pay_card",
            "pay_loan", "pay_light",
        ):
            with self.subTest(callback=callback):
                self.assertIn(f'callback_data="{callback}"', menu)

    def test_payment_types_menu_keeps_information_and_back_navigation(self):
        menu = function_block("payment_types_menu", "tools_menu")
        self.assertIn('more_button("pagos")', menu)
        self.assertIn('back_button("pagos")', menu)


if __name__ == "__main__":
    unittest.main()
