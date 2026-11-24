'Timers: a to-do due soon pings on time, gets one follow-up, and can be re-armed with "again".'
from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import outbox
from . import todos as td
from .config import Config
from .db import Store
from .models import Task

logger = logging.getLogger(__name__)

TICK = 30
UNDO_FOR = timedelta(minutes=30)
READD_WITHIN = timedelta(hours=12)
LATE_NOTE_AFTER = timedelta(minutes=3)
YES_FOR = timedelta(hours=1)


def minute(dt: datetime) -> datetime:
    return dt.replace(second=0, microsecond=0)


def enabled(config: Config) -> bool:
    return bool(getattr(getattr(getattr(config, "reminders", None), "timers", None), "enabled", False))


def is_timer(due, now: datetime, config: Config) -> bool:
    return (enabled(config) and isinstance(due, datetime)
            and now < due <= now + timedelta(hours=config.reminders.due_soon_hours))


def interval_for(due: datetime, now: datetime) -> int:
    m = (due - now).total_seconds() / 60
    return max(1, round(m)) if m < 10 else max(5, int(5 * round(m / 5)))


def span(minutes: int) -> str:
    h, m = divmod(int(minutes), 60)
    if not h:
        return f"{m} min"
    return f"{h} h" + (f" {m} min" if m else "")


def another(minutes: int) -> str:
    if minutes == 60:
        return "another hour"
    if minutes % 60 == 0:
        return f"another {minutes // 60} hours"
    return f"another {span(minutes)}" if minutes > 60 else f"another {minutes} minutes"


def _at(dt: datetime) -> str:
    return f"{dt:%-I:%M %p}"


_PARTICIPLE = {"do": "done", "take": "taken", "run": "run", "write": "written", "put": "put", "set": "set",
               "get": "gotten", "bring": "brought", "buy": "bought", "feed": "fed", "hang": "hung",
               "give": "given", "make": "made", "send": "sent", "pay": "paid", "throw": "thrown",
               "sweep": "swept", "leave": "left", "drive": "driven", "eat": "eaten", "tell": "told",
               "read": "read", "stop": "stopped", "drop": "dropped", "plug": "plugged", "unplug": "unplugged",
               "ship": "shipped", "stir": "stirred", "swap": "swapped", "mop": "mopped", "prep": "prepped",
               "grab": "grabbed", "flip": "flipped", "wipe": "wiped", "hit": "hit", "shut": "shut",
               "cut": "cut", "split": "split", "spin": "spun", "sell": "sold", "find": "found",
               "hold": "held", "lay": "laid", "lend": "lent", "build": "built", "pick": "picked",
               "fill": "filled", "refill": "refilled", "begin": "begun", "freeze": "frozen", "wake": "woken",
               "shake": "shaken", "sew": "sewn", "show": "shown", "mow": "mowed"}
_VERBS = set(_PARTICIPLE) | {
    "move", "switch", "check", "start", "empty", "turn", "call", "water", "clean", "wash", "dry", "fold",
    "unload", "load", "change", "text", "email", "walk", "cook", "preheat", "finish", "file", "order", "book",
    "schedule", "reply", "submit", "return", "charge", "close", "open", "lock", "unlock", "shovel", "vacuum",
    "replace", "cancel", "renew", "print", "sign", "mail", "follow", "look", "watch", "rotate", "defrost",
    "thaw", "add", "remove", "ask", "post", "pack", "unpack", "iron", "dust", "scoop", "brush", "bathe",
    "clear", "rinse", "soak", "bake", "boil", "heat", "reheat", "serve", "drain", "fix", "install", "update",
    "backup", "restart", "reboot", "test", "measure", "trim", "rake", "spray", "toss", "collect", "deliver",
    "deposit", "transfer", "confirm", "review", "practice", "study", "finish", "pull", "push", "flush",
    "plant", "harvest", "sort", "tidy", "organize", "prepare", "pour", "mix", "season", "marinate",
}


def participle(verb: str) -> str | None:
    v = verb.lower()
    if v not in _VERBS:
        return None
    if v in _PARTICIPLE:
        return _PARTICIPLE[v]
    if v.endswith("e"):
        return v + "d"
    if v.endswith("y") and len(v) > 1 and v[-2] not in "aeiou":
        return v[:-1] + "ied"
    return v + "ed"


def _verb(title: str) -> str:
    words = title.split()
    return words[0].lower() if words else ""


def _lower_first(title: str) -> str:
    return title[:1].lower() + title[1:]


