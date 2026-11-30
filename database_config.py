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



def database_storage_status(environ=None, database_path=None):
    """Report whether the active SQLite path is configured inside a Railway volume."""
    env = os.environ if environ is None else environ
    railway_environment = bool(str(env.get("RAILWAY_ENVIRONMENT") or "").strip())
    volume_path = str(env.get("RAILWAY_VOLUME_MOUNT_PATH") or "").strip()
    active_path = os.path.abspath(
        str(database_path or resolve_database_path(env))
    )

    if not railway_environment and not volume_path:
        return "OK", "Entorno local · almacenamiento SQLite local"

    if not volume_path:
        return "WARN", "Railway sin RAILWAY_VOLUME_MOUNT_PATH · persistencia no verificada"

    volume_root = os.path.abspath(volume_path)
    try:
        is_inside_volume = os.path.commonpath((volume_root, active_path)) == volume_root
    except ValueError:
        is_inside_volume = False

    if not is_inside_volume:
        return "WARN", "DATABASE_PATH está fuera del volumen Railway configurado"

    return "OK", "SQLite configurado dentro de RAILWAY_VOLUME_MOUNT_PATH"
