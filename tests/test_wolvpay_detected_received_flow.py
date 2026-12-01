import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BOT_SOURCE = (ROOT / "bot.py").read_text(encoding="utf-8")
REMINDER_SOURCE = (ROOT / "invoice_reminders.py").read_text(encoding="utf-8")
BOT_TREE = ast.parse(BOT_SOURCE)
REMINDER_TREE = ast.parse(REMINDER_SOURCE)


def function_source(tree, source, name):
    node = next(
        item for item in tree.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        and item.name == name
    )
    return ast.get_source_segment(source, node)


class WolvPayDetectedReceivedFlowTests(unittest.TestCase):
    def test_detected_and_received_labels_map_to_authoritative_provider_states(self):
        webhook = function_source(BOT_TREE, BOT_SOURCE, "wolvpay_webhook")
        worker = function_source(BOT_TREE, BOT_SOURCE, "invoice_reminder_worker")
        self.assertIn('normalize_wolvpay_provider_status(invoice.get("status"))', webhook)
        for expected in (
            'provider_status == "PAYMENT_DETECTED"',
            'provider_status = "CONFIRMING_PAYMENT"',
            'provider_status == "PAYMENT_RECEIVED"',
            'provider_status = "PAID"',
        ):
            self.assertIn(expected, worker)

    def test_detected_payment_stops_reminders_in_webhook_and_worker(self):
        webhook = function_source(BOT_TREE, BOT_SOURCE, "wolvpay_webhook")
        worker = function_source(BOT_TREE, BOT_SOURCE, "invoice_reminder_worker")
        self.assertIn('stop_invoice_reminders_for_provider_status(db, invoice_id, provider_status)', webhook)
        self.assertIn('if provider_status == "CONFIRMING_PAYMENT":', worker)
        self.assertIn('stop_invoice_reminders_for_provider_status(db, claim["invoice_id"], provider_status)', worker)
        helper = function_source(REMINDER_TREE, REMINDER_SOURCE, "stop_invoice_reminders_for_provider_status")
        self.assertNotIn('"CONFIRMING_PAYMENT"', helper.split("active_statuses = {", 1)[1].split("}", 1)[0])

    def test_detected_message_does_not_claim_payment_is_received(self):
        webhook = function_source(BOT_TREE, BOT_SOURCE, "wolvpay_webhook")
        self.assertIn('"💚 PAYMENT DETECTED | UNARED"', webhook)
        self.assertIn("No vuelvas a pagar ni generes otra factura.", webhook)
        self.assertIn("PAYMENT RECEIVED", webhook)
        self.assertIn("No entregar ni acreditar saldo", webhook)

    def test_final_paid_confirmation_sends_customer_payment_image(self):
        webhook = function_source(BOT_TREE, BOT_SOURCE, "wolvpay_webhook")
        self.assertIn('payment_image_url = "https://i.ibb.co/ccmC4XsG/86-DE6634-72-C2-4544-9-DB5-351541-A91286.png"', webhook)
        self.assertIn("await application.bot.send_photo(", webhook)
        self.assertIn("photo=payment_image_url", webhook)
        self.assertIn("caption=customer_text", webhook)
        self.assertIn('"✅ PAGO REALIZADO | UNARED\\n\\n"', webhook)


if __name__ == "__main__":
    unittest.main()
