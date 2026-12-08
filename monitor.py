"""
Core LinkedIn monitoring logic.
Polls each configured account for new messages and connection requests.
"""

import sqlite3
import json
import time
import logging
from datetime import datetime
from typing import Optional

from linkedin_api import Linkedin

log = logging.getLogger(__name__)


DB_PATH = "linkedin_monitor.db"


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def init_db():
    con = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    cur = con.cursor()
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS seen_messages (
            profile_email TEXT NOT NULL,
            conversation_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            seen_at TEXT NOT NULL,
            PRIMARY KEY (profile_email, conversation_id, message_id)
        );

        CREATE TABLE IF NOT EXISTS seen_invitations (
            profile_email TEXT NOT NULL,
            invitation_id TEXT NOT NULL,
            seen_at TEXT NOT NULL,
            PRIMARY KEY (profile_email, invitation_id)
        );

        CREATE TABLE IF NOT EXISTS activity_feed (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_email TEXT NOT NULL,
            profile_name TEXT NOT NULL,
            event_type TEXT NOT NULL,       -- 'message' | 'invitation'
            title TEXT NOT NULL,
            detail TEXT,
            link TEXT,
            raw_json TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS profile_status (
            email TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            last_checked TEXT,
            last_error TEXT,
            connected INTEGER DEFAULT 0
        );
    """)
    con.commit()
    con.close()


def get_db():
    con = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


# ---------------------------------------------------------------------------
# Per-profile monitor
# ---------------------------------------------------------------------------

class ProfileMonitor:
    def __init__(self, email: str, name: str, notify_on_start: bool = False,
                 password: str = "", li_at_cookie: str = ""):
        self.email = email
        self.password = password
        self.li_at_cookie = li_at_cookie
        self.name = name
        self.notify_on_start = notify_on_start
        self.api: Optional[Linkedin] = None
        self._first_run = True

    def connect(self) -> bool:
        try:
            if self.li_at_cookie:
                # Cookie-based auth — no password stored
                self.api = Linkedin(
                    self.email, "",
                    cookies={"li_at": self.li_at_cookie},
                    authenticate=False,
                )
            else:
                self.api = Linkedin(self.email, self.password)
            _upsert_status(self.email, self.name, connected=True, error=None)
            log.info("Connected: %s (%s)", self.name, self.email)
            return True
        except Exception as exc:
            _upsert_status(self.email, self.name, connected=False, error=str(exc))
            log.error("Failed to connect %s: %s", self.email, exc)
            self.api = None
            return False

    def poll(self) -> dict:
        """Check for new messages and invitations. Returns counts of new items."""
        if self.api is None:
            if not self.connect():
                return {"messages": 0, "invitations": 0}

        new_messages = 0
        new_invitations = 0

        try:
            new_messages = self._check_messages()
        except Exception as exc:
            log.warning("Error checking messages for %s: %s", self.email, exc)
            if "login" in str(exc).lower() or "auth" in str(exc).lower():
                self.api = None  # force reconnect next time

        try:
            new_invitations = self._check_invitations()
        except Exception as exc:
            log.warning("Error checking invitations for %s: %s", self.email, exc)

        _upsert_status(self.email, self.name, connected=True, error=None)
        self._first_run = False
        return {"messages": new_messages, "invitations": new_invitations}

    # ------------------------------------------------------------------
    def _check_messages(self) -> int:
        conversations = self.api.get_conversations()
        new_count = 0
        con = get_db()
        cur = con.cursor()

        for conv in conversations.get("elements", []):
            conv_id = conv.get("entityUrn", "")
            events = conv.get("events", [])
            for event in events:
                msg_id = event.get("dashEntityUrn") or event.get("entityUrn", "")
                if not msg_id:
                    continue

                # Already seen?
                row = cur.execute(
                    "SELECT 1 FROM seen_messages WHERE profile_email=? AND conversation_id=? AND message_id=?",
                    (self.email, conv_id, msg_id)
                ).fetchone()
                if row:
                    continue

                # Mark as seen
                cur.execute(
                    "INSERT OR IGNORE INTO seen_messages VALUES (?,?,?,?)",
                    (self.email, conv_id, msg_id, _now())
                )

                # Skip on first run unless requested
                if self._first_run and not self.notify_on_start:
                    continue

                sender = _extract_sender(event)
                body = _extract_body(event)
                _add_activity(con, self.email, self.name, "message", sender, body, link=None, raw=event)
                new_count += 1

        con.commit()
        con.close()
        return new_count

    def _check_invitations(self) -> int:
        invitations = self.api.get_invitations()
        new_count = 0
        con = get_db()
        cur = con.cursor()

        for inv in invitations:
            inv_id = inv.get("entityUrn") or inv.get("id", "")
            if not inv_id:
                continue

            row = cur.execute(
                "SELECT 1 FROM seen_invitations WHERE profile_email=? AND invitation_id=?",
                (self.email, inv_id)
            ).fetchone()
            if row:
                continue

            cur.execute(
                "INSERT OR IGNORE INTO seen_invitations VALUES (?,?,?)",
                (self.email, inv_id, _now())
            )

            if self._first_run and not self.notify_on_start:
                continue

            sender_name = _extract_invitation_sender(inv)
            message = inv.get("message") or inv.get("customMessage") or ""
            _add_activity(con, self.email, self.name, "invitation", sender_name, message, link=None, raw=inv)
            new_count += 1

        con.commit()
        con.close()
        return new_count


# ---------------------------------------------------------------------------
# Shared state helpers
# ---------------------------------------------------------------------------

def _now():
    return datetime.utcnow().isoformat()


def _upsert_status(email, name, connected, error):
    con = get_db()
    con.execute(
        """INSERT INTO profile_status (email, name, last_checked, last_error, connected)
           VALUES (?,?,?,?,?)
           ON CONFLICT(email) DO UPDATE SET
             name=excluded.name,
             last_checked=excluded.last_checked,
             last_error=excluded.last_error,
             connected=excluded.connected""",
        (email, name, _now(), error, 1 if connected else 0)
    )
    con.commit()
    con.close()


def _add_activity(con, email, name, event_type, title, detail, link, raw):
    con.execute(
        """INSERT INTO activity_feed
           (profile_email, profile_name, event_type, title, detail, link, raw_json, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (email, name, event_type, title, detail or "", link or "", json.dumps(raw), _now())
    )


def _extract_sender(event: dict) -> str:
    try:
        actor = event.get("from", {}) or {}
        member = actor.get("com.linkedin.voyager.messaging.MessagingMember", {}) or {}
        mini = member.get("miniProfile", {}) or {}
        first = mini.get("firstName", "")
        last = mini.get("lastName", "")
        return f"{first} {last}".strip() or "Unknown"
    except Exception:
        return "Unknown"


def _extract_body(event: dict) -> str:
    try:
        body = event.get("eventContent", {})
        msg = body.get("com.linkedin.voyager.messaging.event.MessageEvent", {})
        return msg.get("attributedBody", {}).get("text", "")[:200]
    except Exception:
        return ""


def _extract_invitation_sender(inv: dict) -> str:
    try:
        sender = inv.get("fromMember") or inv.get("genericInvitee") or {}
        mini = sender.get("miniProfile", {}) or {}
        first = mini.get("firstName", "")
        last = mini.get("lastName", "")
        return f"{first} {last}".strip() or inv.get("title", {}).get("text", "Someone")
    except Exception:
        return "Someone"


# ---------------------------------------------------------------------------
# Feed / status queries used by Flask routes
# ---------------------------------------------------------------------------

def get_activity_feed(limit=50, event_type=None, profile_email=None):
    con = get_db()
    clauses = []
    params = []
    if event_type:
        clauses.append("event_type=?")
        params.append(event_type)
    if profile_email:
        clauses.append("profile_email=?")
        params.append(profile_email)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = con.execute(
        f"SELECT * FROM activity_feed {where} ORDER BY created_at DESC LIMIT ?",
        params + [limit]
    ).fetchall()
    con.close()
    return [dict(r) for r in rows]


def get_profile_statuses():
    con = get_db()
    rows = con.execute("SELECT * FROM profile_status ORDER BY name").fetchall()
    con.close()
    return [dict(r) for r in rows]


def get_unread_counts():
    con = get_db()
    rows = con.execute(
        """SELECT profile_email, event_type, COUNT(*) as cnt
           FROM activity_feed
           GROUP BY profile_email, event_type"""
    ).fetchall()
    con.close()
    result = {}
    for r in rows:
        result.setdefault(r["profile_email"], {})[r["event_type"]] = r["cnt"]
    return result
