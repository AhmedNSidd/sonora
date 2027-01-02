"""SQLite storage. Spotify logins are encrypted before they are written."""
import fcntl
import json
import secrets
import sqlite3
import time

from cryptography.fernet import Fernet

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new',      -- new, awaiting_email, requested, approved, leaving
    paused INTEGER NOT NULL DEFAULT 0,
    conn_id TEXT,                            -- Telegram business connection
    can_photo INTEGER NOT NULL DEFAULT 0,
    token BLOB,                              -- encrypted Spotify login
    authorized_at REAL,
    needs_login INTEGER NOT NULL DEFAULT 0,
    warned_day TEXT,
    track_id TEXT,                           -- style and song of the card right now
    style TEXT NOT NULL DEFAULT 'photo',     -- photo (the song over their own) or rain (the same, moving)
    card TEXT NOT NULL DEFAULT 'none',       -- none, setting, up, removing (see updater.py)
    card_photo TEXT,                         -- Telegram's id for the card
    base_photo TEXT,                         -- the photo that was there before it
    card_print BLOB,                         -- tiny copy of the card, to recognise it by its looks
    last_update REAL NOT NULL DEFAULT 0,
    last_played REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS logins (
    state TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (           -- how many requests we make, to learn what Spotify and Telegram allow
    hour INTEGER NOT NULL,                   -- hours since 1970
    what TEXT NOT NULL,                      -- spotify or photo
    count INTEGER NOT NULL,
    PRIMARY KEY (hour, what)
);
CREATE TABLE IF NOT EXISTS limits (          -- each time one of them said it was too much
    at REAL NOT NULL,
    what TEXT NOT NULL,
    reason TEXT NOT NULL,
    wait REAL NOT NULL,                      -- seconds they told us to wait
    last_hour INTEGER NOT NULL,              -- requests in the last one to two hours, and day
    last_day INTEGER NOT NULL
);
"""
LOGIN_TTL = 30 * 60


class Store:
    def __init__(self, path, key):
        self.fernet = Fernet(key)
        # Two copies running at once could each take down the same card, and the second would hit a real photo
        self.lock = open(path + ".lock", "w")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("Another copy of Sonora is already using this database.") from None
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA secure_delete=ON")  # deleted people really are gone from the file
        self.db.executescript(SCHEMA)
        have = [c["name"] for c in self.db.execute("PRAGMA table_info(users)")]
        for name, kind in (("card_print", "BLOB"), ("style", "TEXT NOT NULL DEFAULT 'photo'")):
            if name not in have:
                self.db.execute(f"ALTER TABLE users ADD COLUMN {name} {kind}")
        self.db.execute("UPDATE users SET style='photo' WHERE style='art'")  # a style there used to be

    def close(self):
        self.db.close()
        self.lock.close()

    # People
    def get(self, user_id):
        return self.db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()

    def ensure(self, user_id, name):
        self.db.execute("INSERT INTO users (user_id, name, style) VALUES (?, ?, 'photo') "
                        "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name", (user_id, name))
        return self.get(user_id)

    def update(self, user_id, **fields):
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE users SET {cols} WHERE user_id=?", (*fields.values(), user_id))

    def delete(self, user_id):
        self.db.execute("DELETE FROM logins WHERE user_id=?", (user_id,))
        self.db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def places_taken(self, owner_id):
        return self.db.execute("SELECT COUNT(*) FROM users WHERE status='approved' AND user_id<>?",
                               (owner_id,)).fetchone()[0]

    def active(self):
        """Everyone to look after: fully connected, with a card still up, or on their way out."""
        return self.db.execute(
            "SELECT * FROM users WHERE status='leaving' OR conn_id IS NOT NULL AND (card<>'none' OR "
            "(status='approved' AND token IS NOT NULL AND can_photo=1 AND paused=0 AND needs_login=0))").fetchall()

    def with_token(self):
        return self.db.execute("SELECT * FROM users WHERE token IS NOT NULL").fetchall()

    # What Spotify and Telegram allow
    def count(self, what):
        self.db.execute("INSERT INTO usage VALUES (?, ?, 1) ON CONFLICT(hour, what) DO UPDATE SET count=count+1",
                        (int(time.time() // 3600), what))

    def used(self, what, hours):
        """Requests in this clock hour and the ones before it."""
        return self.db.execute("SELECT COALESCE(SUM(count), 0) FROM usage WHERE what=? AND hour>?",
                               (what, int(time.time() // 3600) - hours)).fetchone()[0]

    def limited(self, what, reason, wait):
        hour, day = self.used(what, 2), self.used(what, 24)
        self.db.execute("INSERT INTO limits VALUES (?, ?, ?, ?, ?, ?)", (time.time(), what, reason, wait, hour, day))
        return hour, day

    def was_limited(self, what, since):
        return bool(self.db.execute("SELECT 1 FROM limits WHERE what=? AND at>?", (what, time.time() - since)).fetchone())

    # Spotify logins
    def save_token(self, user_id, token):
        self.update(user_id, token=self.fernet.encrypt(json.dumps(token).encode()))

    def token(self, user_id):
        row = self.get(user_id)
        return json.loads(self.fernet.decrypt(row["token"])) if row and row["token"] else None

    # One-time login links
    def new_login(self, user_id):
        self.db.execute("DELETE FROM logins WHERE created<?", (time.time() - LOGIN_TTL,))
        state = secrets.token_urlsafe(32)
        self.db.execute("INSERT INTO logins VALUES (?, ?, ?)", (state, user_id, time.time()))
        return state

    def login_user(self, state):
        row = self.db.execute("SELECT user_id FROM logins WHERE state=? AND created>=?",
                              (state, time.time() - LOGIN_TTL)).fetchone()
        return row["user_id"] if row else None

    def finish_login(self, user_id):
        self.db.execute("DELETE FROM logins WHERE user_id=?", (user_id,))
