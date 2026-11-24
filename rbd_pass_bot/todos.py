"""To-dos beyond the brief: a heads-up before a timed to-do is due, and checking items off from chat."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from . import matrix, timers
from .collectors import classify
from .config import Config
from .db import Store
from .models import Task
from .when import start_of, strip_when

logger = logging.getLogger(__name__)

PINGED_KEY = "due_soon_pinged"
EVENING_KEY = "evening_pinged"
LAST_PING_KEY = "last_due_ping"
BARE_DONE_FOR = timedelta(hours=4)
UNDO_FOR = timedelta(minutes=30)


def _key(t: Task) -> str:
    return f"{t.uid}|{t.due_at.isoformat()}"


def due_soon(tasks: list[Task], now: datetime, store: Store, config: Config) -> list[Task]:
    window = timedelta(hours=config.reminders.due_soon_hours)
    pinged = json.loads(store.get_meta(PINGED_KEY) or "{}")
    return [t for t in tasks
            if t.due_at is not None and now < t.due_at <= now + window and _key(t) not in pinged
            and classify(t.title, config.person_prefixes)[1] not in config.reminders.skip_people
            and not timers.claims(store, t, now)]


def send_due_soon(config: Config, store: Store, tasks: list[Task], now: datetime) -> None:
    if not (config.reminders.enabled and config.matrix.enabled):
        return
    for t in due_soon(tasks, now, store, config):
        matrix.send(config.matrix, f"⏰ **{t.title}** is due at {t.due_at:%-I:%M %p}. "
                                   "Reply “done” once it's finished.")
        pinged = json.loads(store.get_meta(PINGED_KEY) or "{}")
        pinged[_key(t)] = now.isoformat()
        keep = now - timedelta(days=30)
        store.set_meta(PINGED_KEY, json.dumps({k: v for k, v in pinged.items() if datetime.fromisoformat(v) > keep}))
        store.set_meta(LAST_PING_KEY, json.dumps({"uid": t.uid, "entity": t.source, "title": t.title,
                                                  "at": now.isoformat()}))
        logger.info("due-soon ping: %s", t.title)


def evening_due(tasks: list[Task], now: datetime, store: Store, config: Config) -> tuple[list[Task], list[Task]]:
    if now.time() < config.reminders.evening_ping_at:
        return [], []
    today = now.date()
    pinged = json.loads(store.get_meta(EVENING_KEY) or "{}")
    mine = [t for t in tasks
            if t.due is not None and t.due_at is None and t.due <= today
            and f"{t.uid}|{today}" not in pinged
            and classify(t.title, config.person_prefixes)[1] not in config.reminders.skip_people]
    return [t for t in mine if t.due == today], sorted((t for t in mine if t.due < today), key=lambda t: t.due)


def evening_text(due_today: list[Task], overdue: list[Task], now: datetime) -> str:
    def was(t: Task) -> str:
        days = (now.date() - t.due).days
        return "yesterday" if days == 1 else t.due.strftime("%a %b %-d") if days < 7 else f"{days} days ago"
    if len(due_today) + len(overdue) == 1:
        if due_today:
            return (f"🌙 **{due_today[0].title}** is still open for today. Reply “done” once it's finished; "
                    "if it's still open tomorrow I'll mark it urgent.")
        return f"🔺 **{overdue[0].title}** is overdue (was due {was(overdue[0])}). Reply “done” once it's finished."
    lines = []
    if overdue:
        lines += ["🔺 **Overdue:**"] + [f"- {t.title} (was due {was(t)})" for t in overdue]
    if due_today:
        lines += ["🌙 **Still open for today:**"] + [f"- {t.title}" for t in due_today]
    return "\n".join(lines + ["Tell me which are done (“finished the cat box”); anything left rolls over as urgent."])


def send_evening(config: Config, store: Store, tasks: list[Task], now: datetime) -> None:
    if not (config.reminders.enabled and config.matrix.enabled):
        return
    due_today, overdue = evening_due(tasks, now, store, config)
    if not (due_today or overdue):
        return
    matrix.send(config.matrix, evening_text(due_today, overdue, now))
    pinged = json.loads(store.get_meta(EVENING_KEY) or "{}")
    for t in due_today + overdue:
        pinged[f"{t.uid}|{now.date()}"] = now.isoformat()
    keep = now - timedelta(days=30)
    store.set_meta(EVENING_KEY, json.dumps({k: v for k, v in pinged.items() if datetime.fromisoformat(v) > keep}))
    if len(due_today) + len(overdue) == 1:
        t = (due_today + overdue)[0]
        store.set_meta(LAST_PING_KEY, json.dumps({"uid": t.uid, "entity": t.source, "title": t.title,
                                                  "at": now.isoformat()}))
    logger.info("evening nudge: %d today, %d overdue", len(due_today), len(overdue))


_VERBS = (r"finished|done with|completed|did|submitted|made|paid|called|picked up|got|took care of|"
          r"handled|sent|checked off|check off|mark")
_DONE = re.compile(rf"^(?:(?:ok|okay|so|alright)[, ]+)?(?:i(?:'ve| have)?\s+)?(?:just\s+|already\s+|finally\s+)*"
                   rf"(?P<verb>{_VERBS})\s+(?P<what>.+?)(?:\s+(?:as\s+)?(?:done|complete|completed|off))?$")
_IS_DONE = re.compile(r"^(?P<what>.+?)\s+(?:is|are)\s+(?:done|finished|complete|paid|submitted|handled)$")
_BARE = re.compile(r"^(?:done|finished|did it|all done|got it|got it done|that's done|it's done|completed)$")
_UNDO = re.compile(r"^(?:undo|undo that|oops|reopen it|wait,? not done)$")
_STOP = {"my", "the", "a", "an", "for", "this", "that", "these", "those", "week", "weeks", "weekly", "today",
         "tonight", "it", "all", "of", "with", "to", "on", "up", "i", "me", "our", "we", "already", "just",
         "now", "yet", "last", "and", "is", "are", "was", "be", "done", "em"}
_VERB_STEM = {"paid": "pay", "called": "call", "submitted": "submit", "picked": "pick", "finished": "finish",
              "sent": "send", "made": "make", "got": "get"}


def _tokens(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z0-9']+", text.lower()):
        w = re.sub(r"'em$", "", w).replace("'s", "").replace("'", "")
        w = _VERB_STEM.get(w, w)
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if w and w not in _STOP:
            out.add(w)
    return out


_IRREGULAR = {"ran": "run", "swept": "sweep", "threw": "throw", "fed": "feed", "took": "take", "bought": "buy",
              "hung": "hang", "wrote": "write", "brought": "bring", "put": "put", "set": "set", "made": "make",
              "got": "get", "paid": "pay", "sent": "send", "did": "do", "done": "do", "gave": "give",
              "went": "go", "drove": "drive", "ate": "eat", "run": "run", "taken": "take", "given": "give",
              "shoveled": "shovel", "mowed": "mow", "dropped": "drop"}
_PAST_WORD = r"(?:[a-z]{2,}ed|" + "|".join(sorted(_IRREGULAR, key=len, reverse=True)) + r")"
_PAST = re.compile(rf"^(?:(?:ok|okay|so|alright)[, ]+)?(?:(?:i|we)(?:'ve| have)?\s+)?(?:just\s+|already\s+|finally\s+)*"
                   rf"(?P<verb>{_PAST_WORD})(?:\s+(?:out|up|off|away|over))?\s+(?P<what>.+?)"
                   rf"(?:\s+(?:already|now|finally|today))?$")
_PASSIVE = re.compile(rf"^(?:the |my |our )?(?P<what>.+?)\s*(?:\s(?:is|are|was|were|has been|have been|got)|'s been)\s+"
                      rf"(?:all\s+|finally\s+|already\s+)?(?P<verb>{_PAST_WORD})(?:\s+(?:out|up|off|away|over))?"
                      rf"(?:\s+(?:already|now|finally))?$")
_CLOSE = re.compile(r"^(?:please\s+)?(?:close|clear|complete|dismiss|cross off|tick off|finish)\s+(?:out\s+)?"
                    r"(?:the |my |that |this )?(?:(?P<kw>" + r"rem[ie]?n?d(?:er|ed|re|r|e)s?" + r"|to-?do|task|item)\s+)?"
                    r"(?:(?:that|to|about|for|saying)\s+)?(?P<what>.+?)(?:\s+(?:as )?(?:done|complete|completed|off))?$")
_NEEDS = re.compile(r"\b(?:needs|need|has|have|is going)\s+to\s+be\b|\bneeds\b|\bto be\b")


def past_stems(word: str) -> set[str]:
    w = word.lower()
    if w in _IRREGULAR:
        return {_IRREGULAR[w], w}
    out = {w}
    if w.endswith("ied"):
        out.add(w[:-3] + "y")
    if w.endswith("ed"):
        out |= {w[:-2], w[:-1]}
        if len(w) > 4 and w[-3] == w[-4]:
            out.add(w[:-3])
    return out


def _near(a: str, b: str) -> bool:
    if a == b or min(len(a), len(b)) < 5 or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def overlap(want: set[str], have: set[str]) -> float:
    exact = want & have
    near = sum(1 for w in want - exact if any(_near(w, h) for h in have - exact))
    return len(exact) + 0.5 * near


def match_past(what: str, verb: str, tasks: list[Task]) -> list[Task]:
    stems = past_stems(verb)
    out = []
    want = _tokens(what)
    for t in match(what, "", tasks):
        have = _tokens(t.title)
        if stems & have or len(want & have) >= 2:
            out.append(t)
    if len(out) > 1:
        best = max(overlap(want, _tokens(t.title)) for t in out)
        out = [t for t in out if overlap(want, _tokens(t.title)) == best]
    return out


def match(what: str, verb: str, tasks: list[Task]) -> list[Task]:
    want = _tokens(what)
    if not want:
        return []
    verb_tok = _tokens(verb)
    scored = []
    for t in tasks:
        have = _tokens(t.title)
        hits = overlap(want, have)
        if hits:
            scored.append((hits + 0.5 * len(verb_tok & have), t))
    if not scored:
        return []
    best = max(s for s, _ in scored)
    return [t for s, t in scored if s == best]


@dataclass
class Done:
    task: Task
    at: datetime


_LEAD = r"^(?:(?:please|hey|ok|can you|could you|would you|will you)\s+)*"
_REMINDER = r"rem[ie]?n?d(?:er|ed|re|r|e)s?|remin[ie]?r|remine?der"
_ADD_FORMS = [
    re.compile(_LEAD + r"(?:add|create|make|set|put|set up)(?: me)? (?:a |an )?(?:new )?(?:" + _REMINDER + r"|to-?do|task)"
               r"(?: item)?(?:\s*:\s*|\s+(?:to |for |that |about )?)(?P<what>.+)$", re.IGNORECASE),
    re.compile(_LEAD + r"(?:add|put|stick) (?P<what>.+?) (?:to|on|onto) (?:my |the |our )?"
               r"(?:to-?do|todo|reminders?|tasks?)(?: list)?(?P<rest>.*)$", re.IGNORECASE),
    re.compile(_LEAD + r"rem[ei]nd me (?:to |about |that )?(?P<what>.+)$", re.IGNORECASE),
    re.compile(r"^(?:new )?(?:" + _REMINDER + r"|to-?do|task)\s*:\s*(?P<what>.+)$", re.IGNORECASE),
]
_AGAIN_END = re.compile(r"(?:^|\s+)(?:again|another time|once more)$", re.I)


def parse_add(text: str, now: datetime) -> tuple[str, datetime | date | None] | None:
    t = re.sub(r"[\s.!?]+$", "", text.strip())
    for form in _ADD_FORMS:
        m = form.match(t)
        if m:
            break
    else:
        return None
    raw = _AGAIN_END.sub("", (m["what"] + (m.groupdict().get("rest") or "")).strip())
    parsed = strip_when(raw, now)
    if parsed is None:
        return None
    what, when = parsed
    what = re.sub(r"^(?:to|that|about)\s+", "", what, flags=re.I).strip(" ,:;-")
    what = _AGAIN_END.sub("", what)
    if not what:
        return None
    return what[0].upper() + what[1:], start_of(when, now)


def config_time(t: time) -> str:
    return datetime.combine(date.today(), t).strftime("%-I:%M %p").replace(":00 ", " ")


def _when(due: datetime | date, now: datetime) -> str:
    d = due.date() if isinstance(due, datetime) else due
    days = (d - now.date()).days
    label = "today" if days == 0 else "tomorrow" if days == 1 else d.strftime("%a %b %-d")
    return f"{label} {due:%-I:%M %p}" if isinstance(due, datetime) else label


_SPLIT_RX: list[re.Pattern] = []


def _split_rx() -> re.Pattern:
    if not _SPLIT_RX:
        verb = (r"(?:remind|add|put|set|start|started|yes|yep|yeah|i|we|it|also|then|and|"
                rf"{_PAST_WORD}|" + "|".join(sorted(timers._VERBS, key=len, reverse=True)) + r")\b")
        _SPLIT_RX.append(re.compile(rf"(?:[.!?;]+\s+|\s*;\s*|\n+|,?\s+and then\s+|,\s*then\s+|,\s*(?={verb}))", re.I))
    return _SPLIT_RX[0]


def clauses(text: str) -> list[str]:
    return [p.strip(" ,.;!") for p in _split_rx().split(text.strip()) if p and p.strip(" ,.;!")]


class Todos:
    def __init__(self, config: Config, store: Store, ha, actor):
        self.config = config
        self.store = store
        self.ha = ha
        self.actor = actor
        self.last: Done | None = None
        self.timers = timers.TimerChat(config, store, self, actor)

    def handle(self, text: str, now: datetime) -> tuple[str, list[Task]] | None:
        added = parse_add(text, now)
        if added is not None:
            return self.add(*added, now), []
        cache: dict[str, list[Task]] = {}

        def tasks() -> list[Task]:
            if "t" not in cache:
                cache["t"] = self.ha.tasks()
            return cache["t"]
        pieces = clauses(text)
        if len(pieces) > 1 and any(parse_add(p, now) is not None for p in pieces[1:]):
            return self._clauses(text, now, tasks)
        got = self._checkoff(text, now, tasks)
        if got is None:
            return self._clauses(text, now, tasks)
        kind, val = got
        if kind == "task":
            return self.complete(val, now), []
        if kind == "choices":
            lines = "\n".join(f"{n}. {f.title}" for n, f in enumerate(val[:5], 1))
            return f"Which one?\n{lines}", val[:5]
        return val, []

    def _checkoff(self, text: str, now: datetime, tasks) -> tuple[str, object] | None:
        t = re.sub(r"[.!]+$", "", text.strip().lower())
        if t.endswith("?") or re.match(r"^(?:did|have|has|do|is|are)\s+(?:i|we|you)\b", t):
            return None
        if _UNDO.match(t) and self.last and now - self.last.at < UNDO_FOR:
            task, self.last = self.last.task, None
            self.actor.run(f"reopen {task.title}", lambda: self.ha.set_todo_status(task.source, task.uid, "needs_action"))
            return "reply", f"Reopened **{task.title}**."
        if _BARE.match(t):
            return self._bare_task(now, tasks)
        m = _DONE.match(t) or _IS_DONE.match(t)
        if not m:
            return self._past(t, tasks)
        found = match(m.group("what"), m.groupdict().get("verb") or "", tasks())
        if not found:
            if (m.groupdict().get("verb") or "") in ("check off", "checked off", "mark"):
                return "reply", f"I don't see an open to-do like “{m.group('what')}”."
            return None
        return ("choices", found) if len(found) > 1 else ("task", found[0])

    def _past(self, t: str, tasks) -> tuple[str, object] | None:
        m = _CLOSE.match(t)
        if m:
            what = _NEEDS.sub(" ", m["what"])
            words = [w for w in re.findall(r"[a-z0-9']+", what) if len(w) > 3]
            verb = next((w for w in words if w.endswith("ed") or w in _IRREGULAR), "")
            found = match_past(what, verb, tasks()) if verb else match(what, "", tasks())
            if not found:
                kw = m["kw"] or re.search(r"\b(?:reminder|to-?do|task)\b", m["what"])
                return ("reply", f"I don't see an open to-do like “{m['what']}”.") if kw else None
        else:
            m = _PAST.match(t) or _PASSIVE.match(t)
            if not m:
                return None
            found = match_past(m["what"], m["verb"], tasks())
            if not found:
                return None
        return ("choices", found) if len(found) > 1 else ("task", found[0])

    def _bare_task(self, now: datetime, tasks) -> tuple[str, object] | None:
        last = json.loads(self.store.get_meta(LAST_PING_KEY) or "null")
        if not last or now - datetime.fromisoformat(last["at"]) > BARE_DONE_FOR:
            return None
        task = next((x for x in tasks() if x.uid == last["uid"]), None) if last["uid"] else \
            next((x for x in tasks() if x.source == last["entity"] and x.title == last["title"]), None)
        if task is None:
            return "reply", f"**{last['title']}** is already checked off."
        return "task", task

    def _bare_done(self, now: datetime) -> tuple[str, list[Task]] | None:
        got = self._bare_task(now, self.ha.tasks)
        if got is None:
            return None
        return (self.complete(got[1], now) if got[0] == "task" else got[1]), []

    def _clauses(self, text: str, now: datetime, tasks) -> tuple[str, list[Task]] | None:
        pieces = clauses(text)
        if len(pieces) < 2:
            return None
        plan: list[tuple] = []
        for p in pieces:
            added = parse_add(p, now)
            if added is not None:
                plan.append(("add", *added))
                continue
            chat = self.timers.parse(p, now, tasks)
            if chat is not None:
                plan.append(chat)
                continue
            got = self._checkoff(p, now, tasks)
            if got is not None:
                plan.append((got[0], got[1], p))
        if not plan:
            return None
        resets = []
        for step in plan:
            if step[0] == "add" and timers.is_timer(step[2], now, self.config):
                resets.append(timers.readd_target(self.store, step[1], now))
            elif step[0] == "again":
                resets.append(step[1])
        out, choices = [], []
        for step in plan:
            kind = step[0]
            if kind == "task":
                task = step[1]
                if any(r is not None and timers.row_matches(r, task) for r in resets):
                    out.append(f"✅ **{task.title}**: done.")
                else:
                    out.append(self.complete(task, now).split(" (Say")[0])
            elif kind == "choices":
                out.append(f"“{step[2]}” matches more than one to-do: "
                           + ", ".join(f"**{t.title}**" for t in step[1][:3]) + ". Say which.")
            elif kind == "reply":
                out.append(step[1])
            elif kind == "add":
                out.append(self.add(step[1], step[2], now, tasks=tasks()))
            elif kind == "again":
                out.append(self.timers.reset(step[1], step[2], now, verb="again", tasks=tasks()))
        return " ".join(out) if len(out) <= 2 else "\n".join(out), choices

    def add(self, title: str, due: datetime | date | None, now: datetime, *, tasks: list[Task] | None = None) -> str:
        lists = self.config.home_assistant.todo_lists
        if not lists:
            return "No to-do list is set up for me to add to (home_assistant.todo_lists)."
        prefix = "[dry run] " if self.actor.dry_run else ""
        timer = timers.is_timer(due, now, self.config)
        if timer:
            due = timers.minute(due)
            row = timers.readd_target(self.store, title, now)
            if row is not None:
                return self.timers.reset(row, timers.interval_for(due, now), now, verb="again", tasks=tasks)
        self.actor.run(f"add to-do {title!r} due {due}", lambda: self.ha.add_todo(lists[0], title, due))
        when = f" (due {_when(due, now)})" if due else ""
        if timer:
            if not self.actor.dry_run:
                self.store.timer_add(entity=lists[0], title=title, due_at=due,
                                     interval_min=timers.interval_for(due, now), set_at=now)
            heads_up = f" ⏲️ I'll ping you at {due:%-I:%M %p}."
        elif isinstance(due, datetime):
            heads_up = " I'll ping you about it beforehand." if due - now > timedelta(hours=1) else ""
        elif due is not None:
            heads_up = f" If it's still open at {config_time(self.config.reminders.evening_ping_at)} that day, I'll nudge you."
        else:
            heads_up = ""
        return f"{prefix}📝 Added to your to-dos: **{title}**{when}.{heads_up}"

    def complete(self, task: Task, now: datetime) -> str:
        self.actor.run(f"check off {task.title}", lambda: self.ha.set_todo_status(task.source, task.uid))
        self.last = Done(task, now)
        if not self.actor.dry_run:
            timers.close_for(self.store, task, now)
        prefix = "[dry run] " if self.actor.dry_run else ""
        return f"{prefix}✅ Checked off **{task.title}**. (Say “undo” if that was wrong.)"
