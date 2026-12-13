import os
from urllib.parse import urlparse, unquote

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

STUDENT_IMAGES = os.path.join(BASE_DIR, "static", "student_images")
EMBEDDINGS_DIR = os.path.join(BASE_DIR, "recognition", "embeddings")

# --- Database config -------------------------------------------------------
# Local (XAMPP): defaults below work with no env vars at all.
# Render + TiDB Cloud: set DATABASE_URL, or DB_HOST/DB_PORT/DB_USER/
# DB_PASSWORD/DB_NAME in the Render dashboard (Environment tab).
# Never commit real passwords to git.


def _parse_database_url(url):
    """mysql://user:pass@host:4000/dbname  ->  dict (also accepts mysql2://)."""
    if not url:
        return {}
    parsed = urlparse(url)
    if not parsed.hostname:
        return {}
    return {
        "host": parsed.hostname,
        "port": parsed.port or 3306,
        "user": unquote(parsed.username or ""),
        "password": unquote(parsed.password or ""),
        "database": (parsed.path or "/").lstrip("/") or "",
    }


_url_cfg = _parse_database_url(
    os.environ.get("DATABASE_URL") or os.environ.get("DB_URL", "")
)

def _first_env(*names):
    for name in names:
        if os.environ.get(name):
            return os.environ[name]
    return None


MYSQL_HOST = (
    _first_env("DB_HOST", "TIDB_HOST") or _url_cfg.get("host") or "localhost"
)
MYSQL_PORT = int(
    _first_env("DB_PORT", "TIDB_PORT") or _url_cfg.get("port") or 3306
)
MYSQL_USER = (
    _first_env("DB_USER", "TIDB_USER") or _url_cfg.get("user") or "root"
)
MYSQL_PASSWORD = (
    _first_env("DB_PASSWORD", "TIDB_PASSWORD")
    if _first_env("DB_PASSWORD", "TIDB_PASSWORD") is not None
    else _url_cfg.get("password", "")
)
MYSQL_DATABASE = (
    _first_env("DB_NAME", "TIDB_DATABASE", "TIDB_DB_NAME")
    or _url_cfg.get("database")
    or "face_attendance_system"
)


def _env_bool(name, default=False):
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


# TiDB Cloud (and most cloud MySQL) require TLS. Auto-enable SSL when the
# host looks like a cloud endpoint, port is TiDB's 4000, or DB_SSL=true.
# Plain local XAMPP (localhost:3306) stays unencrypted.
MYSQL_SSL = _env_bool("DB_SSL", default=False) or MYSQL_PORT == 4000 or (
    "tidbcloud" in MYSQL_HOST or "tidb" in MYSQL_HOST
) or MYSQL_HOST not in ("localhost", "127.0.0.1", "::1", "")

# Running on Render sets RENDER=true automatically.
IS_RENDER = _env_bool("RENDER", default=False) or bool(
    os.environ.get("RENDER_SERVICE_ID")
)

SECRET_KEY = os.environ.get("SECRET_KEY", "dev-only-change-me-in-render")
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")

# Face recognition. On Render free (512 MB RAM) buffalo_l will OOM, so the
# app loads the recognizer lazily and defaults to the lighter buffalo_s.
# Set FACE_MODEL=buffalo_l locally for best accuracy, or
# DISABLE_FACE_RECOGNITION=1 to boot dashboards with no model at all.
FACE_MODEL = os.environ.get(
    "FACE_MODEL", "buffalo_s" if IS_RENDER else "buffalo_l"
)
FACE_DET_SIZE = int(os.environ.get("FACE_DET_SIZE", "320" if IS_RENDER else "640"))
DISABLE_FACE_RECOGNITION = _env_bool(
    "DISABLE_FACE_RECOGNITION", default=False
)

# Background absent-marking thread polls the DB every 60s. Off by default on
# Render (keeps the free instance/RU quota calm); enable explicitly if wanted.
ENABLE_BACKGROUND_THREAD = _env_bool(
    "ENABLE_BACKGROUND_THREAD", default=not IS_RENDER
)
