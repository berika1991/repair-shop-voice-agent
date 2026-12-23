"""SQLite storage. One row per call and at most one request per call."""
from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager

from .config import data_dir

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
  call_id TEXT PRIMARY KEY,
  shop_id TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'phone',
  from_number TEXT,
  created_at REAL NOT NULL,
  ended_at REAL,
  analyzed_at REAL,
  duration_s INTEGER,
  end_reason TEXT,
  summary TEXT,
  sentiment TEXT,
  transcript TEXT,
  email_state TEXT NOT NULL DEFAULT 'pending',   -- pending | sending | sent | skipped
  email_attempts INTEGER NOT NULL DEFAULT 0,
  email_at REAL
);
CREATE TABLE IF NOT EXISTS requests (
  call_id TEXT PRIMARY KEY REFERENCES calls(call_id) ON DELETE CASCADE,
  request_type TEXT NOT NULL,
  caller_name TEXT NOT NULL,
  callback_number TEXT NOT NULL,
  vehicle TEXT,
  concern TEXT NOT NULL,
  preferred_time TEXT,
  drivable TEXT,
  urgent INTEGER NOT NULL DEFAULT 0,
  updated_at REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'requested' CHECK (status IN ('requested', 'confirmed')),
  scheduler_ref TEXT,
  -- Only a scheduling system can confirm: 'confirmed' is impossible without its booking reference.
  CHECK (status = 'requested' OR scheduler_ref IS NOT NULL)
);
"""


@contextmanager
def db():
    con = sqlite3.connect(data_dir() / "receptionist.db", timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        with con:
            yield con
    finally:
        con.close()


def init() -> None:
    with db() as con:
        con.executescript(SCHEMA)


def touch_call(call_id: str, shop_id: str, source: str = "phone", from_number: str | None = None) -> None:
    with db() as con:
        con.execute(
            """INSERT INTO calls (call_id, shop_id, source, from_number, created_at) VALUES (?,?,?,?,?)
               ON CONFLICT(call_id) DO UPDATE SET from_number = COALESCE(calls.from_number, excluded.from_number)""",
            (call_id, shop_id, source, from_number, time.time()),
        )


def save_request(call_id: str, r: dict) -> None:
    fields = ["request_type", "caller_name", "callback_number", "vehicle", "concern", "preferred_time",
              "drivable", "urgent"]
    updates = ", ".join(f"{f} = excluded.{f}" for f in fields + ["updated_at"])
    with db() as con:
        con.execute(
            f"""INSERT INTO requests (call_id, {', '.join(fields)}, updated_at)
                VALUES (?{', ?' * (len(fields) + 1)})
                ON CONFLICT(call_id) DO UPDATE SET {updates}""",
            (call_id, *[r.get(f) for f in fields], time.time()),
        )


def finish_call(call_id: str, analyzed: bool, **v) -> None:
    """Record end-of-call details. Events can repeat or arrive out of order, so never blank out a value."""
    cols = ["duration_s", "end_reason", "summary", "sentiment", "transcript"]
    sets = ", ".join(f"{c} = COALESCE(?, {c})" for c in cols)
    now = time.time()
    with db() as con:
        con.execute(
            f"UPDATE calls SET ended_at = COALESCE(ended_at, ?), analyzed_at = COALESCE(analyzed_at, ?), {sets} "
            "WHERE call_id = ?",
            (now, now if analyzed else None, *[v.get(c) for c in cols], call_id),
        )


def get(call_id: str) -> tuple[dict | None, dict | None]:
    with db() as con:
        call = con.execute("SELECT * FROM calls WHERE call_id = ?", (call_id,)).fetchone()
        req = con.execute("SELECT * FROM requests WHERE call_id = ?", (call_id,)).fetchone()
    return (dict(call) if call else None, dict(req) if req else None)


def recent(limit: int = 100) -> list[dict]:
    with db() as con:
        rows = con.execute(
            """SELECT c.*, r.request_type, r.caller_name, r.callback_number, r.vehicle, r.concern,
                      r.preferred_time, r.urgent, r.status
               FROM calls c LEFT JOIN requests r USING (call_id)
               WHERE c.ended_at IS NOT NULL OR r.call_id IS NOT NULL
               ORDER BY c.created_at DESC LIMIT ?""", (limit,)).fetchall()
    return [dict(r) for r in rows]


def web_calls_since(ts: float) -> int:
    with db() as con:
        return con.execute("SELECT COUNT(*) FROM calls WHERE source = 'web' AND created_at > ?", (ts,)).fetchone()[0]


# --- email bookkeeping: each call is emailed once, and failures are retried ---

MAX_ATTEMPTS = 8


def claim_email(call_id: str) -> bool:
    """Atomically take the right to send. A repeated webhook loses the race and sends nothing."""
    with db() as con:
        cur = con.execute(
            "UPDATE calls SET email_state = 'sending', email_attempts = email_attempts + 1, email_at = ? "
            "WHERE call_id = ? AND email_state = 'pending'", (time.time(), call_id))
        return cur.rowcount == 1


def set_email_state(call_id: str, state: str) -> None:
    with db() as con:
        con.execute("UPDATE calls SET email_state = ?, email_at = ? WHERE call_id = ?", (state, time.time(), call_id))


def due_emails(grace_s: int = 180) -> list[str]:
    """Calls still owed an email: an event never arrived, or an earlier send failed."""
    now = time.time()
    with db() as con:
        # A crash in the middle of a send leaves 'sending' behind; put it back after 10 minutes.
        con.execute("UPDATE calls SET email_state = 'pending' WHERE email_state = 'sending' AND email_at < ?",
                    (now - 600,))
        rows = con.execute(
            """SELECT c.call_id FROM calls c LEFT JOIN requests r USING (call_id)
               WHERE c.email_state = 'pending' AND c.email_attempts < ?
                 -- wait 2, 4, 8... minutes between attempts, so a mail outage of a few hours is survived
                 AND (c.email_at IS NULL OR c.email_at < ? - 60 * (1 << c.email_attempts))
                 -- the call ended, or its end was never reported but a request was saved
                 AND (c.ended_at < ? OR (c.ended_at IS NULL AND r.updated_at < ?))""",
            (MAX_ATTEMPTS, now, now - grace_s, now - 1200)).fetchall()
    return [r[0] for r in rows]


def purge(shop_id: str, days: int) -> int:
    with db() as con:
        return con.execute("DELETE FROM calls WHERE shop_id = ? AND created_at < ?",
                           (shop_id, time.time() - days * 86400)).rowcount
