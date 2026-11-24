'"Needs you": one ranked list of everything waiting on you, gathered from what\'s already tracked, by fixed rules.'
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from . import heads
from .collectors import classify

logger = logging.getLogger(__name__)

LAST = "needs_last"
SENT = "needs_ping_date"
TIERS = {1: "Now", 2: "Soon", 3: "When you can"}
DONE_FOR = timedelta(hours=24)


@dataclass
class Need:
    tier: int
    kind: str
    key: str
    title: str
    detail: str
    order: str
    answer: str = ""


def _short(d: date) -> str:
    return d.strftime("%a %b %-d")


def gather(config, store, now: datetime, *, pending=None) -> list[Need]:
    today = now.date()
    rem = config.reminders
    out: list[Need] = []
    for r in store.todos():
        src, uid, title = r["source"], r["uid"], r["title"]
        _, person, _ = classify(title, config.person_prefixes)
        if person in rem.skip_people:
            continue
        seen = date.fromisoformat(r["first_seen"])
        age = (today - seen).days
        due = date.fromisoformat(r["due"]) if r["due"] else None
        n = None
        if src == "todo":
            if due and due < today:
                n = Need(1, "todo", uid, title, f"overdue since {_short(due)}", due.isoformat(), "done")
            elif not due and age >= rem.stale_after_days:
                n = Need(3, "todo", uid, title, f"open {age}d", seen.isoformat(), "done")
        elif src == "bill":
            if not (due and due >= today) and age >= config.email.bills.ping_after_days:
                n = Need(1, "bill", uid, title, f"no payment seen {age}d", seen.isoformat(), "done = paid")
        elif src == "outlook-reply":
            if age >= rem.stale_after_days:
                n = Need(2, "reply", uid, title, f"{age}d", seen.isoformat(), "reply in Outlook")
        elif src == "outlook-flag":
            if due and due < today:
                n = Need(2, "flag", uid, title, f"was due {_short(due)}", due.isoformat(), "complete the flag in Outlook")
            elif not due and age >= rem.stale_after_days:
                n = Need(2, "flag", uid, title, f"flagged {age}d", seen.isoformat(), "complete the flag in Outlook")
        elif src == "outlook-waiting":
            if age >= config.email.waiting.waiting_days:
                n = Need(3, "waiting", uid, title, f"no reply {age}d", seen.isoformat(), "done = drop · “follow up with …”")
        if n:
            out.append(n)

    for key, v in heads.load(store).items():
        day = date.fromisoformat(v["day"])
        if v["done"] or day < today:
            continue
        ahead = (day - today).days
        first = v["name"].split()[0] if v["name"] else ""
        hint = v.get("hint") or ""
        out.append(Need(2 if ahead <= config.heads_up.remind_before_days else 3, "occasion", f"heads:{key}",
                        f"{v.get('icon') or '🎁'} {v['title']}" if hint else f"🎁 {v['title']}",
                        f"{_short(day)} (in {ahead} day{'s' if ahead != 1 else ''})", day.isoformat(),
                        hint or f"“card for {first}” · done"))

    if pending is not None and pending.expires > now:
        out.append(Need(1, "question", "question", "I asked you something and I'm waiting for an answer",
                        f"until {pending.expires:%-I:%M %p}", today.isoformat(), "answer it, or say “cancel”"))

    return sorted(out, key=lambda n: (n.tier, n.order, n.title))


def numbered(needs: list[Need], *, answers: bool = True) -> list[str]:
    lines, i = [], 0
    for tier in (1, 2, 3):
        group = [n for n in needs if n.tier == tier]
        if not group:
            continue
        lines.append(f"**{TIERS[tier]}**")
        for n in group:
            i += 1
            parts = [n.title] + ([n.detail] if n.detail else []) + ([f"*{n.answer}*"] if answers and n.answer else [])
            lines.append(f"{i}. " + " · ".join(parts))
    return lines


def remember(store, needs: list[Need], now: datetime) -> None:
    order = [n for t in (1, 2, 3) for n in needs if n.tier == t]
    store.set_meta(LAST, json.dumps({"at": now.isoformat(),
                                     "items": [{"key": n.key, "kind": n.kind, "title": n.title} for n in order]}))


def chat_text(needs: list[Need], as_of: str) -> str:
    if not needs:
        return f"✅ Nothing needs you right now (as of {as_of})."
    return "\n".join([f"**Needs you** · as of {as_of}", *numbered(needs),
                      "Say “done N” for one of them."])


def brief_block(needs: list[Need], soon_max: int = 3) -> tuple[list[str], set[str]]:
    now_ = [n for n in needs if n.tier == 1]
    soon = [n for n in needs if n.tier == 2][:soon_max]
    shown = now_ + soon
    if not shown:
        return [], set()
    lines = ["### ✋ Needs you"]
    lines += [f"- {'⚠️ ' if n.tier == 1 else ''}{n.title}" + (f" · {n.detail}" if n.detail else "") for n in shown]
    rest = len(needs) - len(shown)
    if rest:
        lines.append(f"- *+{rest} more: say “what needs me”*")
    return lines + [""], {n.key for n in shown}