def ping_text(row: dict, now: datetime, *, late: bool) -> str:
    title, set_at = row["title"], datetime.fromisoformat(row["set_at"])
    ago = span(max(1, round((now - set_at).total_seconds() / 60)))
    lead = (f"⏰ Time to **{_lower_first(title)}**" if _verb(title) in _VERBS else f"⏰ Reminder: **{title}**")
    note = " (late: I was restarting)" if late else ""
    return (f"{lead} (set {ago} ago){note}. Reply “done”, or “again” for {another(row['interval_min'])}.")


def followup_text(row: dict, minutes: int) -> str:
    title = row["title"]
    done = participle(_verb(title))
    if done:
        return (f"Follow up: **{title}**. There was a reminder set to {_lower_first(title)} {minutes} minutes ago. "
                f"Has that been {done}?")
    return (f"Follow up: **{title}**. There was a reminder for {_lower_first(title)} {minutes} minutes ago. "
            "Has that been done?")


def _due(row: dict) -> datetime:
    return datetime.fromisoformat(row["due_at"])


def row_matches(row: dict, task: Task) -> bool:
    if task.source != row["entity"]:
        return False
    if row["uid"]:
        return task.uid == row["uid"]
    return (task.title.strip().lower() == row["title"].strip().lower() and task.due_at is not None
            and abs(task.due_at - _due(row)) < timedelta(minutes=1))


def find_task(row: dict, tasks: list[Task]) -> Task | None:
    for t in tasks:
        if row_matches(row, t):
            if row["uid"] and (t.due_at is None or abs(t.due_at - _due(row)) >= timedelta(minutes=1)):
                return None
            return t
    return None


def claims(store: Store, task: Task, now: datetime) -> bool:
    return any(row_matches(r, task) for r in store.timers(since=now - timedelta(days=1)))


def close_for(store: Store, task: Task, now: datetime) -> None:
    for r in store.timers(since=now - READD_WITHIN):
        if row_matches(r, task):
            store.timer_update(r["id"], uid=task.uid, closed_at=r["closed_at"] or now)


def _strip_again(title: str) -> str:
    return re.sub(r"\s+(?:again|another time|once more)$", "", title.strip(), flags=re.I)


def readd_target(store: Store, title: str, now: datetime) -> dict | None:
    want = td._tokens(_strip_again(title)) - {"again", "another"}
    if not want:
        return None
    hits = [r for r in store.timers(since=now - READD_WITHIN)
            if td._tokens(r["title"]) - {"again", "another"} == want]
    return hits[-1] if hits else None


def last_ping(store: Store, now: datetime, kinds=("timer", "followup")) -> dict | None:
    last = json.loads(store.get_meta(td.LAST_PING_KEY) or "null")
    if (not last or last.get("kind") not in kinds or not last.get("timer")
            or now - datetime.fromisoformat(last["at"]) > td.BARE_DONE_FOR):
        return None
    return last


class TimerWatcher(threading.Thread):
    def __init__(self, config: Config, store: Store, ha, *, send=None):
        super().__init__(name="timers", daemon=True)
        self.config, self.store, self.ha = config, store, ha
        self.send = send or (lambda text: outbox.say(config.matrix, store, text, ttl=timedelta(hours=1)))
        self._halt = threading.Event()

    def run(self) -> None:
        while not self._halt.wait(TICK):
            try:
                self.tick(datetime.now(self.config.tz))
            except Exception:
                logger.exception("timer check failed")

    def stop(self) -> None:
        self._halt.set()

    def tick(self, now: datetime) -> None:
        cfg = self.config.reminders.timers
        cache: dict[str, list[Task] | None] = {}

        def open_tasks() -> list[Task] | None:
            if "t" not in cache:
                try:
                    cache["t"] = self.ha.tasks()
                except Exception as exc:
                    logger.warning("timers: HA to-dos unavailable: %s", type(exc).__name__)
                    cache["t"] = None
            return cache["t"]

        for row in self.store.timers(open_only=True):
            if row["fired_at"] is None:
                due = _due(row)
                if due > now:
                    continue
                if now - due > timedelta(minutes=cfg.late_grace_minutes):
                    self.store.timer_update(row["id"], closed_at=now)
                    logger.info("timer too late to fire: %s (due %s)", row["title"], row["due_at"])
                    continue
                tasks = open_tasks()
                uid = row["uid"] or ""
                if tasks is not None:
                    task = find_task(row, tasks)
                    if task is None:
                        self.store.timer_update(row["id"], closed_at=now)
                        logger.info("timer dropped (checked off or moved on the phone): %s", row["title"])
                        continue
                    uid = task.uid
                self.send(ping_text(row, now, late=now - due > LATE_NOTE_AFTER))
                self.store.timer_update(row["id"], fired_at=now, uid=uid or None)
                self._last(row, uid, now, "timer")
                logger.info("timer ping: %s", row["title"])
            elif row["followed_at"] is None:
                if cfg.renag_minutes <= 0:
                    self.store.timer_update(row["id"], closed_at=now)
                    continue
                if now < datetime.fromisoformat(row["fired_at"]) + timedelta(minutes=cfg.renag_minutes):
                    continue
                tasks = open_tasks()
                task = find_task(row, tasks) if tasks is not None else None
                if task is None:
                    self.store.timer_update(row["id"], followed_at=now, closed_at=now)
                    logger.info("timer follow-up skipped: %s (%s)", row["title"],
                                "HA unreachable" if tasks is None else "done")
                    continue
                self.send(followup_text(row, cfg.renag_minutes))
                self.store.timer_update(row["id"], uid=task.uid, followed_at=now, closed_at=now)
                self._last(row, task.uid, now, "followup")
                logger.info("timer follow-up: %s", row["title"])
            else:
                self.store.timer_update(row["id"], closed_at=now)

    def _last(self, row: dict, uid: str, now: datetime, kind: str) -> None:
        self.store.set_meta(td.LAST_PING_KEY, json.dumps({"uid": uid, "entity": row["entity"], "title": row["title"],
                                                          "at": now.isoformat(), "timer": row["id"], "kind": kind}))


