import unittest

from admin_routing import resolve_admin_route


class AdminRoutingTests(unittest.TestCase):
    def test_primary_admin_sections_keep_their_routes(self):
        for route in (
            "admin_home",
            "admin_stats",
            "admin_stats_more",
            "admin_customers",
            "admin_billing",
            "admin_activity",
            "admin_delivery_reviews",
            "admin_paid_undelivered",
            "admin_system_health",
            "admin_notification_history",
            "admin_invoice_reconciliation",
        ):
            with self.subTest(route=route):
                self.assertEqual(resolve_admin_route(route), route)

    def test_customer_pagination_and_filters_route_to_customer_screen(self):
        cases = (
            ("admin_customers:3", "admin_customers"),
            ("admin_customers_filter:attention:2", "admin_customers"),
            ("admin_customers_filter:purchased:1", "admin_customers"),
        )
        for callback, expected in cases:
            with self.subTest(callback=callback):
                self.assertEqual(resolve_admin_route(callback), expected)

    def test_other_paginated_sections_keep_their_screen(self):
        cases = (
            ("admin_delivery_reviews:FAILED:2", "admin_delivery_reviews"),
            ("admin_paid_undelivered:3", "admin_paid_undelivered"),
            ("admin_notification_history:failed:2", "admin_notification_history"),
            ("admin_invoice_reconciliation:ambiguous:4", "admin_invoice_reconciliation"),
        )
        for callback, expected in cases:
            with self.subTest(callback=callback):
                self.assertEqual(resolve_admin_route(callback), expected)

    def test_invalid_values_are_handled_without_crashing(self):
        self.assertIsNone(resolve_admin_route(None))
        self.assertIsNone(resolve_admin_route(""))
        self.assertEqual(resolve_admin_route("unknown_callback"), "unknown_callback")


if __name__ == "__main__":
    unittest.main()
