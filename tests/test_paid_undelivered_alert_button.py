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
        self.assertIn("notify_customer:", BOT_SOURCE)
        self.assertIn('pattern=r"^(admin_|av:|ap:|delivery_review:', BOT_SOURCE)


    def test_alert_callback_does_not_fallback_to_second_message_after_photo_error(self):
        start = BOT_SOURCE.index('if query.data.startswith("notify_customer:"):')
        end = BOT_SOURCE.index('if query.data.startswith("copy_id:")', start)
        handler = BOT_SOURCE[start:end]

        self.assertIn("await main_bot.send_photo(", handler)
        self.assertNotIn("await main_bot.send_message(", handler)

    def test_failed_alert_has_extended_retry_cooldown(self):
        self.assertIn("status IN ('SENDING', 'SENT', 'FAILED')", BOT_SOURCE)
        self.assertIn('cooldown = timedelta(seconds=300 if latest[0] in {"SENDING", "FAILED"} else 60)', BOT_SOURCE)

    def test_paid_undelivered_queue_groups_customer_actions_and_keeps_delivery_separate(self):
        start = BOT_SOURCE.index("async def admin_paid_undelivered(")
        end = BOT_SOURCE.index("\\n\\nasync def admin_delivery_reviews(", start)
        handler = BOT_SOURCE[start:end]

        self.assertIn('                "👤 FICHA",', handler)
        self.assertIn('                "🔔 ALERTA",', handler)
        self.assertIn('buttons.append([\\n                InlineKeyboardButton(', handler)
        self.assertIn('callback_data=f"view_customer:{telegram_id}"', handler)
        self.assertIn('callback_data=f"notify_customer:{telegram_id}"', handler)
        self.assertIn('callback_data=f"delivered:{invoice_id}"', handler)
        self.assertIn('style="success"', handler)



if __name__ == "__main__":
    unittest.main()
