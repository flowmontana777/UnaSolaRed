import ast
import sqlite3
import unittest
from pathlib import Path


BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
TREE = ast.parse(BOT_PATH.read_text(encoding="utf-8"))
NODE = next(
    node for node in TREE.body
    if isinstance(node, ast.FunctionDef)
    and node.name == "fetch_latest_customer_interaction_rows"
)
NAMESPACE = {}
exec(compile(ast.Module(body=[NODE], type_ignores=[]), str(BOT_PATH), "exec"), NAMESPACE)
fetch_latest = NAMESPACE["fetch_latest_customer_interaction_rows"]


class CustomerExportLatestIdentityTests(unittest.TestCase):
    def test_uses_name_username_and_timestamp_from_same_latest_interaction(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("""
                CREATE TABLE unared_interactions (
                    telegram_id INTEGER,
                    username TEXT,
                    full_name TEXT,
                    created_at TEXT
                )
            """)
            db.executemany(
                "INSERT INTO unared_interactions VALUES (?, ?, ?, ?)",
                [
                    (123, "old_user", "Nombre antiguo", "2026-11-28 10:00:00"),
                    (123, "new_user", "Nombre actual", "2026-11-30 12:00:00"),
                    (999, "owner", "Admin", "2026-11-30 13:00:00"),
                ],
            )
            rows = fetch_latest(db, 999)
        self.assertEqual(rows, [(123, "new_user", "Nombre actual", "2026-11-30 12:00:00")])

    def test_uses_rowid_for_legacy_interaction_table_without_timestamp(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("""
                CREATE TABLE unared_interactions (
                    telegram_id INTEGER,
                    username TEXT,
                    full_name TEXT
                )
            """)
            db.executemany(
                "INSERT INTO unared_interactions VALUES (?, ?, ?)",
                [
                    (123, "old_user", "Nombre antiguo"),
                    (123, "new_user", "Nombre actual"),
                ],
            )
            rows = fetch_latest(db, 999)
        self.assertEqual(rows, [(123, "new_user", "Nombre actual", "")])

    def test_customer_export_uses_the_shared_latest_identity_query(self):
        source = BOT_PATH.read_text(encoding="utf-8")
        start = source.index("async def export_admin_customers(")
        end = source.index("\\n\\nasync def admin_customers(", start)
        export_handler = source[start:end]
        self.assertIn("fetch_latest_customer_interaction_rows(", export_handler)
        self.assertNotIn("MAX(created_at)", export_handler)

    def test_missing_or_incompatible_interaction_table_returns_empty(self):
        with sqlite3.connect(":memory:") as db:
            self.assertEqual(fetch_latest(db, 999), [])
            db.execute("CREATE TABLE unared_interactions (id INTEGER PRIMARY KEY)")
            self.assertEqual(fetch_latest(db, 999), [])


if __name__ == "__main__":
    unittest.main()
