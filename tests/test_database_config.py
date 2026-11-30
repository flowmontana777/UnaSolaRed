import os
import unittest

from database_config import (
    DEFAULT_DATABASE_FILENAME,
    database_storage_status,
    resolve_database_path,
)


class DatabasePathTests(unittest.TestCase):
    def test_explicit_database_path_has_highest_priority(self):
        env = {
            "DATABASE_PATH": "/custom/db.sqlite3",
            "RAILWAY_VOLUME_MOUNT_PATH": "/data",
        }
        self.assertEqual(resolve_database_path(env), "/custom/db.sqlite3")

    def test_railway_volume_is_used_when_no_explicit_path_exists(self):
        env = {"RAILWAY_VOLUME_MOUNT_PATH": "/data"}
        self.assertEqual(
            resolve_database_path(env),
            os.path.join("/data", DEFAULT_DATABASE_FILENAME),
        )

    def test_whitespace_only_values_fall_back_to_local_default(self):
        env = {
            "DATABASE_PATH": "   ",
            "RAILWAY_VOLUME_MOUNT_PATH": "   ",
        }
        self.assertEqual(resolve_database_path(env), DEFAULT_DATABASE_FILENAME)

    def test_local_default_is_preserved_without_railway_volume(self):
        self.assertEqual(resolve_database_path({}), DEFAULT_DATABASE_FILENAME)

    def test_railway_without_volume_warns_that_persistence_is_unverified(self):
        state, detail = database_storage_status(
            {"RAILWAY_ENVIRONMENT": "production"},
            "/app/unared_payments.sqlite3",
        )
        self.assertEqual(state, "WARN")
        self.assertIn("persistencia no verificada", detail)

    def test_railway_database_inside_volume_is_accepted(self):
        state, detail = database_storage_status(
            {"RAILWAY_ENVIRONMENT": "production", "RAILWAY_VOLUME_MOUNT_PATH": "/data"},
            "/data/unared_payments.sqlite3",
        )
        self.assertEqual(state, "OK")
        self.assertIn("dentro", detail)

    def test_explicit_database_path_outside_volume_warns(self):
        state, detail = database_storage_status(
            {
                "RAILWAY_ENVIRONMENT": "production",
                "RAILWAY_VOLUME_MOUNT_PATH": "/data",
                "DATABASE_PATH": "/app/unared_payments.sqlite3",
            },
        )
        self.assertEqual(state, "WARN")
        self.assertIn("fuera", detail)

    def test_local_environment_is_reported_without_railway_warning(self):
        state, detail = database_storage_status({}, "/tmp/unared.sqlite3")
        self.assertEqual(state, "OK")
        self.assertIn("local", detail)


if __name__ == "__main__":
    unittest.main()
