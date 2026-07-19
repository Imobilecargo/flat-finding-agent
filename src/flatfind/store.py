"""SQLite state: seen listings, drafts, discovered agency emails, audit events."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from .models import Listing

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    uid         TEXT PRIMARY KEY,
    portal      TEXT NOT NULL,
    pid         TEXT NOT NULL,
    url         TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'new',
    score       INTEGER,
    first_seen  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    data        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS drafts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_uid TEXT NOT NULL REFERENCES listings(uid),
    to_email    TEXT,
    subject     TEXT NOT NULL,
    body        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    tg_message_id INTEGER,
    created_at  REAL NOT NULL,
    sent_at     REAL
);
CREATE TABLE IF NOT EXISTS agency_emails (
    branch_key  TEXT PRIMARY KEY,
    branch_name TEXT,
    email       TEXT,
    source_url  TEXT,
    discovered_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    kind    TEXT NOT NULL,
    listing_uid TEXT,
    detail  TEXT
);
CREATE TABLE IF NOT EXISTS kv (
    key     TEXT PRIMARY KEY,
    value   TEXT
);
"""

# Listing lifecycle:
#   new -> filtered_out | notify_failed -> notified -> drafted -> sent | skipped
VALID_STATUSES = {
    "new", "filtered_out", "notify_failed", "notified", "drafted", "sent", "skipped",
}


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        # WAL + busy timeout: tolerate brief locks (AV scanners on Windows,
        # a concurrent `flatfind status`) instead of raising immediately.
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # -- listings ---------------------------------------------------------

    def is_seen(self, uid: str) -> bool:
        row = self.db.execute("SELECT 1 FROM listings WHERE uid = ?", (uid,)).fetchone()
        return row is not None

    def unseen(self, uids: list[str]) -> set[str]:
        if not uids:
            return set()
        marks = ",".join("?" * len(uids))
        seen = {
            r["uid"]
            for r in self.db.execute(f"SELECT uid FROM listings WHERE uid IN ({marks})", uids)
        }
        return set(uids) - seen

    def upsert_listing(self, listing: Listing, status: str | None = None) -> None:
        now = time.time()
        existing = self.db.execute(
            "SELECT status FROM listings WHERE uid = ?", (listing.uid,)
        ).fetchone()
        if existing is None:
            self.db.execute(
                "INSERT INTO listings (uid, portal, pid, url, status, score, first_seen,"
                " updated_at, data) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    listing.uid,
                    listing.portal,
                    listing.pid,
                    listing.url,
                    status or "new",
                    listing.score,
                    now,
                    now,
                    listing.to_json(),
                ),
            )
        else:
            self.db.execute(
                "UPDATE listings SET status = COALESCE(?, status), score = ?,"
                " updated_at = ?, data = ? WHERE uid = ?",
                (status, listing.score, now, listing.to_json(), listing.uid),
            )
        self.db.commit()

    def set_status(self, uid: str, status: str) -> None:
        assert status in VALID_STATUSES, status
        self.db.execute(
            "UPDATE listings SET status = ?, updated_at = ? WHERE uid = ?",
            (status, time.time(), uid),
        )
        self.db.commit()

    def get_listing(self, uid: str) -> Listing | None:
        row = self.db.execute("SELECT data FROM listings WHERE uid = ?", (uid,)).fetchone()
        return Listing.from_json(row["data"]) if row else None

    def recent_listings(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT uid, status, score, first_seen, data FROM listings"
            " ORDER BY first_seen DESC LIMIT ?",
            (limit,),
        ).fetchall()

    # -- drafts -----------------------------------------------------------

    def create_draft(self, listing_uid: str, to_email: str | None, subject: str, body: str) -> int:
        cur = self.db.execute(
            "INSERT INTO drafts (listing_uid, to_email, subject, body, created_at)"
            " VALUES (?,?,?,?,?)",
            (listing_uid, to_email, subject, body, time.time()),
        )
        self.db.commit()
        return cur.lastrowid

    def get_draft(self, draft_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()

    def update_draft(self, draft_id: int, **fields) -> None:
        allowed = {"to_email", "subject", "body", "status", "tg_message_id", "sent_at"}
        keys = [k for k in fields if k in allowed]
        if not keys:
            return
        assignments = ", ".join(f"{k} = ?" for k in keys)
        self.db.execute(
            f"UPDATE drafts SET {assignments} WHERE id = ?",
            [fields[k] for k in keys] + [draft_id],
        )
        self.db.commit()

    def pending_drafts(self) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM drafts WHERE status = 'pending' ORDER BY created_at"
        ).fetchall()

    def undelivered_drafts(self) -> list[sqlite3.Row]:
        """Pending drafts whose Telegram approval card never got delivered."""
        return self.db.execute(
            "SELECT * FROM drafts WHERE status = 'pending' AND tg_message_id IS NULL"
            " ORDER BY created_at"
        ).fetchall()

    def listings_with_status(self, status: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT uid, data FROM listings WHERE status = ? ORDER BY first_seen", (status,)
        ).fetchall()

    # -- agency emails ----------------------------------------------------

    def get_agency_email(self, branch_key: str) -> str | None:
        row = self.db.execute(
            "SELECT email FROM agency_emails WHERE branch_key = ?", (branch_key,)
        ).fetchone()
        return row["email"] if row else None

    def save_agency_email(
        self, branch_key: str, branch_name: str, email: str | None, source_url: str | None
    ) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO agency_emails"
            " (branch_key, branch_name, email, source_url, discovered_at) VALUES (?,?,?,?,?)",
            (branch_key, branch_name, email, source_url, time.time()),
        )
        self.db.commit()

    # -- events / kv ------------------------------------------------------

    def log(self, kind: str, listing_uid: str | None = None, detail: str | dict | None = None) -> None:
        if isinstance(detail, dict):
            detail = json.dumps(detail, ensure_ascii=False)
        self.db.execute(
            "INSERT INTO events (ts, kind, listing_uid, detail) VALUES (?,?,?,?)",
            (time.time(), kind, listing_uid, detail),
        )
        self.db.commit()

    def get_kv(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_kv(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?,?)", (key, value))
        self.db.commit()
