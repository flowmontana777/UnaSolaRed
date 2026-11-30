import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class CompactAdminActionLabelTests(unittest.TestCase):
    def test_delivery_choice_labels_are_short_and_keep_distinct_callbacks(self):
        for label in (
            '"1️⃣ GHOST OTP"',
            '"2️⃣ WORLD CALL"',
            '"1️⃣ Forest🌲"',
            '"2️⃣ Astra"',
            '"📦 ABRIR ENTREGA"',
            '"⌛️ EN PROCESO"',
            '"✅ COMPLETAR"',
        ):
            with self.subTest(label=label):
                self.assertIn(label, SOURCE)
        self.assertIn('callback_data=f"deliver_choice:otp:{invoice_id}:1"', SOURCE)
        self.assertIn('callback_data=f"deliver_choice:otp:{invoice_id}:2"', SOURCE)
        self.assertIn('callback_data=f"deliver_choice:ssn:{invoice_id}:1"', SOURCE)
        self.assertIn('callback_data=f"deliver_choice:ssn:{invoice_id}:2"', SOURCE)

    def test_admin_refresh_and_navigation_labels_are_compact(self):
        for label in (
            '"↻ ACTUALIZAR"',
            '"↻ REINTENTAR"',
            '"↻ EJECUTAR"',
            '"⇩ EXPORTAR CSV"',
            '"▥ ESTADÍSTICAS"',
            '"▤  MÁS ESTADÍSTICAS"',
        ):
            with self.subTest(label=label):
                self.assertIn(label, SOURCE)

    def test_old_oversized_labels_are_not_left_in_source(self):
        for label in (
            "ENTREGA 1 — GHOST OTP",
            "ENTREGA 2 — WORLD CALL",
            "EXPORTAR ACTIVIDAD (CSV)",
            "ACTUALIZAR ESTADÍSTICAS",
            "ACTUALIZAR ACTIVIDAD",
            "EJECUTAR DIAGNÓSTICO",
            "Abrir formulario de entrega",
        ):
            with self.subTest(label=label):
                self.assertNotIn(label, SOURCE)


if __name__ == "__main__":
    unittest.main()
