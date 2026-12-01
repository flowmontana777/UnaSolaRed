import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class PublicPagesCatalogPresentationTests(unittest.TestCase):
    def test_pages_catalog_and_quantity_refresh_show_computed_total(self):
        start = SOURCE.index('if choice == "tool_pages":')
        end = SOURCE.index('if choice == "pages_qty_display":', start)
        pages = SOURCE[start:end]
        self.assertEqual(pages.count('public_terminal_message(\n                "TOOLS // PÁGINAS WEB"'), 2)
        self.assertEqual(pages.count('f"🧾 Total a pagar: US$\u007btotal\u007d\\n\\n"'), 2)
        self.assertEqual(pages.count('f"📦 Cantidad: \u007bquantity\u007d'), 2)
        self.assertIn('callback_data="pages_qty_minus"', pages)
        self.assertIn('callback_data="pages_qty_plus"', pages)
        self.assertIn('callback_data="pages_pay"', pages)

    def test_pages_price_and_invoice_checkout_logic_remain_unchanged(self):
        start = SOURCE.index('if choice == "tool_pages":')
        end = SOURCE.index('if choice == "pages_coin_":', start)
        pages = SOURCE[start:end]
        self.assertIn("total = quantity * 17", pages)
        self.assertIn('"Precio especial por unidad: US$17"', pages)
        self.assertIn('<del>US$20</del>', pages)
        self.assertIn('reuse_pending_invoice_if_available(', SOURCE)


if __name__ == "__main__":
    unittest.main()