def run_daily(config, store, now: datetime, *, events=None, send=None) -> list[Need] | None:
    from . import matrix
    from .reminders import due_pings
    today = now.date()
    if not (config.reminders.enabled and config.matrix.enabled):
        return None
    if now.time() < config.reminders.ping_at or store.get_meta(SENT) == today.isoformat():
        return None
    synced = store.get_meta("todos_synced_date") == today.isoformat()
    late = now - now.replace(hour=config.reminders.ping_at.hour, minute=config.reminders.ping_at.minute,
                             second=0, microsecond=0) >= timedelta(hours=2)
    if not synced and not late:
        logger.info("needs ping waiting: to-do list not synced today")
        return None
    pings = due_pings(store.todos(), today, config) if synced else []
    new, again, state = ([], [], heads.load(store))
    if config.heads_up.enabled:
        new, again, state = heads.due(config, store, now, events=events)
    if not (pings or new or again):
        _done(store, today)
        return []

    heads.commit(store, state, new, again, today)
    keys = {p.uid for p in pings} | {f"heads:{i.key}" for i in new + again}
    picked = [n for n in gather(config, store, now) if n.key in keys]
    clash = [f"{n.title.split(' ', 1)[0]} {n.answer}" for n in picked
             if ("|holiday|" in n.key or "|tentative|" in n.key) and not n.answer.startswith("“card")]
    text = "\n".join([f"**Needs you** · {now:%a %b %-d}", *numbered(picked, answers=False), *clash,
                      "Say “done N”, “card for <name>”, or “what needs me” for everything."])
    (send or (lambda t: matrix.send(config.matrix, t, notice=True)))(text)
    store.mark_pinged([p.uid for p in pings], today.isoformat())
    remember(store, picked, now)
    _done(store, today)
    logger.info("needs ping sent: %d item(s)", len(picked))
    return picked


def _done(store, today: date) -> None:
    for key in (SENT, "reminder_ping_date", heads.SENT):
        store.set_meta(key, today.isoformat())


_ASK = re.compile(r"^(?:what|anything)\s+(?:else\s+)?(?:needs|need)\s+(?:me|my attention|doing)"
                  r"|^needs(?: you)?$|^what(?:'s| is) on my plate$|^what do i (?:need|have) to do$", re.I)
_DONE = re.compile(r"^(?:done|did|finished|check off)\s+#?(\d{1,2})$", re.I)


class NeedsChat:
    def __init__(self, config, store, todos, bills, actor, pending: dict):
        self.config, self.store, self.todos, self.bills, self.actor = config, store, todos, bills, actor
        self.pending = pending

    def handle(self, text: str, sender: str, now: datetime) -> tuple[str, str] | None:
        t = re.sub(r"[?.!]+$", "", text.strip())
        if _ASK.search(t):
            needs = gather(self.config, self.store, now, pending=self.pending.get(sender))
            if not self.actor.dry_run:
                remember(self.store, needs, now)
            return chat_text(needs, f"{now:%-I:%M %p}"), "list"
        m = _DONE.match(t)
        if m:
            return self._done(int(m[1]), now)
        return None

    def _done(self, n: int, now: datetime) -> tuple[str, str] | None:
        try:
            last = json.loads(self.store.get_meta(LAST) or "{}")
        except ValueError:
            return None
        if not last or now - datetime.fromisoformat(last["at"]) > DONE_FOR:
            return None
        items = last["items"]
        if not 1 <= n <= len(items):
            return f"There's no {n} on the list (it has {len(items)}). Say “what needs me” to see it again.", "done-bad"
        item = items[n - 1]
        kind, key, title = item["kind"], item["key"], item["title"]
        prefix = "[dry run] " if self.actor.dry_run else ""
        if kind == "todo":
            task = next((t for t in self.todos.ha.tasks() if t.uid == key), None)
            if task is None:
                return f"**{title}** isn't open any more.", "done-gone"
            return self.todos.complete(task, now), "done-todo"
        if kind == "bill":
            company = re.sub(r"^💵\s*|:\s*bill.*$", "", title).strip()
            got = self.bills.handle_command(f"paid {company}", now) if self.bills is not None else None
            return (got[0], "done-bill") if got else (f"I couldn't mark **{company}** paid. Try “paid {company}”.",
                                                       "done-bad")
        if kind == "waiting":
            from . import waiting
            if not self.actor.dry_run:
                waiting.drop(self.store, key.removeprefix("outlook-waiting:"), now.date())
                self.store.forget_todo(key)
            return f"{prefix}👍 Stopped waiting on {title.removeprefix('Waiting on ')}.", "done-waiting"
        if kind == "occasion":
            state = heads.load(self.store)
            k = key.removeprefix("heads:")
            if k in state and not self.actor.dry_run:
                state[k]["done"] = True
                heads.save(self.store, state, now.date())
            return f"{prefix}👍 No more reminders about **{title}**.", "done-occasion"
        why = {"reply": "That clears when you reply in Outlook.",
               "flag": "That clears when you complete the flag in Outlook.",
               "question": "Answer my question directly (or say “cancel”)."}.get(kind, "I can't do that one from here.")
        return f"**{title}**: {why}", "done-elsewhere"
