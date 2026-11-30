"""Privacy-aware helpers for deciding which Telegram users are customers."""


def should_track_customer(chat_type, user_id, admin_id):
    """Track only non-admin users interacting with the bot in private chats."""
    if chat_type != "private" or user_id is None or admin_id is None:
        return False
    return str(user_id) != str(admin_id)
