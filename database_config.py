"""Helpers for selecting a durable SQLite location in Railway and local runs."""
import os


DEFAULT_DATABASE_FILENAME = "unared_payments.sqlite3"


def resolve_database_path(environ=None):
    """Prefer an explicit path, then Railway's mounted volume, then local default."""
    env = os.environ if environ is None else environ
    explicit_path = str(env.get("DATABASE_PATH") or "").strip()
    if explicit_path:
        return explicit_path

    volume_path = str(env.get("RAILWAY_VOLUME_MOUNT_PATH") or "").strip()
    if volume_path:
        return os.path.join(volume_path, DEFAULT_DATABASE_FILENAME)

    return DEFAULT_DATABASE_FILENAME
