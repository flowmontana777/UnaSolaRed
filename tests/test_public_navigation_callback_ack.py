import unittest
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")
START = SOURCE.index("async def select_option(")
END = SOURCE.index("\nasync def ", START + 20)
HANDLER = SOURCE[START:END]


class PublicNavigationCallbackAckTests(unittest.TestCase):
    def assert_callback_acknowledged(self, callback):
        marker = f'    if choice == "{callback}":'
        start = HANDLER.index(marker)
        next_branch = HANDLER.find("\n    if choice", start + len(marker))
        block = HANDLER[start:next_branch if next_branch >= 0 else len(HANDLER)]
        self.assertIn("await query.answer()", block, callback)

    def test_bank_navigation_acknowledges_callbacks(self):
        for prefix in ("bankinfo_", "bank_"):
            with self.subTest(prefix=prefix):
                marker = f'    if choice.startswith("{prefix}"):'
                start = HANDLER.index(marker)
                next_branch = HANDLER.find("\\n    if choice", start + len(marker))
                block = HANDLER[start:next_branch if next_branch >= 0 else len(HANDLER)]
                self.assertIn("await query.answer()", block)

    def test_remittance_navigation_acknowledges_callbacks(self):
        for prefix in ("remit_action_", "remit_"):
            with self.subTest(prefix=prefix):
                marker = f'    if choice.startswith("{prefix}"):'
                start = HANDLER.index(marker)
                next_branch = HANDLER.find("\\n    if choice", start + len(marker))
                block = HANDLER[start:next_branch if next_branch >= 0 else len(HANDLER)]
                self.assertIn("await query.answer()", block)
        self.assert_callback_acknowledged("remit_schedule_call")

    def test_profile_navigation_acknowledges_callbacks(self):
        for callback in ("my_profile", "profile_orders", "profile_invoices", "profile_movements", "profile_pages_info"):
            with self.subTest(callback=callback):
                self.assert_callback_acknowledged(callback)


if __name__ == "__main__":
    unittest.main()
