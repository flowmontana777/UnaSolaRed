import unittest
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class UsernameProfileBannerTests(unittest.TestCase):
    def test_profile_banner_is_generated_from_username_only(self):
        start = SOURCE.index("def build_username_profile_banner(")
        end = SOURCE.index("\n\nasync def select_option(", start)
        helper = SOURCE[start:end]
        self.assertIn('display_username = f"@{clean_username}"', helper)
        self.assertIn('"USUARIO NO CONFIGURADO"', helper)
        self.assertNotIn("full_name", helper)

    def test_my_profile_sends_the_generated_banner_and_keeps_username_identity(self):
        start = SOURCE.index('    if choice == "my_profile":')
        end = SOURCE.index('\n    if choice == "profile_orders":', start)
        profile = SOURCE[start:end]
        self.assertIn("reply_photo(", profile)
        self.assertIn("build_username_profile_banner(user.username)", profile)
        self.assertIn("Usuario: @", profile)
        self.assertNotIn("Nombre: {user.full_name", profile)
        self.assertIn("reply_markup=profile_keyboard", profile)
        self.assertIn("if not user.username:", profile)
        self.assertIn("USERNAME REQUIRED", profile)
        self.assertIn("callback_data=\"my_profile\"", profile)

    def test_profile_banner_has_scalable_pillow_font_fallback(self):
        start = SOURCE.index("def build_username_profile_banner(")
        end = SOURCE.index("\n\nasync def select_option(", start)
        helper = SOURCE[start:end]
        self.assertIn("Tipografía bitmap arcade", helper)
        self.assertIn("ImageFilter.GaussianBlur", helper)
        self.assertIn("glow_layer", helper)
        self.assertIn("top_color = (235, 255, 226)", helper)
        self.assertIn("bottom_color = (75, 255, 85)", helper)
        self.assertIn("No se pudo cargar la plantilla oficial de perfil", helper)
        self.assertNotIn("ImageFont.truetype", helper)
        self.assertNotIn("ImageFont.load_default", helper)


if __name__ == "__main__":
    unittest.main()
