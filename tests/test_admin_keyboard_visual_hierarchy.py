import unittest
from pathlib import Path


class AdminKeyboardVisualHierarchyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = Path("bot.py").read_text(encoding="utf-8")

    def test_dashboard_uses_green_only_for_primary_entry_and_red_for_alerts(self):
        start = self.source.index("def admin_dashboard_keyboard(")
        end = self.source.index("\n\nasync def _download_admin_panel_photo", start)
        keyboard = self.source[start:end]

        self.assertIn('callback_data="admin_stats", style="success"', keyboard)
        self.assertIn('callback_data="admin_alert_priority", style="danger"', keyboard)
        self.assertNotIn('style="success"', keyboard.replace(
            'callback_data="admin_stats", style="success"', ""
        ))
        self.assertNotIn('style="primary"', keyboard)

    def test_customer_directory_keeps_inactive_filters_neutral(self):
        start = self.source.index("async def admin_customers(")
        end = self.source.index("\n\nasync def fetch_wolvpay_invoice_statistics", start)
        screen = self.source[start:end]

        self.assertIn('style="success" if customer_filter == "all" else None', screen)
        self.assertIn('style="danger" if customer_filter == "attention" else None', screen)
        self.assertNotIn('style="primary"', screen)
        self.assertNotIn('style="success",', screen)

    def test_customer_actions_and_navigation_keep_their_callbacks(self):
        for callback in (
            'callback_data=f"notify_customer:{int(tid)}"',
            'callback_data=f"customer_details:{int(tid)}"',
            'callback_data=f"copy_id:{int(tid)}"',
            'callback_data="admin_search_prompt"',
            'callback_data=f"admin_export_customers:{customer_filter}"',
            'callback_data="admin_home"',
        ):
            with self.subTest(callback=callback):
                self.assertIn(callback, self.source)


if __name__ == "__main__":
    unittest.main()
