import unittest
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class PublicPagesCatalogPresentationTests(unittest.TestCase):
    def test_pages_catalog_and_quantity_refresh_show_computed_total(self):
        start = SOURCE.index('if choice == "tool_pages":')
        end = SOURCE.index('if choice == "pages_qty_display":', start)
        pages = SOURCE[start:end]
        self.assertEqual(pages.count('public_terminal_message('), 2)
        self.assertEqual(pages.count('f"🧾 Total a pagar: US${total}'), 2)
        self.assertEqual(pages.count('f"📦 Cantidad: {quantity}'), 2)
        self.assertEqual(pages.count('photo="https://i.ibb.co/XZDT5Ncg/BUY-CC.jpg"'), 1)
        self.assertIn('callback_data="pages_qty_minus"', pages)
        self.assertIn('callback_data="pages_qty_plus"', pages)
        self.assertIn('callback_data="pages_pay"', pages)

    def test_pages_price_and_invoice_checkout_logic_remain_unchanged(self):
        start = SOURCE.index('if choice == "tool_pages":')
        end = SOURCE.index('if choice.startswith("pages_coin_"):', start)
        pages = SOURCE[start:end]
        self.assertIn("total = quantity * 17", pages)
        self.assertIn("Precio especial por unidad: US$17", pages)
        self.assertIn("<del>US$20</del>", pages)
        self.assertIn("reuse_pending_invoice_if_available(", SOURCE)
        self.assertIn('"pages_invoices", "Páginas Web"', SOURCE)


if __name__ == "__main__":
    unittest.main()
