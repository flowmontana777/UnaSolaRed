import unittest
from pathlib import Path


class AdminModuleButtonHierarchyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = Path("bot.py").read_text(encoding="utf-8")

    def section(self, start_marker, end_marker):
        start = self.source.index(start_marker)
        end = self.source.index(end_marker, start)
        return self.source[start:end]

    def test_billing_activity_and_stats_use_neutral_navigation(self):
        for start, end in (
            ("async def admin_billing(", "\n\nasync def admin_activity("),
            ("async def admin_activity(", "\n\nasync def admin_bot_callbacks("),
            ("async def admin_stats(", "\n\nasync def admin_stats_more("),
            ("async def admin_stats_more(", "\n\nasync def find_customer("),
        ):
            with self.subTest(section=start):
                section = self.section(start, end)
                self.assertNotIn('style="primary"', section)

    def test_alert_filters_keep_status_color_but_navigation_is_neutral(self):
        delivery = self.section(
            "async def admin_delivery_reviews(",
            "\n\nasync def admin_system_health_alerts("
        )
        notifications = self.section(
            "async def admin_notification_history(",
            "\n\nasync def admin_system_health_history("
        )
        self.assertIn('style=("success" if status_filter == key == "ALL" else "danger" if status_filter == key else None)', delivery)
        self.assertIn('style="danger" if notification_filter == "FAILED" else None', notifications)
        self.assertNotIn('style="primary"', delivery)
        self.assertNotIn('style="primary"', notifications)

    def test_customer_actions_keep_profile_and_details_neutral(self):
        actions = self.section(
            "def customer_action_rows(",
            "\n\ndef copy_id_keyboard("
        )
        self.assertNotIn('style="primary"', actions)
        self.assertNotIn('style="success"', actions)
        self.assertIn('callback_data=f"notify_customer:{customer_id}"', actions)


    def test_refresh_buttons_do_not_compete_with_primary_actions(self):
        for label in (
            "↻ REINTENTAR FACTURACIÓN",
            "↻ ACTUALIZAR FACTURACIÓN",
            "↻  ACTUALIZAR ACTIVIDAD",
            "↻  ACTUALIZAR ESTADÍSTICAS",
            "↻  ACTUALIZAR DETALLE",
            "↻ NUEVO DIAGNÓSTICO",
            "↻ EJECUTAR DIAGNÓSTICO",
        ):
            with self.subTest(label=label):
                index = self.source.index(label)
                snippet = self.source[index:index + 180]
                self.assertNotIn('style="success"', snippet)



if __name__ == "__main__":
    unittest.main()
