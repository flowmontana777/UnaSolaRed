import unittest
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


def function_block(name, next_name):
    start = SOURCE.index(f"def {name}(")
    end = SOURCE.index(chr(10) + chr(10) + f"def {next_name}(", start)
    return SOURCE[start:end]


class PublicRouteAccountMenuTests(unittest.TestCase):
    def test_route_account_menu_keeps_all_bank_callbacks(self):
        menu = function_block("route_account_menu", "route_account_bank_name")
        for bank in ("chase", "boa", "wells", "citi", "capital", "pnc",
                     "navy", "discover", "truist", "citizens", "regions", "dcu"):
            with self.subTest(bank=bank):
                self.assertIn(f'callback_data="route_bank_{bank}"', menu)

    def test_route_account_menu_keeps_routing_contact_and_back(self):
        menu = function_block("route_account_menu", "route_account_bank_name")
        self.assertIn('"🔎 ROUTING NUMBERS"', menu)
        self.assertIn('url="https://t.me/flowmontana777"', menu)
        self.assertIn('back_button("menu_tools")', menu)


if __name__ == "__main__":
    unittest.main()
