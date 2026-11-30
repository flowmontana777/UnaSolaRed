import unittest
from pathlib import Path


BOT_SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class PaidUndeliveredAlertButtonTests(unittest.TestCase):
    def test_paid_undelivered_queue_exposes_existing_customer_alert_action(self):
        start = BOT_SOURCE.index("async def admin_paid_undelivered(")
        end = BOT_SOURCE.index("\n\nasync def admin_delivery_reviews(", start)
        handler = BOT_SOURCE[start:end]

        self.assertIn('"🔔 MANDAR ALERTA AL CLIENTE"', handler)
        self.assertIn('callback_data=f"notify_customer:{telegram_id}"', handler)

    def test_alert_callback_is_registered_in_admin_bot(self):
        self.assertIn('notify_customer:', BOT_SOURCE)
        self.assertIn('pattern=r"^(admin_|av:|ap:|delivery_review:', BOT_SOURCE)


if __name__ == "__main__":
    unittest.main()
