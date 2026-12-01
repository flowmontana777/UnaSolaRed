import unittest
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class PublicDigitalMessageTransitionTests(unittest.TestCase):
    def test_previous_message_removal_is_best_effort(self):
        start = SOURCE.index("async def remove_previous_digital_message(")
        end = SOURCE.index("# =====================================\n# MENU PRINCIPAL", start)
        block = SOURCE[start:end]
        self.assertIn("await message.delete()", block)
        self.assertIn("except Exception:", block)
        self.assertIn("logger.debug(", block)

    def test_previous_message_removal_does_not_send_fake_player_state(self):
        start = SOURCE.index("async def remove_previous_digital_message(")
        end = SOURCE.index("# =====================================\n# MENU PRINCIPAL", start)
        block = SOURCE[start:end]
        self.assertNotIn("play", block.lower())
        self.assertNotIn("pause", block.lower())


if __name__ == "__main__":
    unittest.main()
