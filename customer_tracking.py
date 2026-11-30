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
    columns = {column[1] for column in db.execute("PRAGMA table_info(unared_interactions)")}
    if {"button_key", "button_label"}.issubset(columns):
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_unared_interactions_action "
            "ON unared_interactions(button_key, button_label)"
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





def backfill_interaction_timestamps(db):
    """Backfill only legacy interaction rows missing their event timestamp."""
    cursor = db.execute(
        """UPDATE unared_interactions
           SET created_at=CURRENT_TIMESTAMP
           WHERE created_at IS NULL OR created_at=''"""
    )
    return max(0, int(cursor.rowcount))


def ensure_customer_schema(db):
    """Create and migrate the customer table once during application startup."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS unared_customers (
            telegram_id INTEGER PRIMARY KEY,
            username TEXT NOT NULL DEFAULT '',
            full_name TEXT NOT NULL DEFAULT '',
            first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    columns = {
        column[1] for column in db.execute("PRAGMA table_info(unared_customers)")
    }
    if "telegram_id" not in columns:
        return False
    for column, definition in (
        ("username", "TEXT NOT NULL DEFAULT ''"),
        ("full_name", "TEXT NOT NULL DEFAULT ''"),
        ("first_seen", "TEXT NOT NULL DEFAULT ''"),
        ("last_seen", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in columns:
            db.execute(
                f"ALTER TABLE unared_customers ADD COLUMN {column} {definition}"
            )
    backfill_customer_timestamps(db)
    ensure_customer_indexes(db)
    return True


def ensure_interaction_schema(db):
    """Create and migrate the interaction log once during application startup."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS unared_interactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER NOT NULL,
            username TEXT NOT NULL DEFAULT '',
            full_name TEXT NOT NULL DEFAULT '',
            button_key TEXT NOT NULL DEFAULT '',
            button_label TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    columns = {
        column[1] for column in db.execute("PRAGMA table_info(unared_interactions)")
    }
    if "telegram_id" not in columns:
        return False
    for column, definition in (
        ("username", "TEXT NOT NULL DEFAULT ''"),
        ("full_name", "TEXT NOT NULL DEFAULT ''"),
        ("button_key", "TEXT NOT NULL DEFAULT ''"),
        ("button_label", "TEXT NOT NULL DEFAULT ''"),
        ("created_at", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in columns:
            db.execute(
                f"ALTER TABLE unared_interactions ADD COLUMN {column} {definition}"
            )
    backfill_interaction_timestamps(db)
    ensure_interaction_indexes(db)
    return True
