import unittest
from pathlib import Path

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

    def test_customer_directory_computes_all_report_totals_before_rendering(self):
        source = Path("bot.py").read_text(encoding="utf-8")
        start = source.index("async def admin_customers(")
        end = source.index("\n\nasync def fetch_wolvpay_invoice_statistics", start)
        handler = source[start:end]
        for name in (
            "purchased_total", "registered_total", "attention_total",
            "followup_total", "normal_total",
        ):
            self.assertIn(f"{name} =", handler)
            self.assertLess(handler.index(f"{name} ="), handler.index("report = ("))
        self.assertIn("normal_total = all_total - attention_total - followup_total", handler)

    def test_customers_button_has_a_dedicated_admin_handler_before_router(self):
        source = Path("bot.py").read_text(encoding="utf-8")
        start = source.index("def build_admin_application():")
        end = source.index("\n\nasync def admin_stats(", start)
        builder = source[start:end]
        direct = builder.index("admin_customers_button_entry")
        general = builder.index("admin_bot_callbacks")
        self.assertLess(direct, general)
        self.assertIn('pattern=r"^admin_customers$"', builder)
        self.assertIn("await admin_customers(update, context)", source)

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


class AdminStatsInvoiceAggregationTests(unittest.TestCase):
    def test_invoice_statistics_aggregate_status_counts_in_sql(self):
        source = Path("bot.py").read_text(encoding="utf-8")
        start = source.index("async def admin_stats(")
        end = source.index("\n\nasync def admin_stats_more(", start)
        handler = source[start:end]
        self.assertIn("GROUP BY UPPER(TRIM(COALESCE(status, 'UNKNOWN')))", handler)
        self.assertIn("for raw_status, raw_count in grouped_states:", handler)
        self.assertIn("for (amount,) in paid_amounts:", handler)
        self.assertNotIn("SELECT amount, status FROM", handler)
