import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class CompactInvoiceActionLabelTests(unittest.TestCase):
    def test_invoice_payment_buttons_use_compact_label_and_keep_urls(self):
        self.assertIn('"🔐 PAGAR FACTURA"', SOURCE)
        self.assertNotIn('"🔐 Abrir factura y pagar"', SOURCE)
        self.assertIn('url=invoice_url', SOURCE)
        self.assertIn('callback_data=f"iv:{invoice_id}"', SOURCE)
        self.assertIn('callback_data=f"ip:{invoice_id}"', SOURCE)

    def test_admin_invoice_actions_keep_the_original_callbacks(self):
        self.assertIn('"👤 FICHA"', SOURCE)
        self.assertIn('callback_data=f"view_customer:{int(telegram_id)}"', SOURCE)
        self.assertIn('"🔎 VERIFICAR PAGO"', SOURCE)
        self.assertIn('callback_data=f"av:{invoice_id}"', SOURCE)
        self.assertIn('callback_data=f"ap:{invoice_id}"', SOURCE)
        self.assertIn('callback_data=f"notify_customer:{int(telegram_id)}"', SOURCE)

    def test_pending_invoice_does_not_claim_local_cancellation_is_available(self):
        self.assertIn(
            "no completes el pago. La factura seguirá activa hasta que WolvPay confirme su vencimiento.",
            SOURCE,
        )
        self.assertNotIn("puedes cancelar la factura", SOURCE)

    def test_legacy_cancel_callback_never_marks_hosted_invoice_cancelled_locally(self):
        start = SOURCE.index('if choice.startswith("cancel_invoice:"):')
        end = SOURCE.index("if should_track_customer(", start)
        handler = SOURCE[start:end]
        self.assertIn("stop_invoice_reminders(", handler)
        self.assertIn("Esto no cancela la factura alojada en WolvPay", handler)
        self.assertNotIn("UPDATE ", handler)
        self.assertNotIn("status = 'CANCELLED'", handler)

    def test_completion_and_support_buttons_are_shortened(self):
        self.assertIn('"✅ COMPLETAR"', SOURCE)
        self.assertIn('callback_data=f"ssn_complete:{invoice_id}"', SOURCE)
        self.assertIn('"📩 CONTACTAR SOPORTE"', SOURCE)
        self.assertIn('url="https://t.me/flowmontana777"', SOURCE)


if __name__ == "__main__":
    unittest.main()
