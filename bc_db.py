"""SQLite access layer (standard library only). One connection per request."""
import os
import sqlite3

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    phone TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('donor','requester','hospital','admin')),
    state TEXT, city TEXT, area TEXT, pincode TEXT,
    latitude REAL, longitude REAL,
    is_active INTEGER NOT NULL DEFAULT 1,
    email_verified INTEGER NOT NULL DEFAULT 0,
    consent_at TEXT,
    created_at TEXT NOT NULL,
    last_login TEXT
);
CREATE INDEX IF NOT EXISTS ix_users_city ON users(city);
CREATE INDEX IF NOT EXISTS ix_users_state ON users(state);

CREATE TABLE IF NOT EXISTS donor_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    donor_code TEXT UNIQUE,
    blood_group TEXT NOT NULL,
    date_of_birth TEXT NOT NULL,
    gender TEXT,
    last_donation_date TEXT,
    available INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','suspended')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_donor_search ON donor_profiles(blood_group, status, available);

CREATE TABLE IF NOT EXISTS hospitals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    registration_number TEXT NOT NULL,
    address TEXT NOT NULL,
    city TEXT NOT NULL, state TEXT NOT NULL, pincode TEXT NOT NULL,
    contact_phone TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','verified','rejected')),
    rejection_reason TEXT,
    verified_at TEXT,
    licence_doc_path TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS blood_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_code TEXT UNIQUE,
    created_by INTEGER NOT NULL REFERENCES users(id),
    patient_name TEXT NOT NULL,
    blood_group TEXT NOT NULL,
    units INTEGER NOT NULL,
    hospital_name TEXT NOT NULL,
    hospital_address TEXT NOT NULL,
    city TEXT NOT NULL, state TEXT NOT NULL, pincode TEXT NOT NULL,
    latitude REAL, longitude REAL,
    required_at TEXT NOT NULL,
    contact_number TEXT NOT NULL,
    emergency_level TEXT NOT NULL DEFAULT 'normal',
    notes TEXT,
    status TEXT NOT NULL DEFAULT 'submitted',
    search_radius_km INTEGER NOT NULL DEFAULT 10,
    include_compatible INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT,
    fulfilled_by INTEGER REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS ix_req_status ON blood_requests(status);
CREATE INDEX IF NOT EXISTS ix_req_owner ON blood_requests(created_by);

CREATE TABLE IF NOT EXISTS donor_responses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL REFERENCES blood_requests(id) ON DELETE CASCADE,
    donor_id INTEGER NOT NULL REFERENCES donor_profiles(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'notified',
    notified_at TEXT NOT NULL,
    responded_at TEXT,
    UNIQUE (request_id, donor_id)
);
CREATE INDEX IF NOT EXISTS ix_resp_donor ON donor_responses(donor_id, status);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    link TEXT,
    is_read INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_notif_user ON notifications(user_id, is_read);

CREATE TABLE IF NOT EXISTS donation_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    donor_id INTEGER NOT NULL REFERENCES donor_profiles(id) ON DELETE CASCADE,
    request_id INTEGER REFERENCES blood_requests(id) ON DELETE SET NULL,
    donated_on TEXT NOT NULL,
    hospital_name TEXT,
    confirmed_by INTEGER REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reporter_id INTEGER NOT NULL REFERENCES users(id),
    reported_user_id INTEGER NOT NULL REFERENCES users(id),
    reason TEXT NOT NULL,
    details TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','resolved','dismissed')),
    created_at TEXT NOT NULL,
    resolved_by INTEGER REFERENCES users(id),
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS admin_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER REFERENCES users(id),
    action TEXT NOT NULL,
    target TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_attempts_key ON login_attempts(key, created_at);
"""


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(current_app.config["DATABASE"], timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


def close_db(exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()  # anything not committed is rolled back


def q_all(sql, args=()):
    return [dict(r) for r in get_db().execute(sql, args).fetchall()]


def q_one(sql, args=()):
    row = get_db().execute(sql, args).fetchone()
    return dict(row) if row else None


def q_val(sql, args=(), default=0):
    row = get_db().execute(sql, args).fetchone()
    return row[0] if row is not None and row[0] is not None else default


def run(sql, args=()):
    return get_db().execute(sql, args)


def commit():
    get_db().commit()


def rollback():
    get_db().rollback()


def init_db(path):
    """Create the schema (idempotent). Safe to call on every start-up."""
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    try:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.DatabaseError:
            pass  # some network filesystems refuse WAL; default mode still works
        conn.executescript(SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(hospitals)")}
        if "licence_doc_path" not in cols:  # database created by an older version of this project
            conn.execute("ALTER TABLE hospitals ADD COLUMN licence_doc_path TEXT")
        conn.commit()
    finally:
        conn.close()
