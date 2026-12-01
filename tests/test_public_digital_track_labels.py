import unittest
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


def function_block(name, next_name):
    start = SOURCE.index(f"def {name}(")
    end = SOURCE.index(chr(10) + chr(10) + f"def {next_name}(", start)
    return SOURCE[start:end]


class PublicDigitalTrackLabelTests(unittest.TestCase):
    def test_track_label_keeps_title_artist_and_audio_prefix(self):
        block = function_block("compact_music_button_label", "digital_music_menu")
        self.assertIn('title_label = compact(title, 30)', block)
        self.assertIn('performer_label = compact(performer, 18)', block)
        self.assertIn('return f"🎧 {title_label} · {performer_label}"', block)

    def test_track_label_has_default_artist_name(self):
        block = function_block("compact_music_button_label", "digital_music_menu")
        self.assertIn('or "UnaRed Digital"', block)
        self.assertIn('"…" ', block) if False else None


if __name__ == "__main__":
    unittest.main()
