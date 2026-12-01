import unittest
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


def function_block(name, next_name):
    start = SOURCE.index(f"def {name}(")
    end = SOURCE.index(chr(10) + chr(10) + f"async def {next_name}(", start)
    return SOURCE[start:end]


class PublicDigitalMusicEntryTests(unittest.TestCase):
    def test_digital_music_menu_keeps_catalog_and_upload_options(self):
        menu = function_block("digital_music_menu", "remove_previous_digital_message")
        self.assertIn('callback_data="music_catalog"', menu)
        self.assertIn('callback_data="music_submit"', menu)
        self.assertIn('"🎧 Escuchar música"', menu)
        self.assertIn('"📥 Enviar una canción"', menu)

    def test_digital_music_menu_keeps_main_menu_navigation(self):
        menu = function_block("digital_music_menu", "remove_previous_digital_message")
        self.assertIn("back_button()", menu)


if __name__ == "__main__":
    unittest.main()
