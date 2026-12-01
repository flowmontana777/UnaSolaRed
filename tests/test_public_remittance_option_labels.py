import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class PublicRemittanceOptionLabelsTests(unittest.TestCase):
    def test_remittance_history_option_uses_customer_voice(self):
        start = SOURCE.index("def remittance_options_menu(app_id):")
        end = SOURCE.index("\n\n# =====================================", start)
        menu = SOURCE[start:end]
        self.assertIn('"Ya tengo historial"', menu)
        self.assertIn('callback_data=f"remit_action_{app_id}_historial"', menu)
        self.assertNotIn("Tiene Historial", menu)

    def test_history_choice_is_reflected_in_the_customer_request(self):
        marker = 'if choice.startswith("remit_action_"):'
        start = SOURCE.index(marker)
        end = SOURCE.index('\n    if choice == "remit_schedule_call":', start)
        handler = SOURCE[start:end]
        self.assertIn('"Ya tengo historial"', handler)
        self.assertIn('action in ("obtener", "historial")', handler)


if __name__ == "__main__":
    unittest.main()
