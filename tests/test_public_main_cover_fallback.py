import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")
START = SOURCE.index("async def send_public_main_menu(")
END = SOURCE.index("\n\nasync def start(", START)
HANDLER = SOURCE[START:END]


class PublicMainCoverFallbackTests(unittest.TestCase):
    def test_menu_remains_available_when_cover_cannot_be_loaded(self):
        self.assertIn("await message.reply_text(", HANDLER)
        self.assertIn("welcome.rstrip(),", HANDLER)
        self.assertIn("reply_markup=keyboard,", HANDLER)
        self.assertIn("disable_web_page_preview=True,", HANDLER)

    def test_cover_failure_does_not_show_technical_recovery_message(self):
        self.assertNotIn("LA PORTADA SE ESTÁ RECUPERANDO", HANDLER)
        self.assertNotIn("LA PORTADA SE ESTA RECUPERANDO", HANDLER)
        self.assertIn("Nunca mostrar mensajes técnicos", HANDLER)

    def test_only_invalid_telegram_file_id_clears_cover_cache(self):
        cached_start = HANDLER.index("if cached_file_id:")
        download_start = HANDLER.index("# Primera carga o renovación", cached_start)
        cached_block = HANDLER[cached_start:download_start]
        bad_request_start = cached_block.index("except BadRequest:")
        generic_start = cached_block.index("except Exception:", bad_request_start)
        bad_request_block = cached_block[bad_request_start:generic_start]
        generic_block = cached_block[generic_start:]
        self.assertIn("clear_public_main_cover_file_id()", bad_request_block)
        self.assertNotIn("clear_public_main_cover_file_id()", generic_block)
        self.assertIn("sin invalidar la caché", generic_block)

    def test_successful_upload_caches_telegram_file_id(self):
        self.assertIn("sent_message = await message.reply_photo(", HANDLER)
        self.assertIn("save_public_main_cover_file_id(sent_message.photo[-1].file_id)", HANDLER)

    def test_cached_cover_is_reused_before_external_download(self):
        cached = HANDLER.index("cached_file_id = get_public_main_cover_file_id()")
        reuse = HANDLER.index("photo=cached_file_id", cached)
        download = HANDLER.index("session.get(PUBLIC_MAIN_IMAGE_URL", cached)
        self.assertLess(cached, reuse)
        self.assertLess(reuse, download)


if __name__ == "__main__":
    unittest.main()
