import sqlite3
import unittest

from invoice_reminders import (
    REMINDER_COUNT,
    claim_due_invoice_reminder,
    complete_invoice_reminder,
    defer_invoice_reminder,
    ensure_invoice_reminder_schema,
    invoice_reminder_claim_is_active,
    mark_invoice_reminder_delivery_unknown,
    schedule_invoice_reminders,
    stop_invoice_reminders,
    stop_invoice_reminders_for_provider_status,
)


class InvoiceReminderLedgerTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        ensure_invoice_reminder_schema(self.db)

    def tearDown(self):
        self.db.close()

    def schedule(self, invoice_id="INV-1"):
        result = schedule_invoice_reminders(
            self.db, invoice_id, "demo_bot_invoices", 77, "35.00",
            "BOT OTP", "https://checkout.example/INV-1", interval_seconds=1,
        )
        self.db.commit()
        return result

    def test_schedule_is_idempotent(self):
        self.assertTrue(self.schedule())
        self.assertFalse(self.schedule())
        row = self.db.execute(
            "SELECT sent_count, status FROM unared_invoice_reminders WHERE invoice_id='INV-1'"
        ).fetchone()
        self.assertEqual(row, (0, "ACTIVE"))

    def test_rejects_unsupported_invoice_table(self):
        with self.assertRaises(ValueError):
            schedule_invoice_reminders(
                self.db, "INV-X", "users", 77, "1", "test",
                "https://checkout.example/x",
            )

    def test_due_claim_is_unique_and_claim_token_is_required(self):
        self.schedule()
        self.db.execute(
            "UPDATE unared_invoice_reminders SET next_at=datetime('now','-1 second')"
        )
        self.db.commit()
        claim = claim_due_invoice_reminder(self.db)
        self.assertIsNotNone(claim)
        self.assertEqual(claim["invoice_id"], "INV-1")
        self.assertTrue(invoice_reminder_claim_is_active(
            self.db, "INV-1", claim["claim_token"]
        ))
        self.assertIsNone(claim_due_invoice_reminder(self.db))

    def test_three_deliveries_complete_the_reminder_sequence(self):
        self.schedule()
        for expected in range(1, REMINDER_COUNT + 1):
            self.db.execute(
                "UPDATE unared_invoice_reminders SET next_at=datetime('now','-1 second')"
            )
            self.db.commit()
            claim = claim_due_invoice_reminder(self.db)
            self.assertIsNotNone(claim)
            self.assertTrue(complete_invoice_reminder(
                self.db, "INV-1", claim["claim_token"], expected, interval_seconds=1
            ))
            self.db.commit()
        row = self.db.execute(
            "SELECT sent_count, status, claim_token FROM unared_invoice_reminders WHERE invoice_id='INV-1'"
        ).fetchone()
        self.assertEqual(row, (3, "COMPLETED", None))

    def test_defer_does_not_increment_sent_count(self):
        self.schedule()
        self.db.execute(
            "UPDATE unared_invoice_reminders SET next_at=datetime('now','-1 second')"
        )
        self.db.commit()
        claim = claim_due_invoice_reminder(self.db)
        self.assertTrue(defer_invoice_reminder(
            self.db, "INV-1", claim["claim_token"], "provider unavailable", 1
        ))
        self.db.commit()
        row = self.db.execute(
            "SELECT sent_count, status, claim_token FROM unared_invoice_reminders WHERE invoice_id='INV-1'"
        ).fetchone()
        self.assertEqual(row, (0, "ACTIVE", None))

    def test_customer_request_stops_even_completed_reminders_without_canceling_invoice(self):
        self.schedule()
        self.db.execute(
            "UPDATE unared_invoice_reminders SET status='COMPLETED', sent_count=3"
        )
        self.assertTrue(stop_invoice_reminders(self.db, "INV-1", 77))
        self.db.commit()
        row = self.db.execute(
            "SELECT status, stop_reason, cancel_requested_at FROM unared_invoice_reminders WHERE invoice_id='INV-1'"
        ).fetchone()
        self.assertEqual(row[0], "STOPPED")
        self.assertEqual(row[1], "customer_request")
        self.assertIsNotNone(row[2])

    def test_duplicate_schedule_does_not_reactivate_customer_stopped_reminders(self):
        self.schedule()
        self.assertTrue(stop_invoice_reminders(self.db, "INV-1", 77))
        self.db.commit()
        self.assertFalse(self.schedule())
        row = self.db.execute(
            "SELECT status, stop_reason FROM unared_invoice_reminders WHERE invoice_id='INV-1'"
        ).fetchone()
        self.assertEqual(row, ("STOPPED", "customer_request"))

    def test_other_customer_cannot_stop_reminders(self):
        self.schedule()
        self.assertFalse(stop_invoice_reminders(self.db, "INV-1", 88))
        row = self.db.execute(
            "SELECT status FROM unared_invoice_reminders WHERE invoice_id='INV-1'"
        ).fetchone()
        self.assertEqual(row[0], "ACTIVE")

    def test_ambiguous_telegram_delivery_is_not_retried_automatically(self):
        self.schedule()
        self.db.execute(
            "UPDATE unared_invoice_reminders SET next_at=datetime('now','-1 second')"
        )
        self.db.commit()
        claim = claim_due_invoice_reminder(self.db)
        self.assertTrue(mark_invoice_reminder_delivery_unknown(
            self.db, "INV-1", claim["claim_token"], "Telegram send outcome unknown"
        ))
        self.db.commit()
        row = self.db.execute(
            "SELECT status, last_error, claim_token FROM unared_invoice_reminders WHERE invoice_id='INV-1'"
        ).fetchone()
        self.assertEqual(row[0], "DELIVERY_UNKNOWN")
        self.assertIn("outcome unknown", row[1])
        self.assertIsNone(row[2])

    def test_provider_active_status_cannot_stop_reminders_but_paid_can(self):
        self.schedule()
        with self.assertRaises(ValueError):
            stop_invoice_reminders_for_provider_status(self.db, "INV-1", "AWAITING_PAYMENT")
        self.assertTrue(stop_invoice_reminders_for_provider_status(self.db, "INV-1", "PAID"))
        self.db.commit()
        row = self.db.execute(
            "SELECT status, stop_reason FROM unared_invoice_reminders WHERE invoice_id='INV-1'"
        ).fetchone()
        self.assertEqual(row, ("STOPPED", "provider_paid"))

    def test_verified_nonpayable_provider_status_stops_reminders(self):
        self.schedule()
        self.assertTrue(stop_invoice_reminders_for_provider_status(
            self.db, "INV-1", "CANCELLED"
        ))
        self.db.commit()
        row = self.db.execute(
            "SELECT status, stop_reason FROM unared_invoice_reminders WHERE invoice_id='INV-1'"
        ).fetchone()
        self.assertEqual(row, ("STOPPED", "provider_cancelled"))


if __name__ == "__main__":
    unittest.main()
