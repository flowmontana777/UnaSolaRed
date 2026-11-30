import unittest
from pathlib import Path

BOT_SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class AdminBillingNavigationTests(unittest.TestCase):
    def test_billing_uses_shared_safe_terminal_report_presenter(self):
        start = BOT_SOURCE.index("async def present_admin_billing_report(")
        end = BOT_SOURCE.index("\n\nasync def ", start + 10)
        helper = BOT_SOURCE[start:end]

        self.assertIn("await present_admin_text_report(update, report, keyboard)", helper)
        self.assertNotIn("edit_caption(", helper)


if __name__ == "__main__":
    unittest.main()
