"""SQLite state: brief history, day-over-day snapshots, tracked to-dos, chat audit log, mail decisions, outbox, timers."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS briefs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    local_date TEXT NOT NULL,
    -- 'morning' = the scheduled daily brief (also the diff baseline for the
    -- next day); 'update' = an intraday refresh after inputs changed.
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    markdown TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    degraded TEXT NOT NULL,
    published_ha INTEGER NOT NULL DEFAULT 0,
    posted_matrix INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS briefs_kind_date ON briefs(kind, local_date);

-- Open items the reminder pings track, per source ('todo' = HA to-do lists,
-- plus mail flags, replies and bills), as of each source's last successful
-- poll. first_seen is when the bot first saw the item unless the source
-- gives a real start. A changed due
-- date or start resets the ping state (pushing the date out is the snooze).
CREATE TABLE IF NOT EXISTS todo_seen (
    uid TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    due TEXT,
    first_seen TEXT NOT NULL,
    last_pinged TEXT,
    ping_count INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'todo'
);

-- Chat control audit trail: every command message,
-- what it parsed to, and the reply, which says what was done.
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    sender TEXT NOT NULL,
    message TEXT NOT NULL,
    intent TEXT NOT NULL,
    reply TEXT NOT NULL,
    ok INTEGER NOT NULL
);

-- Mail sorting: the owner's decision per sender domain
-- and mailbox. category = a folder name, or 'Inbox' = leave it, don't ask
-- again. The bot's Exchange rules are rebuilt from this table.
CREATE TABLE IF NOT EXISTS mail_senders (
    mailbox TEXT NOT NULL,
    domain TEXT NOT NULL,
    category TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    unsubscribed_at TEXT,
    unsub_checked INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (mailbox, domain)
);

-- Subject routes: mail from domain whose subject contains
-- `subject` goes to `folder`, ahead of the domain-wide rules ("Pay in 4"
-- from paypal.com -> Bills while its receipts go to Orders).
CREATE TABLE IF NOT EXISTS mail_routes (
    mailbox TEXT NOT NULL,
    domain TEXT NOT NULL,
    subject TEXT NOT NULL,
    folder TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    PRIMARY KEY (mailbox, domain, subject)
);

CREATE TABLE IF NOT EXISTS bot_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Matrix messages that couldn't be sent yet (homeserver restarting), sent
-- in order by outbox.py. txn_id is reused on every retry, so a send that
-- landed but lost its response isn't posted twice.
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL,
    txn_id TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);

-- Bills: the owner's word on a bill or company. key 'paid:<message id>' ->
-- the date they said so; 'mode:<domain>' -> 'autopay' (list, never ping) or
-- 'ignore' (hide). Read-only toward the mailbox, so this is the only state.
CREATE TABLE IF NOT EXISTS bill_marks (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    at TEXT NOT NULL
);

-- Calendar events added from chat. A source for the bot-calendar
-- sync (calsync.py), so the daily reconcile keeps them; cancelled rows stay
-- for the record and are left off the calendar.
CREATE TABLE IF NOT EXISTS chat_events (
    key TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    all_day INTEGER NOT NULL DEFAULT 0,
    location TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    cancelled_at TEXT
);

-- Timers: a to-do added from chat due within reminders.due_soon_hours
-- pings at its due time (timers.TimerWatcher). uid is HA's, filled in the
-- first time it's needed (todo.add_item doesn't return one). interval_min is
-- what "again" reuses. set_at = added or last reset ("set 1 h ago").
-- closed_at: finished (follow-up sent, checked off, or dropped).
CREATE TABLE IF NOT EXISTS timers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity TEXT NOT NULL,
    title TEXT NOT NULL,
    uid TEXT,
    due_at TEXT NOT NULL,
    interval_min INTEGER NOT NULL,
    set_at TEXT NOT NULL,
    fired_at TEXT,
    followed_at TEXT,
    closed_at TEXT
);
"""


