import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")
START = SOURCE.index("async def admin_customers(")
END = SOURCE.index("\n\nasync def fetch_wolvpay_invoice_statistics(", START)
HANDLER = SOURCE[START:END]


class CustomerDirectoryCompactFiltersTests(unittest.TestCase):
    def test_six_filters_are_rendered_in_three_two_button_rows(self):
        self.assertIn("buttons.extend([", HANDLER)
        self.assertIn('"TODOS ({all_total})"', HANDLER)
        self.assertIn('"USERNAME ({username_total})"', HANDLER)
        self.assertIn('"SIN USERNAME ({no_username_total})"', HANDLER)
        self.assertIn('"COMPRAS ({purchased_total})"', HANDLER)
        self.assertIn('"SIN COMPRAS ({registered_total})"', HANDLER)
        self.assertIn('"⚠ ATENCIÓN ({attention_total})"', HANDLER)
        self.assertEqual(HANDLER.count('callback_data="admin_customers_filter:'), 6)

    def test_filter_callbacks_and_priority_styles_are_preserved(self):
        for key in ("all", "username", "no_username", "purchased", "registered", "attention"):
            with self.subTest(filter=key):
                self.assertIn(f'callback_data="admin_customers_filter:{key}:1"', HANDLER)
        self.assertIn('style="success" if customer_filter == "all" else None', HANDLER)
        self.assertIn('style="danger" if customer_filter == "attention" else None', HANDLER)

    def test_customer_actions_and_navigation_remain_available(self):
        for callback in (
            'callback_data=f"notify_customer:{int(tid)}"',
            'callback_data=f"customer_details:{int(tid)}"',
            'callback_data=f"copy_id:{int(tid)}"',
            'callback_data="admin_search_prompt"',
            'callback_data=f"admin_customers_filter:{customer_filter}:{page - 1}"',
            'callback_data=f"admin_customers_filter:{customer_filter}:{page + 1}"',
            'callback_data="admin_home"',
        ):
            self.assertIn(callback, HANDLER)
        self.assertIn('"⇩ EXPORTAR CSV"', HANDLER)


if __name__ == "__main__":
    unittest.main()
