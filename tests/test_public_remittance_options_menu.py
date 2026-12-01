import unittest
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


def function_block(name, next_name):
    start = SOURCE.index(f"def {name}(")
    end = SOURCE.index(chr(10) + chr(10) + f"def {next_name}(", start)
    return SOURCE[start:end]


class PublicRemittanceOptionsMenuTests(unittest.TestCase):
    def test_remittance_options_keep_both_actions_and_callback_contract(self):
        menu = function_block("remittance_options_menu", "dayler_payment_menu")
        self.assertIn('"Obtener"', menu)
        self.assertIn('"Historial"', menu)
        self.assertIn('f"remit_action_{app_id}_obtener"', menu)
        self.assertIn('f"remit_action_{app_id}_historial"', menu)

    def test_remittance_options_return_to_remittances_list(self):
        menu = function_block("remittance_options_menu", "dayler_payment_menu")
        self.assertIn('back_button("remesas")', menu)


if __name__ == "__main__":
    unittest.main()
