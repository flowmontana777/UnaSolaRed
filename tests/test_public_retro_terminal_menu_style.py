import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class PublicRetroTerminalMenuStyleTests(unittest.TestCase):
    def test_public_buttons_keep_original_balanced_color_rules(self):
        start = SOURCE.index("def public_menu_button(")
        end = SOURCE.index("\n\ndef public_terminal_message", start)
        helper = SOURCE[start:end]
        self.assertNotIn("primary_sections", helper)
        self.assertNotIn("if style is None and callback_data and not action.startswith(", helper)
        self.assertIn('style = "danger"', helper)
        self.assertIn('style = "success"', helper)
        self.assertIn('("cancel", "delete", "reject"', helper)
        self.assertIn('("_pay", "buy", "purchase", "confirm"', helper)

    def test_main_menu_keeps_original_callbacks_and_labels(self):
        start = SOURCE.index("def main_menu(user=None):")
        end = SOURCE.index("\n\n# =====================================", start)
        menu = SOURCE[start:end]
        for callback in (
            "menu_banks", "remesas", "pagos", "amazon", "apple",
            "vuelos", "digital", "menu_tools", "my_profile",
        ):
            with self.subTest(callback=callback):
                self.assertIn(f'callback_data="{callback}"', menu)
        self.assertIn('"💸 Remesas"', menu)
        self.assertIn('"💡 Pago de servicios"', menu)

    def test_public_messages_keep_consistent_terminal_frame(self):
        start = SOURCE.index("def public_terminal_message(")
        end = SOURCE.index("\n\n\ndef more_button", start)
        helper = SOURCE[start:end]
        self.assertIn('"╔════════════════════════════╗\\n"', helper)
        self.assertIn('f"║ UNARED // {module_label:<16} ║\\n"', helper)
        self.assertIn('"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\\n"', helper)
        self.assertIn('+ str(body or "").strip()', helper)
        self.assertIn('+ "\\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━"', helper)

    def test_public_service_screens_use_terminal_message_wrapper(self):
        for marker in (
            '"BANKING"', '"AMAZON"', '"APPLE"', '"VUELOS"',
            '"APP REMESAS"', '"PROFILE"',
        ):
            with self.subTest(module=marker):
                self.assertIn(f'public_terminal_message({marker}', SOURCE)
        self.assertIn('digital_caption = public_terminal_message(', SOURCE)
        self.assertIn('"DIGITAL",', SOURCE)

    def test_banking_and_bill_payment_status_screens_use_terminal_frame(self):
        banking_start = SOURCE.index('if choice.startswith("banklimit_"):')
        banking_end = SOURCE.index("# AMAZON", banking_start)
        banking = SOURCE[banking_start:banking_end]
        self.assertIn('public_terminal_message("BANKING // LIMIT"', banking)
        self.assertIn('public_terminal_message("BANKING // RECEIVED"', banking)
        self.assertIn('public_terminal_message("BANKING // ERROR"', banking)

        payments_start = SOURCE.index("# PAGOS DE SERVICIOS")
        payments_end = SOURCE.index("# MODO DIGITAL - MUSICA", payments_start)
        payments = SOURCE[payments_start:payments_end]
        for module in (
            '"BILL PAYMENTS"', '"BILL AMOUNT"',
            '"BILL PAYMENT METHOD"', '"BILL PAYMENT ERROR"',
            '"BILL INVOICE ERROR"',
        ):
            with self.subTest(module=module):
                self.assertIn(f"public_terminal_message({module}", payments)

    def test_bill_invoice_and_reuse_flow_remains_present(self):
        payments_start = SOURCE.index("# PAGOS DE SERVICIOS")
        payments_end = SOURCE.index("# MODO DIGITAL - MUSICA", payments_start)
        payments = SOURCE[payments_start:payments_end]
        self.assertIn("reuse_pending_invoice_if_available(", payments)
        self.assertIn("notify_invoice_pending(", payments)
        self.assertIn('callback_data=f"iv:{invoice_id}"', payments)
        self.assertIn('callback_data=f"ip:{invoice_id}"', payments)
        self.assertIn('INSERT INTO bill_invoices', payments)

    def test_tools_center_uses_replacement_banner_image(self):
        tools_start = SOURCE.index('if choice == "menu_tools":')
        tools_end = SOURCE.index('if choice == "pyp_pay":', tools_start)
        tools_menu = SOURCE[tools_start:tools_end]
        self.assertIn('photo="https://i.ibb.co/tTbSCsvN/Herramientas.jpg"', tools_menu)
        self.assertNotIn("Digital-banner-design-for-Una-Red", tools_menu)
        self.assertIn("reply_markup=tools_menu()", tools_menu)

    def test_public_tools_catalog_cards_use_terminal_frames(self):
        tools_start = SOURCE.index('if choice == "tool_bots":')
        tools_end = SOURCE.index("# DEMOS AISLADAS", tools_start)
        tools = SOURCE[tools_start:tools_end]
        for module in (
            '"TOOLS // BOT CATALOG"', '"TOOLS // LICENCIA"',
            '"TOOLS // BOT OTP FAQ"', 'f"TOOLS // {label} FAQ"',
            '"TOOLS // OTP"', '"TOOLS // BOT SSN"',
            '"TOOLS // BOT CHECK"', '"TOOLS // BOT BIN"',
        ):
            with self.subTest(module=module):
                self.assertIn(module, tools)
                self.assertIn("public_terminal_message(", tools)
        for callback in (
            "botdemo_buy_template", "botdemo_buy_otp", "botdemo_buy_ssn",
            "botdemo_buy_coming1", "botdemo_buy_check",
            "bothelp_template", "bothelp_otp", "bothelp_ssn",
            "bothelp_coming1", "bothelp_check", "tool_bots",
        ):
            with self.subTest(callback=callback):
                self.assertIn(f'callback_data="{callback}"', tools)

    def test_public_profile_history_and_request_status_use_terminal_frame(self):
        profile_start = SOURCE.index('if choice == "my_profile":')
        profile_end = SOURCE.index('if choice == "profile_orders":', profile_start)
        profile = SOURCE[profile_start:profile_end]
        self.assertIn('public_terminal_message("PROFILE"', profile)
        self.assertIn('callback_data="profile_invoices"', profile)
        self.assertIn('callback_data="profile_orders"', profile)
        self.assertIn('callback_data="profile_movements"', profile)

        history_start = SOURCE.index('if choice == "profile_orders":')
        history_end = SOURCE.index("# BANCOS", history_start)
        history = SOURCE[history_start:history_end]
        for module in ('"ORDERS"', '"INVOICES"', '"WALLET"'):
            with self.subTest(module=module):
                self.assertIn(f"public_terminal_message({module}", history)
        self.assertIn('public_terminal_message("PROFILE // REQUESTS"', SOURCE)
        self.assertIn("unared_wallet_ledger", history)
        self.assertIn("INVOICE_TABLES", history)

        self.assertIn('"REQUEST // LICENSE"', SOURCE)
        self.assertIn('"REQUEST // PROFILE"', SOURCE)
        self.assertIn('INSERT INTO license_requests', SOURCE)
        self.assertIn('INSERT INTO ssn_profile_requests', SOURCE)


if __name__ == "__main__":
    unittest.main()
