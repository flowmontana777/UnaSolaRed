import sqlite3
import unittest

from customer_tracking import (
    backfill_customer_timestamps,
    backfill_interaction_timestamps,
    ensure_customer_schema,
    ensure_customer_indexes,
    ensure_interaction_indexes,
    ensure_interaction_schema,
    get_customer_registration_counts,
    should_track_customer,
)


class CustomerTrackingTests(unittest.TestCase):
    def test_private_non_admin_is_tracked(self):
        self.assertTrue(should_track_customer("private", 12345, "999"))

    def test_group_supergroup_and_channel_are_not_customers(self):
        for chat_type in ("group", "supergroup", "channel", None):
            with self.subTest(chat_type=chat_type):
                self.assertFalse(should_track_customer(chat_type, 12345, "999"))

    def test_admin_is_never_added_as_customer(self):
        self.assertFalse(should_track_customer("private", 999, "999"))
        self.assertFalse(should_track_customer("private", "999", 999))

    def test_missing_identity_is_not_tracked(self):
        self.assertFalse(should_track_customer("private", None, "999"))
        self.assertFalse(should_track_customer("private", 12345, None))

    def test_customer_index_creation_is_idempotent_and_preserves_rows(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE unared_customers (telegram_id INTEGER PRIMARY KEY, last_seen TEXT)")
            db.execute("INSERT INTO unared_customers VALUES (123, '2026-11-30 10:00:00')")
            ensure_customer_indexes(db)
            ensure_customer_indexes(db)
            indexes = {row[1] for row in db.execute("PRAGMA index_list(unared_customers)")}
            self.assertIn("idx_unared_customers_last_seen", indexes)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM unared_customers").fetchone()[0], 1)

    def test_interaction_index_creation_is_idempotent_and_preserves_rows(self):
        with sqlite3.connect(":memory:") as db:
            db.execute(
                "CREATE TABLE unared_interactions "
                "(id INTEGER PRIMARY KEY, telegram_id INTEGER, created_at TEXT)"
            )
            db.execute("INSERT INTO unared_interactions VALUES (1, 123, '2026-11-30 10:00:00')")
            ensure_interaction_indexes(db)
            ensure_interaction_indexes(db)
            indexes = {row[1] for row in db.execute("PRAGMA index_list(unared_interactions)")}
            self.assertIn("idx_unared_interactions_customer_created", indexes)
            self.assertIn("idx_unared_interactions_action", indexes)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM unared_interactions").fetchone()[0], 1)


    def test_customer_timestamp_backfill_updates_only_incomplete_legacy_rows(self):
        with sqlite3.connect(":memory:") as db:
            db.execute(
                "CREATE TABLE unared_customers "
                "(telegram_id INTEGER PRIMARY KEY, first_seen TEXT, last_seen TEXT)"
            )
            db.execute(
                "INSERT INTO unared_customers VALUES "
                "(1, '2026-11-29 10:00:00', '2026-11-30 10:00:00'), "
                "(2, NULL, '2026-11-30 10:00:00'), "
                "(3, '2026-11-28 10:00:00', '')"
            )
            updated = backfill_customer_timestamps(db)
            self.assertEqual(updated, 2)
            self.assertEqual(
                db.execute(
                    "SELECT first_seen, last_seen FROM unared_customers WHERE telegram_id=1"
                ).fetchone(),
                ("2026-11-29 10:00:00", "2026-11-30 10:00:00"),
            )
            legacy_rows = db.execute(
                "SELECT first_seen, last_seen FROM unared_customers WHERE telegram_id IN (2,3)"
            ).fetchall()
            self.assertEqual(len(legacy_rows), 2)
            self.assertTrue(all(first_seen and last_seen for first_seen, last_seen in legacy_rows))
            self.assertEqual(backfill_customer_timestamps(db), 0)


    def test_interaction_schema_is_created_and_migrated_idempotently(self):
        with sqlite3.connect(":memory:") as db:
            self.assertTrue(ensure_interaction_schema(db))
            self.assertTrue(ensure_interaction_schema(db))
            columns = {row[1] for row in db.execute("PRAGMA table_info(unared_interactions)")}
            self.assertTrue({
                "telegram_id", "username", "full_name", "button_key",
                "button_label", "created_at"
            }.issubset(columns))
            indexes = {row[1] for row in db.execute("PRAGMA index_list(unared_interactions)")}
            self.assertIn("idx_unared_interactions_customer_created", indexes)
            self.assertIn("idx_unared_interactions_action", indexes)

    def test_interaction_schema_preserves_legacy_table_and_rows(self):
        with sqlite3.connect(":memory:") as db:
            db.execute(
                "CREATE TABLE unared_interactions "
                "(id INTEGER PRIMARY KEY, telegram_id INTEGER NOT NULL)"
            )
            db.execute("INSERT INTO unared_interactions (id, telegram_id) VALUES (7, 123)")
            self.assertTrue(ensure_interaction_schema(db))
            row = db.execute(
                "SELECT telegram_id, button_key, button_label FROM unared_interactions WHERE id=7"
            ).fetchone()
            self.assertEqual(row, (123, "", ""))

    def test_interaction_schema_fails_closed_without_telegram_id(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE unared_interactions (id INTEGER PRIMARY KEY)")
            self.assertFalse(ensure_interaction_schema(db))

    def test_registration_counts_use_utc_and_exclude_owner(self):
        with sqlite3.connect(":memory:") as db:
            db.execute(
                "CREATE TABLE unared_customers "
                "(telegram_id INTEGER PRIMARY KEY, first_seen TEXT)"
            )
            db.execute("INSERT INTO unared_customers VALUES (1, CURRENT_TIMESTAMP)")
            db.execute("INSERT INTO unared_customers VALUES (2, datetime('now','-3 days'))")
            db.execute("INSERT INTO unared_customers VALUES (3, datetime('now','-8 days'))")
            db.execute("INSERT INTO unared_customers VALUES (999, CURRENT_TIMESTAMP)")
            self.assertEqual(get_customer_registration_counts(db, "999"), (3, 1, 2))

    def test_customer_schema_is_created_and_migrated_idempotently(self):
        with sqlite3.connect(":memory:") as db:
            self.assertTrue(ensure_customer_schema(db))
            self.assertTrue(ensure_customer_schema(db))
            columns = {row[1] for row in db.execute("PRAGMA table_info(unared_customers)")}
            self.assertTrue({
                "telegram_id", "username", "full_name", "first_seen", "last_seen"
            }.issubset(columns))
            indexes = {row[1] for row in db.execute("PRAGMA index_list(unared_customers)")}
            self.assertIn("idx_unared_customers_last_seen", indexes)

    def test_customer_schema_migrates_legacy_rows_without_losing_data(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE unared_customers (telegram_id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO unared_customers (telegram_id) VALUES (321)")
            self.assertTrue(ensure_customer_schema(db))
            row = db.execute(
                "SELECT telegram_id, username, full_name, first_seen, last_seen "
                "FROM unared_customers WHERE telegram_id=321"
            ).fetchone()
            self.assertEqual(row[:3], (321, "", ""))
            self.assertTrue(row[3] and row[4])

    def test_customer_schema_fails_closed_without_telegram_id(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE unared_customers (id INTEGER PRIMARY KEY)")
            self.assertFalse(ensure_customer_schema(db))

    def test_interaction_timestamp_backfill_updates_only_incomplete_rows(self):
        with sqlite3.connect(":memory:") as db:
            db.execute(
                "CREATE TABLE unared_interactions "
                "(id INTEGER PRIMARY KEY, created_at TEXT)"
            )
            db.execute(
                "INSERT INTO unared_interactions VALUES "
                "(1, '2026-11-30 10:00:00'), (2, NULL), (3, '')"
            )
            self.assertEqual(backfill_interaction_timestamps(db), 2)
            self.assertEqual(
                db.execute("SELECT created_at FROM unared_interactions WHERE id=1").fetchone()[0],
                "2026-11-30 10:00:00",
            )
            rows = db.execute(
                "SELECT created_at FROM unared_interactions WHERE id IN (2,3)"
            ).fetchall()
            self.assertTrue(all(row[0] for row in rows))
            self.assertEqual(backfill_interaction_timestamps(db), 0)

    def test_interaction_schema_backfills_legacy_timestamps_at_startup(self):
        with sqlite3.connect(":memory:") as db:
            db.execute(
                "CREATE TABLE unared_interactions "
                "(id INTEGER PRIMARY KEY, telegram_id INTEGER NOT NULL, created_at TEXT)"
            )
            db.execute("INSERT INTO unared_interactions VALUES (1, 123, '')")
            self.assertTrue(ensure_interaction_schema(db))
            self.assertTrue(
                db.execute("SELECT created_at FROM unared_interactions WHERE id=1").fetchone()[0]
            )


if __name__ == "__main__":
    unittest.main()
