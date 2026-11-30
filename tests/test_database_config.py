import os
import unittest

from database_config import DEFAULT_DATABASE_FILENAME, resolve_database_path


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


if __name__ == "__main__":
    unittest.main()
