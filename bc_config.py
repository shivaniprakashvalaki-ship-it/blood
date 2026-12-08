"""Central configuration. Every value can be overridden with an environment variable."""
import os

BASE_DIR = os.path.abspath(os.path.dirname(__file__))


def env_bool(name, default=False):
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


class Config:
    APP_ENV = os.environ.get("APP_ENV", "development").strip().lower()
    IS_PRODUCTION = APP_ENV == "production"
    BASE_DIR = BASE_DIR

    # In production a missing SECRET_KEY is a hard error (checked in app.py).
    SECRET_KEY = os.environ.get("SECRET_KEY") or (
        None if IS_PRODUCTION else "dev-only-insecure-key-change-me"
    )

    # SQLite file location. On Docker / a VPS point this at a persistent volume.
    DATABASE = os.environ.get("DATABASE_PATH") or os.path.join(BASE_DIR, "bloodconnect.db")

    # Sessions / cookies
    SESSION_COOKIE_NAME = "bloodconnect_session"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = IS_PRODUCTION and env_bool("COOKIE_SECURE", True)
    MAX_CONTENT_LENGTH = 3 * 1024 * 1024  # 3 MB request cap (licence documents are limited to 2 MB each)
    TRUST_PROXY = env_bool("TRUST_PROXY", IS_PRODUCTION)  # behind Render/Nginx/etc.

    # Business settings
    REQUIRE_EMAIL_VERIFICATION = env_bool("REQUIRE_EMAIL_VERIFICATION", False)
    RESPONSE_TIMEOUT_HOURS = env_int("RESPONSE_TIMEOUT_HOURS", 6)
    REQUEST_EXPIRY_GRACE_HOURS = env_int("REQUEST_EXPIRY_GRACE_HOURS", 6)
    MAX_DONORS_PER_REQUEST = env_int("MAX_DONORS_PER_REQUEST", 50)

    # Email (optional). Without MAIL_SERVER, emails are written to the server log only.
    MAIL_SERVER = os.environ.get("MAIL_SERVER", "").strip()
    MAIL_PORT = env_int("MAIL_PORT", 587)
    MAIL_USE_TLS = env_bool("MAIL_USE_TLS", True)
    MAIL_USERNAME = os.environ.get("MAIL_USERNAME", "")
    MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD", "")
    MAIL_FROM = os.environ.get("MAIL_FROM", "BloodConnect <no-reply@localhost>")
    SITE_URL = os.environ.get("SITE_URL", "").strip()  # e.g. https://bloodconnect.example.com (used in emails)

    # Optional: auto-create the first admin on startup (useful on hosts without a shell).
    ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "").strip().lower()
    ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
    ADMIN_NAME = os.environ.get("ADMIN_NAME", "Site Administrator")

    # Supabase Storage (hospital licence documents). The publishable key is designed to be public and is
    # limited by the bucket policies in supabase_setup.sql. NEVER put a service_role / secret key in this file.
    SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://hlmlxhkwppeqizzdipax.supabase.co").strip().rstrip("/")
    SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "sb_publishable_5FD2yU8LbELpdSpZ-V-Flw_8Lgf-_Ct").strip()
    SUPABASE_BUCKET = os.environ.get("SUPABASE_BUCKET", "hospital-docs").strip()
