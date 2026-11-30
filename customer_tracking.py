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
