import unittest
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


def playback_block():
    start = SOURCE.index('if choice.startswith("music_play_"):')
    end = SOURCE.index('if choice.startswith("music_approve_")', start)
    return SOURCE[start:end]


class PublicDigitalSinglePlayerTests(unittest.TestCase):
    def test_new_track_is_sent_before_previous_media_is_removed(self):
        block = playback_block()
        send_audio = block.index("media_message = await context.bot.send_audio(")
        remove_previous = block.index("await context.bot.delete_message(")
        self.assertLess(send_audio, remove_previous)
        self.assertIn('context.user_data["digital_last_media_message_id"] = media_message.message_id', block)

    def test_previous_player_is_tracked_per_chat_and_replaced(self):
        block = playback_block()
        self.assertIn('context.user_data.get("digital_last_media_message_id")', block)
        self.assertIn('context.user_data.get("digital_last_media_chat_id")', block)
        self.assertIn('context.user_data["digital_last_media_chat_id"] = current_chat_id', block)
        self.assertIn('playback_key = (update.effective_chat.id, "music_playback")', block)

    def test_catalog_message_and_song_list_are_not_deleted(self):
        block = playback_block()
        self.assertNotIn("remove_previous_digital_message", block)
        self.assertNotIn("query.message.delete(", block)
        self.assertIn("context.bot.send_audio(", block)

    def test_captions_use_real_line_breaks_not_literal_backslash_sequences(self):
        block = playback_block()
        self.assertNotIn("\\\\n", block)

    def test_document_upload_path_is_also_replaced_cleanly(self):
        block = playback_block()
        self.assertIn("media_message = await context.bot.send_document(", block)


if __name__ == "__main__":
    unittest.main()