_N = r"(?:\d+(?:\.\d+)?|an?|one|two|three|half an?|an? half)"
_UNIT = r"(?:minutes?|mins?|m|hours?|hrs?|h)"
_AMT = rf"(?P<n>{_N})?\s*(?P<unit>{_UNIT})?(?P<half>\s+and\s+a\s+half)?"
_AGAIN = re.compile(
    rf"^(?:(?:ok|okay|alright|yes|yep|yeah)[, ]+)?(?:(?:remind me|ping me|do it|set it|start it|run it)\s+)?"
    rf"(?:again|reset(?: it| the timer)?|restart(?: it| the timer)?|snooze(?: it)?|another)"
    rf"(?:\s+(?:in|for)?\s*{_AMT})?$")
_NAMED = [
    re.compile(rf"^(?:reset|restart|snooze|push)\s+(?:the\s+|my\s+)?(?P<what>.+?)(?:\s+timer)?"
               rf"(?:\s+(?:again|another|by|for|in)\s*{_AMT})?$"),
    re.compile(rf"^(?:the\s+)?(?P<what>.+?)(?:\s+timer)?\s+again(?:\s+in\s+{_AMT})?$"),
]
_YES = {"yes", "y", "yep", "yeah", "yup", "it has", "sure did", "did it", "yes it has"}


def parse_amount(m: re.Match) -> int | None:
    n, unit = m.groupdict().get("n"), (m.groupdict().get("unit") or "").lower()
    if not n and not unit:
        return None
    val = td_num(n) if n else 1.0
    if m.groupdict().get("half"):
        val += 0.5
    if unit.startswith("h"):
        return max(1, round(val * 60))
    return max(1, round(val))


def td_num(n: str) -> float:
    from .when import _num
    return _num(n.lower())


@dataclass
class Reset:
    at: datetime
    before: dict
    uid: str | None
    entity: str
    reopened: bool
    added: bool


