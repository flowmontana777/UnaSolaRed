import ast
import sqlite3
import unittest
from decimal import Decimal, InvalidOperation
from pathlib import Path


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
SOURCE = BOT_PATH.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def load_helpers():
    wanted = {"get_wallet_balance", "wallet_topup_admin_message"}
    nodes = [
        node for node in TREE.body
        if isinstance(node, ast.FunctionDef) and node.name in wanted
    ]
    namespace = {
        "Decimal": Decimal,
        "InvalidOperation": InvalidOperation,
        "sqlite3": sqlite3,
        "logger": type("Logger", (), {"exception": staticmethod(lambda *args, **kwargs: None)})(),
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(BOT_PATH), "exec"), namespace)
    return namespace


class WalletAdminBalanceTests(unittest.TestCase):
    def test_balance_lookup_reads_persisted_wallet_without_creating_tables(self):
        helpers = load_helpers()
        db = sqlite3.connect(":memory:")
        self.assertEqual(helpers["get_wallet_balance"](db, 123), "0.00")
        self.assertIsNone(
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_wallets'"
            ).fetchone()
        )
        db.execute(
            "CREATE TABLE unared_wallets (telegram_id INTEGER PRIMARY KEY, balance TEXT)"
        )
        db.execute("INSERT INTO unared_wallets VALUES (123, '42.5')")
        self.assertEqual(helpers["get_wallet_balance"](db, 123), "42.50")
        self.assertEqual(helpers["get_wallet_balance"](db, 999), "0.00")

    def test_admin_credit_notice_shows_customer_credit_and_current_balance(self):
        helpers = load_helpers()
        message = helpers["wallet_topup_admin_message"](
            "@cliente", 123, "25", "42.50", "invoice-123"
        )
        self.assertIn("💰 FONDO ACREDITADO", message)
        self.assertIn("Cliente: @cliente", message)
        self.assertIn("Saldo acreditado: US$25.00", message)
        self.assertIn("Saldo actual: US$42.50", message)
        self.assertIn("invoice-123", message)

    def test_customer_directory_displays_wallet_balance_for_each_customer(self):
        start = SOURCE.index("async def admin_customers(")
        end = SOURCE.index("\nasync def ", start + 10)
        customer_directory = SOURCE[start:end]
        self.assertIn("SELECT telegram_id, balance FROM unared_wallets", customer_directory)
        self.assertIn("💰 SALDO: US$", customer_directory)
        self.assertIn('data["balance"] = data.get("balance", "0.00")', customer_directory)

    def test_customer_detail_and_csv_export_include_wallet_balance(self):
        detail_start = SOURCE.index("async def admin_customer_details(")
        detail_end = SOURCE.index("\ndef fetch_latest_customer_interaction_rows", detail_start)
        detail = SOURCE[detail_start:detail_end]
        export_start = SOURCE.index("async def export_admin_customers(")
        export_end = SOURCE.index("\nasync def admin_customers(", export_start)
        export = SOURCE[export_start:export_end]

        self.assertIn("wallet_balance = get_wallet_balance(db, telegram_id)", detail)
        self.assertIn("Saldo disponible: US$", detail)
        self.assertIn('Decimal(str(wallet_balance)) == Decimal("0.00")', detail)
        self.assertIn('SELECT telegram_id, balance FROM unared_wallets', export)
        self.assertIn('"Saldo disponible (USD)"', export)
        self.assertIn("data.get('balance', '0.00')", export)

    def test_webhook_and_manual_verification_use_profile_actions_for_topups(self):
        self.assertIn('InlineKeyboardButton("👤 IR AL PERFIL", url=f"tg://user?id={int(telegram_id)}")', SOURCE)
        self.assertIn('InlineKeyboardButton("👥 VER CLIENTES", callback_data="admin_customers")', SOURCE)
        self.assertIn('wallet_topup_admin_message(\n            customer_username, telegram_id, expected_amount, wallet_balance, invoice_id', SOURCE)
        self.assertIn('wallet_topup_admin_message(\n                    username, telegram_id, expected_amount, wallet_balance, invoice_id', SOURCE)


if __name__ == "__main__":
    unittest.main()