class Store:
    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(todo_seen)")}
            if "source" not in cols:
                self._conn.execute("ALTER TABLE todo_seen ADD COLUMN source TEXT NOT NULL DEFAULT 'todo'")
                self._conn.commit()
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(chat_events)")}
            if "lat" not in cols:
                self._conn.execute("ALTER TABLE chat_events ADD COLUMN lat REAL")
                self._conn.execute("ALTER TABLE chat_events ADD COLUMN lon REAL")
                self._conn.commit()
            if "doors_at" not in cols:
                self._conn.execute("ALTER TABLE chat_events ADD COLUMN doors_at TEXT")
                self._conn.execute("ALTER TABLE chat_events ADD COLUMN seated INTEGER NOT NULL DEFAULT 0")
                self._conn.commit()
            if "parking" not in cols:
                self._conn.execute("ALTER TABLE chat_events ADD COLUMN parking TEXT NOT NULL DEFAULT ''")
                self._conn.commit()

    def add_brief(self, *, kind: str, local_date: str, status: str, markdown: str,
                  snapshot: dict[str, Any], degraded: list[str]) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO briefs (created_at, local_date, kind, status, markdown, snapshot, degraded) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (datetime.now(timezone.utc).isoformat(), local_date, kind, status, markdown,
                 json.dumps(snapshot), json.dumps(degraded)),
            )
            return cur.lastrowid

    def mark(self, brief_id: int, *, published_ha: bool | None = None, posted_matrix: bool | None = None) -> None:
        with self._lock, self._conn:
            if published_ha is not None:
                self._conn.execute("UPDATE briefs SET published_ha=? WHERE id=?", (int(published_ha), brief_id))
            if posted_matrix is not None:
                self._conn.execute("UPDATE briefs SET posted_matrix=? WHERE id=?", (int(posted_matrix), brief_id))

    def has_morning_brief(self, local_date: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM briefs WHERE kind='morning' AND local_date=? LIMIT 1", (local_date,)
            ).fetchone()
        return row is not None

    def morning_snapshot(self, *, on: str | None = None, before: str | None = None) -> dict[str, Any] | None:
        query = "SELECT snapshot FROM briefs WHERE kind='morning' AND "
        query += "local_date=?" if on else "local_date<?"
        with self._lock:
            row = self._conn.execute(query + " ORDER BY id DESC LIMIT 1", (on or before,)).fetchone()
        return json.loads(row["snapshot"]) if row else None

    def latest_brief(self) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute("SELECT * FROM briefs ORDER BY id DESC LIMIT 1").fetchone()

    def sync_todos(self, todos: list[tuple], today: str, source: str = "todo") -> None:
        with self._lock, self._conn:
            known = {r["uid"]: (r["due"], r["first_seen"]) for r in
                     self._conn.execute("SELECT uid, due, first_seen FROM todo_seen WHERE source=?", (source,))}
            current = {item[0] for item in todos}
            self._conn.executemany("DELETE FROM todo_seen WHERE uid=?",
                                   [(uid,) for uid in known.keys() - current])
            for uid, title, due, *rest in todos:
                start = rest[0] if rest else None
                if uid not in known:
                    self._conn.execute("INSERT INTO todo_seen (uid, title, due, first_seen, source) "
                                       "VALUES (?, ?, ?, ?, ?)", (uid, title, due, start or today, source))
                elif known[uid][0] != due or (start and known[uid][1] != start):
                    self._conn.execute("UPDATE todo_seen SET title=?, due=?, first_seen=?, last_pinged=NULL, "
                                       "ping_count=0 WHERE uid=?", (title, due, start or known[uid][1], uid))
                else:
                    self._conn.execute("UPDATE todo_seen SET title=? WHERE uid=?", (title, uid))

    def todos(self) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute("SELECT * FROM todo_seen ORDER BY first_seen, title").fetchall()

    def forget_todo(self, uid: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM todo_seen WHERE uid=?", (uid,))

    def mark_pinged(self, uids: list[str], today: str) -> None:
        with self._lock, self._conn:
            self._conn.executemany("UPDATE todo_seen SET last_pinged=?, ping_count=ping_count+1 WHERE uid=?",
                                   [(today, uid) for uid in uids])

    def log_action(self, *, sender: str, message: str, intent: dict, reply: str, ok: bool) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO actions (at, sender, message, intent, reply, ok) VALUES (?, ?, ?, ?, ?, ?)",
                (datetime.now(timezone.utc).isoformat(), sender, message, json.dumps(intent), reply, int(ok)))

    def decide_sender(self, mailbox: str, domain: str, category: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO mail_senders (mailbox, domain, category, decided_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(mailbox, domain) DO UPDATE SET category=excluded.category, "
                "decided_at=excluded.decided_at",
                (mailbox, domain, category, datetime.now(timezone.utc).isoformat()))

    def forget_sender(self, domain: str) -> list[str]:
        with self._lock, self._conn:
            rows = [r["mailbox"] for r in
                    self._conn.execute("SELECT mailbox FROM mail_senders WHERE domain=?", (domain,))]
            self._conn.execute("DELETE FROM mail_senders WHERE domain=?", (domain,))
        return rows

    def mail_senders(self, mailbox: str | None = None) -> list[sqlite3.Row]:
        with self._lock:
            if mailbox:
                return self._conn.execute("SELECT * FROM mail_senders WHERE mailbox=? ORDER BY category, domain",
                                          (mailbox,)).fetchall()
            return self._conn.execute("SELECT * FROM mail_senders ORDER BY mailbox, category, domain").fetchall()

    def add_route(self, mailbox: str, domain: str, subject: str, folder: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO mail_routes (mailbox, domain, subject, folder, decided_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(mailbox, domain, subject) DO UPDATE SET folder=excluded.folder, "
                "decided_at=excluded.decided_at",
                (mailbox, domain, subject, folder, datetime.now(timezone.utc).isoformat()))

    def remove_routes(self, domain: str, subject: str | None = None) -> list[str]:
        where, args = ("domain=? AND subject=?", (domain, subject)) if subject else ("domain=?", (domain,))
        with self._lock, self._conn:
            rows = sorted({r["mailbox"] for r in
                           self._conn.execute(f"SELECT mailbox FROM mail_routes WHERE {where}", args)})
            self._conn.execute(f"DELETE FROM mail_routes WHERE {where}", args)
        return rows

    def mail_routes(self, mailbox: str | None = None) -> list[sqlite3.Row]:
        with self._lock:
            if mailbox:
                return self._conn.execute("SELECT * FROM mail_routes WHERE mailbox=? ORDER BY domain, subject",
                                          (mailbox,)).fetchall()
            return self._conn.execute("SELECT * FROM mail_routes ORDER BY mailbox, domain, subject").fetchall()

    def mark_unsubscribed(self, mailbox: str, domain: str, *, checked: bool = False,
                          at: datetime | None = None) -> None:
        with self._lock, self._conn:
            if checked:
                self._conn.execute("UPDATE mail_senders SET unsub_checked=1 WHERE mailbox=? AND domain=?",
                                   (mailbox, domain))
            else:
                self._conn.execute("UPDATE mail_senders SET unsubscribed_at=?, unsub_checked=0 "
                                   "WHERE mailbox=? AND domain=?",
                                   ((at or datetime.now(timezone.utc)).isoformat(), mailbox, domain))

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM bot_meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def chat_event_save(self, key: str, title: str, start: datetime, end: datetime, all_day: bool, location: str,
                        now: datetime, geo: tuple[float, float] | None = None, doors: datetime | None = None,
                        seated: bool = False, parking: str = "") -> None:
        lat, lon = geo or (None, None)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO chat_events (key, title, start_at, end_at, all_day, location, created_at, updated_at, "
                "lat, lon, doors_at, seated, parking) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE "
                "SET title=excluded.title, start_at=excluded.start_at, end_at=excluded.end_at, "
                "all_day=excluded.all_day, location=excluded.location, updated_at=excluded.updated_at, "
                "lat=excluded.lat, lon=excluded.lon, doors_at=excluded.doors_at, seated=excluded.seated, "
                "parking=excluded.parking",
                (key, title, start.isoformat(), end.isoformat(), int(all_day), location, now.isoformat(),
                 now.isoformat(), lat, lon, doors.isoformat() if doors else None, int(seated), parking))

    def chat_event_cancel(self, key: str, now: datetime) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE chat_events SET cancelled_at=?, updated_at=? WHERE key=?",
                               (now.isoformat(), now.isoformat(), key))

    def chat_events(self, *, cancelled: bool = False) -> list:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM chat_events WHERE cancelled_at IS " + ("NOT NULL" if cancelled else "NULL")
                + " ORDER BY start_at").fetchall()

    def outbox_add(self, room_id: str, txn_id: str, content: dict, expires_at: datetime) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO outbox (room_id, txn_id, content, created_at, expires_at, last_error) "
                "VALUES (?, ?, ?, ?, ?, '')",
                (room_id, txn_id, json.dumps(content), datetime.now(timezone.utc).isoformat(),
                 expires_at.astimezone(timezone.utc).isoformat()),
            )

    def outbox_pending(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM outbox ORDER BY id").fetchall()
        return [{**dict(r), "content": json.loads(r["content"])} for r in rows]

    def outbox_remove(self, row_id: int) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM outbox WHERE id = ?", (row_id,))

    def outbox_failed(self, row_id: int, error: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE outbox SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                               (error[:300], row_id))

    def bill_marks(self) -> dict[str, str]:
        with self._lock:
            return {r["key"]: r["value"] for r in self._conn.execute("SELECT key, value FROM bill_marks")}

    def set_bill_mark(self, key: str, value: str | None) -> None:
        with self._lock, self._conn:
            if value is None:
                self._conn.execute("DELETE FROM bill_marks WHERE key=?", (key,))
            else:
                self._conn.execute("INSERT OR REPLACE INTO bill_marks (key, value, at) VALUES (?, ?, ?)",
                                   (key, value, datetime.now(timezone.utc).isoformat()))


    _TIMER_FIELDS = frozenset({"uid", "due_at", "interval_min", "set_at", "fired_at", "followed_at", "closed_at",
                               "title", "entity"})

    def timer_add(self, *, entity: str, title: str, due_at: datetime, interval_min: int, set_at: datetime) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO timers (entity, title, due_at, interval_min, set_at) VALUES (?, ?, ?, ?, ?)",
                (entity, title, due_at.isoformat(), interval_min, set_at.isoformat()))
        return int(cur.lastrowid)

    def timer_update(self, timer_id: int, **fields: Any) -> None:
        if not fields:
            return
        bad = set(fields) - self._TIMER_FIELDS
        if bad:
            raise ValueError(f"unknown timer fields: {bad}")
        vals = [v.isoformat() if isinstance(v, datetime) else v for v in fields.values()]
        with self._lock, self._conn:
            self._conn.execute(f"UPDATE timers SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
                               (*vals, timer_id))

    def timer(self, timer_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM timers WHERE id=?", (timer_id,)).fetchone()
        return dict(row) if row else None

    def timers(self, *, open_only: bool = False, since: datetime | None = None) -> list[dict]:
        q, args = "SELECT * FROM timers WHERE 1=1", []
        if open_only:
            q += " AND closed_at IS NULL"
        if since is not None:
            q += " AND set_at >= ?"
            args.append(since.isoformat())
        with self._lock:
            return [dict(r) for r in self._conn.execute(q + " ORDER BY id", args)]

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO bot_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value)
            )
