import unittest
from pathlib import Path

BOT_SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class AdminLongReportNavigationTests(unittest.TestCase):
    def test_long_photo_report_removes_old_cover_after_sending_full_report(self):
        start = BOT_SOURCE.index("async def present_admin_text_report(")
        end = BOT_SOURCE.index("\n\nasync def present_admin_billing_report(", start)
        helper = BOT_SOURCE[start:end]

        send_index = helper.index("await message.reply_text(")
        delete_index = helper.index("await message.delete()", send_index)
        self.assertLess(send_index, delete_index)
        self.assertIn("if len(report) <= 1024:", helper)


if __name__ == "__main__":
    unittest.main()
