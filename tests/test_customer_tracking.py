import unittest

from customer_tracking import should_track_customer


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


if __name__ == "__main__":
    unittest.main()
