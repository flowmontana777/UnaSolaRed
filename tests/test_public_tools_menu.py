import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


def function_block(name, next_name):
    start = SOURCE.index(f"def {name}(")
    end = SOURCE.index(chr(10) + chr(10) + f"def {next_name}(", start)
    return SOURCE[start:end]


class PublicToolsMenuTests(unittest.TestCase):
    def test_tools_menu_keeps_public_service_callbacks(self):
        menu = function_block("tools_menu", "route_account_menu")
        for callback in (
            "tool_dayler", "tool_pages", "tool_bots", "tool_profiles",
            "edit_buy_paper", "tool_route_account", "bot_coming_soon_1",
            "tool_pyp", "tool_edit_upload",
        ):
            with self.subTest(callback=callback):
                self.assertIn(f'callback_data="{callback}"', menu)

    def test_tools_menu_keeps_information_and_main_menu_navigation(self):
        menu = function_block("tools_menu", "route_account_menu")
        self.assertIn('more_button("tools")', menu)
        self.assertIn("back_button()", menu)


if __name__ == "__main__":
    unittest.main()
