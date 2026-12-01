import pathlib
import re
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "bot.py").read_text(encoding="utf-8")


class WolvPayInvoiceDescriptionTests(unittest.TestCase):
    def test_checkout_descriptions_are_customer_friendly(self):
        descriptions = re.findall(r'"description"\s*:\s*([^,\n]+)', SOURCE)
        self.assertGreaterEqual(len(descriptions), 10)
        combined = "\n".join(descriptions).upper()
        self.assertNotIn("SANDBOX", combined)
        self.assertNotIn("TELEGRAM_ID", combined)
        self.assertIn('F"UNARED | {LABELS[PRODUCT]}"', combined)
        for expected in (
            "PAGO DE SERVICIOS",
            "MÉTODO PYP",
            "LÍNEA SIP DAYLER",
            "PÁGINAS DE CC",
            "PRÉSTAMOS",
            "ICLOUD",
            "EDITAR Y SUBIR PAPEL",
            "RECARGA DE SALDO",
            "BOT EXTRATO BANCARIO",
        ):
            self.assertIn(expected, combined)

    def test_product_names_follow_the_selected_catalog_button(self):
        self.assertIn('"description": f"UnaRed | {labels[product]}"', SOURCE)
        for expected in (
            '"otp": "BOT OTP"',
            '"ssn": "BOT SSN"',
            '"check": "BOT BIN"',
            '"template": "LICENCIA"',
            '"coming1": "BOT CHECK"',
        ):
            self.assertIn(expected, SOURCE)


if __name__ == "__main__":
    unittest.main()
