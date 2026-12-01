import ast
import unittest
from pathlib import Path


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
SOURCE = BOT_PATH.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def load_status_normalizer():
    node = next(
        item for item in TREE.body
        if isinstance(item, ast.FunctionDef)
        and item.name == "normalize_wolvpay_provider_status"
    )
    module = ast.Module(body=[node], type_ignores=[])
    namespace = {}
    exec(compile(module, str(BOT_PATH), "exec"), namespace)
    return namespace["normalize_wolvpay_provider_status"]


class WolvPayAdminManualVerificationStatusTests(unittest.TestCase):
    def test_provider_payment_received_is_canonical_paid(self):
        normalize = load_status_normalizer()
        self.assertEqual(normalize("PAYMENT_RECEIVED"), "PAID")
        self.assertEqual(normalize("payment received"), "PAID")

    def test_payment_detected_remains_intermediate(self):
        normalize = load_status_normalizer()
        self.assertEqual(normalize("PAYMENT_DETECTED"), "CONFIRMING_PAYMENT")
        self.assertNotEqual(normalize("PAYMENT_DETECTED"), "PAID")

    def test_unknown_and_paid_statuses_are_not_promoted(self):
        normalize = load_status_normalizer()
        self.assertEqual(normalize("PAID"), "PAID")
        self.assertEqual(normalize("UNDERPAID"), "UNDERPAID")
        self.assertEqual(normalize(None), "")

    def test_webhook_and_admin_verification_share_the_same_normalizer(self):
        webhook = next(
            item for item in TREE.body
            if isinstance(item, ast.AsyncFunctionDef)
            and item.name == "wolvpay_webhook"
        )
        admin_callbacks = next(
            item for item in TREE.body
            if isinstance(item, ast.AsyncFunctionDef)
            and item.name == "admin_bot_callbacks"
        )
        webhook_source = ast.get_source_segment(SOURCE, webhook)
        admin_source = ast.get_source_segment(SOURCE, admin_callbacks)
        self.assertIn('normalize_wolvpay_provider_status(invoice.get("status"))', webhook_source)
        self.assertIn('normalize_wolvpay_provider_status(invoice.get("status"))', admin_source)


if __name__ == "__main__":
    unittest.main()