class TimerChat:
    def __init__(self, config: Config, store: Store, todos, actor):
        self.config, self.store, self.todos, self.actor = config, store, todos, actor
        self.ha = todos.ha
        self.last_reset: Reset | None = None

    def active(self, now: datetime) -> bool:
        return bool(last_ping(self.store, now) or self.store.timers(since=now - READD_WITHIN))

    def handle(self, text: str, now: datetime) -> tuple[str, str, list[dict]] | None:
        if not enabled(self.config):
            return None
        t = re.sub(r"[.!]+$", "", text.strip().lower())
        if (td._UNDO.match(t) and self.last_reset and now - self.last_reset.at < UNDO_FOR
                and (self.todos.last is None or self.todos.last.at <= self.last_reset.at)):
            return self.undo(), "timer-undo", []
        if not self.active(now) or len(td.clauses(text)) > 1:
            return None
        step = self.parse(text, now, self.ha.tasks)
        if step is not None:
            kind = step[0]
            if kind == "again":
                return self.reset(step[1], step[2], now), "timer-reset", []
            if kind == "task":
                return self.todos.complete(step[1], now), "timer-yes", []
            return step[1], "timer-yes", []
        if t.startswith(("remind me", "add ", "set a ", "set up")):
            return None
        for rx in _NAMED:
            m = rx.match(t)
            if not m:
                continue
            found = self.named(m["what"], now)
            if not found:
                continue
            amount = parse_amount(m)
            if len(found) > 1:
                lines = "\n".join(f"{n}. {r['title']}" for n, r in enumerate(found[:5], 1))
                return f"Which timer?\n{lines}", "timer-which", found[:5]
            return self.reset(found[0], amount or found[0]["interval_min"], now), "timer-reset", []
        return None

    def parse(self, text: str, now: datetime, tasks) -> tuple | None:
        if not enabled(self.config):
            return None
        t = re.sub(r"[.!,]+$", "", text.strip().lower())
        if t in _YES:
            last = last_ping(self.store, now, kinds=("followup",))
            if not last or now - datetime.fromisoformat(last["at"]) > YES_FOR:
                return None
            got = self.todos._bare_task(now, tasks)
            if got is None:
                return None
            return (got[0], got[1], text) if got[0] == "task" else got
        m = _AGAIN.match(t)
        if m:
            last = last_ping(self.store, now)
            row = self.store.timer(last["timer"]) if last else None
            if row is not None:
                return "again", row, parse_amount(m) or row["interval_min"]
        return None

    def named(self, what: str, now: datetime) -> list[dict]:
        latest: dict[str, dict] = {}
        for r in self.store.timers(since=now - READD_WITHIN):
            latest[r["title"].lower()] = r
        rows = list(latest.values())
        fake = [Task(uid=str(r["id"]), title=r["title"], source=r["entity"]) for r in rows]
        ids = {t.uid for t in td.match(what, "", fake)}
        return [r for r in rows if str(r["id"]) in ids]

    def reset(self, row: dict, minutes: int, now: datetime, *, verb: str = "Reset",
              tasks: list[Task] | None = None) -> str:
        due = minute(now + timedelta(minutes=minutes))
        entity, title = row["entity"], row["title"]
        if tasks is None:
            tasks = self.ha.tasks()
        task = next((t for t in tasks if row_matches(row, t)), None)
        uid, reopened, added = (task.uid if task else row["uid"]), False, False
        if task is not None:
            self.actor.run(f"move {title} to {due}", lambda: self.ha.set_todo_due(entity, task.uid, due))
        elif row["uid"]:
            try:
                self.actor.run(f"reopen {title}", lambda: self.ha.set_todo_status(entity, row["uid"], "needs_action"))
                self.actor.run(f"move {title} to {due}", lambda: self.ha.set_todo_due(entity, row["uid"], due))
                reopened = True
            except Exception as exc:
                logger.warning("reopen %s failed (%s), adding it again", title, type(exc).__name__)
                self.actor.run(f"add to-do {title!r} due {due}", lambda: self.ha.add_todo(entity, title, due))
                uid, added = None, True
        else:
            self.actor.run(f"add to-do {title!r} due {due}", lambda: self.ha.add_todo(entity, title, due))
            added = True
        if not self.actor.dry_run:
            self.store.timer_update(row["id"], uid=uid, due_at=due, interval_min=minutes, set_at=now,
                                    fired_at=None, followed_at=None, closed_at=None)
            self.last_reset = Reset(now, row, uid, entity, reopened, added)
        prefix = "[dry run] " if self.actor.dry_run else ""
        if verb == "again":
            return f"{prefix}⏲️ Set again: I'll ping you at {_at(due)}."
        return f"{prefix}⏲️ {verb} **{title}**: I'll ping you at {_at(due)}."

    def undo(self) -> str:
        r, self.last_reset = self.last_reset, None
        b = r.before
        if r.added:
            return f"I added **{b['title']}** as a new to-do, so there's nothing to put back; check it off if you don't need it."
        old_due = _due(b)
        if r.reopened:
            self.actor.run(f"check off {b['title']}", lambda: self.ha.set_todo_status(r.entity, r.uid, "completed"))
        self.actor.run(f"move {b['title']} back to {old_due}", lambda: self.ha.set_todo_due(r.entity, r.uid, old_due))
        self.store.timer_update(b["id"], **{k: b[k] for k in ("uid", "due_at", "interval_min", "set_at", "fired_at",
                                                               "followed_at", "closed_at")})
        if r.reopened:
            return f"Put **{b['title']}** back: checked off, no timer."
        return f"Put **{b['title']}** back to {_at(old_due)}."
