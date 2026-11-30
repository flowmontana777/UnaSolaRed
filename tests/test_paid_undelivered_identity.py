import unittest
from pathlib import Path
from types import SimpleNamespace


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
SOURCE = BOT_PATH.read_text(encoding="utf-8")
NAMESPACE = {"logger": SimpleNamespace(info=lambda *args, **kwargs: None)}
start = SOURCE.index("async def fetch_telegram_customer_identity(")
end = SOURCE.index("\n\nasync def admin_paid_undelivered(", start)
exec(compile(SOURCE[start:end], str(BOT_PATH), "exec"), NAMESPACE)
fetch_identity = NAMESPACE["fetch_telegram_customer_identity"]


class FakeBot:
    def __init__(self, chat=None, error=None):
        self.chat = chat
        self.error = error

    async def get_chat(self, chat_id):
        if self.error:
            raise self.error
        self.requested_id = chat_id
        return self.chat


class PaidUndeliveredIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetches_full_name_and_username_from_telegram(self):
        bot = FakeBot(SimpleNamespace(first_name="Ana", last_name="Pérez", username="ana_p"))
        result = await fetch_identity(bot, "12345")
        self.assertEqual(bot.requested_id, 12345)
        self.assertEqual(result, {"name": "Ana Pérez", "username": "ana_p"})

    async def test_handles_missing_username_and_last_name(self):
        bot = FakeBot(SimpleNamespace(first_name="Luis", last_name=None, username=None))
        result = await fetch_identity(bot, 456)
        self.assertEqual(result, {"name": "Luis", "username": ""})

    async def test_api_failure_returns_empty_identity_without_raising(self):
        bot = FakeBot(error=RuntimeError("Telegram unavailable"))
        result = await fetch_identity(bot, 789)
        self.assertEqual(result, {})


if __name__ == "__main__":
    unittest.main()


class CustomerLatestInteractionIdentityTests(unittest.TestCase):
    def test_customer_directory_selects_profile_from_latest_interaction_row(self):
        source = Path("bot.py").read_text(encoding="utf-8")
        start = source.index("async def admin_customers(")
        end = source.index("\n\nasync def ", start + 10)
        handler = source[start:end]
        self.assertIn("latest.rowid = (", handler)
        self.assertIn("ORDER BY COALESCE(candidate.created_at, '') DESC", handler)
        self.assertIn("candidate.rowid DESC", handler)
        self.assertNotIn("MAX(created_at)", handler)
