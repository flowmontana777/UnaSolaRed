import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class CompactPublicMenuLabelsTests(unittest.TestCase):
    def test_main_menu_keeps_remesas_label_and_callback(self):
        start = SOURCE.index("def main_menu(user=None):")
        end = SOURCE.index("\n\n# =====================================", start)
        menu = SOURCE[start:end]
        self.assertIn('"💸 Remesas"', menu)
        self.assertIn('callback_data="remesas"', menu)

    def test_all_main_menu_entries_keep_their_public_routes(self):
        start = SOURCE.index("def main_menu(user=None):")
        end = SOURCE.index("\n\n# =====================================", start)
        menu = SOURCE[start:end]
        expected = (
            ('"🏦 Bancos"', 'callback_data="menu_banks"'),
            ('"💸 Remesas"', 'callback_data="remesas"'),
            ('"💡 Pago de servicios"', 'callback_data="pagos"'),
            ('"🛒 Amazon"', 'callback_data="amazon"'),
            ('"🍏 Apple"', 'callback_data="apple"'),
            ('"✈️ Vuelos"', 'callback_data="vuelos"'),
            ('"📟 Modo Digital"', 'callback_data="digital"'),
            ('"💻ＨＥＲＲＡＭＩＥＮＴＡＳ💸"', 'callback_data="menu_tools"'),
            ('"🥷🏻𝐌𝐈 𝐏𝐄𝐑𝐅𝐈𝐋"', 'callback_data="my_profile"'),
        )
        for label, route in expected:
            with self.subTest(label=label):
                self.assertIn(label, menu)
                self.assertIn(route, menu)
        self.assertIn('url=GROUP_LINK', menu)

    def test_services_menu_label_is_clear_and_preserves_callback(self):
        start = SOURCE.index("def main_menu(user=None):")
        end = SOURCE.index("\n\n# =====================================", start)
        menu = SOURCE[start:end]
        self.assertIn('"💡 Pago de servicios"', menu)
        self.assertIn('callback_data="pagos"', menu)
        self.assertNotIn('"💡 Pago Bill"', menu)

    def test_tools_menu_uses_short_labels_and_preserves_callbacks(self):
        start = SOURCE.index("def tools_menu():")
        end = SOURCE.index("\n\n# =====================================", start)
        menu = SOURCE[start:end]
        for label in (
            '"📞 LÍNEA DAYLER"',
            '"🗂️ PÁGINAS WEB CC"',
            '"🤖 COMPRAR BOT"',
            '"⏳ PRÓXIMAMENTE"',
            '"📝 EDITAR / SUBIR"',
        ):
            with self.subTest(label=label):
                self.assertIn(label, menu)
        for callback in (
            'callback_data="tool_dayler"',
            'callback_data="tool_pages"',
            'callback_data="tool_bots"',
            'callback_data="bot_coming_soon_1"',
            'callback_data="tool_edit_upload"',
        ):
            self.assertIn(callback, menu)

    def test_payment_and_routing_menu_labels_are_compact(self):
        self.assertIn('"ℹ️ MÁS INFORMACIÓN"', SOURCE)
        self.assertIn('"🔎 ROUTING NUMBERS"', SOURCE)
        self.assertIn('url="https://t.me/flowmontana777"', SOURCE)
        self.assertNotIn('"ℹ️ Necesito saber más de la vuelta"', SOURCE)
        self.assertNotIn('"🔎 Directorio de routing numbers"', SOURCE)

    def test_bank_catalog_label_is_shortened_without_changing_route(self):
        self.assertIn('"🤖 BOT EXTRATO"', SOURCE)
        self.assertIn('callback_data="botproduct_statement"', SOURCE)
        self.assertNotIn('"🤖 BOT EXTRATO BANCARIO"', SOURCE)


if __name__ == "__main__":
    unittest.main()
