import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class PublicRemittanceCatalogRoutesTests(unittest.TestCase):
    def test_every_remittance_app_has_a_matching_catalog_callback(self):
        start = SOURCE.index("def remittances_menu():")
        end = SOURCE.index("\n\n\ndef remittance_options_menu", start)
        menu = SOURCE[start:end]
        for app_id, app_name in (
            ("remitly", "Remitly"),
            ("western", "Western Union"),
            ("taptap", "TapTap"),
            ("paypal", "PayPal"),
            ("moneygram", "MoneyGram"),
            ("boss", "Boss Money"),
            ("ria", "Ria"),
        ):
            with self.subTest(app=app_name):
                self.assertIn(f'public_menu_button("{app_name}", callback_data="remit_{app_id}")', menu)
                self.assertIn(f'"{app_id}": "{app_name}"', SOURCE)

    def test_catalog_keeps_more_information_and_main_menu_navigation(self):
        start = SOURCE.index("def remittances_menu():")
        end = SOURCE.index("\n\n\ndef remittance_options_menu", start)
        menu = SOURCE[start:end]
        self.assertIn('more_button("remesas")', menu)
        self.assertIn("back_button()", menu)

    def test_each_app_offers_both_request_paths(self):
        start = SOURCE.index("def remittance_options_menu(app_id):")
        end = SOURCE.index("\n\n# =====================================", start)
        menu = SOURCE[start:end]
        self.assertIn('callback_data=f"remit_action_{app_id}_obtener"', menu)
        self.assertIn('callback_data=f"remit_action_{app_id}_historial"', menu)
        self.assertIn('"Ya tengo historial"', menu)


if __name__ == "__main__":
    unittest.main()
