"""Privacy-aware customer tracking and SQLite index helpers."""


def should_track_customer(chat_type, user_id, admin_id):
    """Track only non-admin users interacting with the bot in private chats."""
    if chat_type != "private" or user_id is None or admin_id is None:
        return False
    return str(user_id) != str(admin_id)


def ensure_customer_indexes(db):
    """Add idempotent indexes for customer ordering without changing records."""
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_unared_customers_last_seen "
        "ON unared_customers(last_seen DESC)"
    )


def ensure_interaction_indexes(db):
    """Speed up per-customer interaction history and last-activity lookups."""
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_unared_interactions_customer_created "
        "ON unared_interactions(telegram_id, created_at DESC)"
    )


def get_customer_registration_counts(db, owner_id):
    """Return registered, registered-today and registered-last-7-days counts.

    Customer timestamps are written with SQLite CURRENT_TIMESTAMP (UTC), so
    comparisons deliberately use SQLite UTC date/time rather than local time.
    """
    owner_id = int(owner_id)
    total = db.execute(
        "SELECT COUNT(*) FROM unared_customers WHERE telegram_id != ?",
        (owner_id,),
    ).fetchone()[0]
    today = db.execute(
        "SELECT COUNT(*) FROM unared_customers "
        "WHERE telegram_id != ? AND date(first_seen)=date('now')",
        (owner_id,),
    ).fetchone()[0]
    week = db.execute(
        "SELECT COUNT(*) FROM unared_customers "
        "WHERE telegram_id != ? AND first_seen >= datetime('now','-7 days')",
        (owner_id,),
    ).fetchone()[0]
    return int(total), int(today), int(week)



def backfill_customer_timestamps(db):
    """Backfill only legacy customer rows that are missing registration timestamps."""
    cursor = db.execute(
        """UPDATE unared_customers
           SET first_seen=CASE
                   WHEN first_seen IS NULL OR first_seen='' THEN CURRENT_TIMESTAMP
                   ELSE first_seen
               END,
               last_seen=CASE
                   WHEN last_seen IS NULL OR last_seen='' THEN CURRENT_TIMESTAMP
                   ELSE last_seen
               END
           WHERE first_seen IS NULL OR first_seen=''
              OR last_seen IS NULL OR last_seen=''"""
    )
    return max(0, int(cursor.rowcount))
