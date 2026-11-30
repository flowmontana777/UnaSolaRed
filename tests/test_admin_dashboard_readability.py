import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")
START = SOURCE.index("def admin_dashboard_keyboard(")
END = SOURCE.index("\n\nasync def _download_admin_panel_photo(", START)
DASHBOARD = SOURCE[START:END]


class AdminDashboardReadabilityTests(unittest.TestCase):
    def test_long_dashboard_labels_are_shortened(self):
        self.assertIn('"▧ CONCILIAR FACTURAS"', DASHBOARD)
        self.assertIn('"▤ HISTORIAL DE AVISOS"', DASHBOARD)
        self.assertIn('"⌁ CENTRO ALERTAS"', DASHBOARD)
        self.assertIn('"⌁ DIAGNÓSTICO"', DASHBOARD)
        self.assertNotIn('"▧ CONCILIACIÓN DE FACTURAS"', DASHBOARD)
        self.assertNotIn('"▤ HISTORIAL DE NOTIFICACIONES"', DASHBOARD)
        self.assertNotIn('"⌁ SYSTEM HEALTH / DIAGNÓSTICO"', DASHBOARD)

    def test_long_dashboard_actions_remain_on_individual_rows(self):
        for label in (
            "REVISIÓN / REINTENTO",
            "PAGADAS SIN ENTREGA",
            "DIAGNÓSTICO",
            "COLA PRIORITARIA",
            "CONCILIAR FACTURAS",
            "HISTORIAL DE AVISOS",
        ):
            with self.subTest(label=label):
                self.assertIn(label, DASHBOARD)
        self.assertIn('[InlineKeyboardButton(review_label,', DASHBOARD)
        self.assertIn('[InlineKeyboardButton(paid_label,', DASHBOARD)
        self.assertIn('[InlineKeyboardButton(health_label,', DASHBOARD)


if __name__ == "__main__":
    unittest.main()
