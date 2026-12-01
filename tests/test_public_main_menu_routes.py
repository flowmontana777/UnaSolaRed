import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


def function_block(name, next_name):
    start = SOURCE.index(f"def {name}(")
    end = SOURCE.index(chr(10) + chr(10) + f"def {next_name}(", start)
    return SOURCE[start:end]


class PublicMainMenuTests(unittest.TestCase):
    def test_main_menu_keeps_core_public_destinations(self):
        menu = function_block("main_menu", "banks_menu")
        expected = {
            "menu_banks": "🏦 Bancos",
            "remesas": "💸 Remesas",
            "pagos": "💡 Pago de servicios",
            "amazon": "🛒 Amazon",
            "apple": "🍏 Apple",
            "vuelos": "✈️ Vuelos",
            "digital": "📟 Modo Digital",
            "menu_tools": "💻ＨＥＲＲＡＭＩＥＮＴＡＳ💸",
            "my_profile": "🥷🏻𝐌𝐈 𝐏𝐄𝐑𝐅𝐈𝐋",
        }
        for callback, label in expected.items():
            with self.subTest(callback=callback):
                self.assertIn(f'callback_data="{callback}"', menu)
                self.assertIn(label, menu)

    def test_main_menu_keeps_community_link_and_admin_gating(self):
        menu = function_block("main_menu", "banks_menu")
        self.assertIn("url=GROUP_LINK", menu)
        self.assertIn("if is_admin(user):", menu)
        self.assertIn('"⚙️ Panel de administración"', menu)


if __name__ == "__main__":
    unittest.main()
