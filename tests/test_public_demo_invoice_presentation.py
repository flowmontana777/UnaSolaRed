import unittest
from pathlib import Path


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"


class PublicDemoInvoicePresentationTests(unittest.TestCase):
    def test_demo_invoice_uses_unared_invoice_layout(self):
        source = BOT_PATH.read_text(encoding="utf-8")
        self.assertIn("║ UNARED // INVOICE          ║", source)
        self.assertIn("💚 FACTURA CREADA\\n", source)
        self.assertIn("El servicio se procesa tras verificar el pago y revisar la autorización.", source)
        self.assertNotIn("Uso de demostración con datos ficticios únicamente.", source)
        self.assertNotIn("💚 UNARED | FACTURA", source)


if __name__ == "__main__":
    unittest.main()
