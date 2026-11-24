"""Heads-ups ahead of birthdays, occasions and holidays, and the chat answers for them."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from . import matrix
from .birthdays import name_tokens

logger = logging.getLogger(__name__)

STATE = "heads_up"
SENT = "heads_up_date"


@dataclass
class Item:
    key: str
    title: str
    name: str
    day: date
    icon: str
    hint: str = ""


def pick(events, today: date, cfg) -> list[Item]:
    out: list[Item] = []
    family = {w.lower() for w in cfg.family_words}
    skip = {w.lower() for w in cfg.skip_names}
    for e in events:
        day = e.start.date()
        ahead = (day - today).days
        if ahead < 1:
            continue
        if e.birthday or e.contact:
            if ahead > cfg.birthday_days:
                continue
            words = name_tokens(e.contact or e.title)
            if not e.contact and not (words & family) and words & skip:
                continue
            name = e.contact or re.sub(r"(?i)['’]s\b.*$|\s+birthday.*$", "", e.title).strip() or e.title
            icon = "🎂" if e.birthday else ""
        else:
            rule = next((r for r in cfg.rules if re.search(r.match, e.title, re.I)
                         and not (r.skip and re.search(r.skip, e.title, re.I))), None)
            if rule is None or ahead > rule.days:
                continue
            name, icon = e.title, "📅"
        key = f"{day.isoformat()}|{''.join(sorted(name_tokens(name))) or e.dedupe_title()}"
        if all(i.key != key for i in out):
            out.append(Item(key, e.title, name, day, icon))
    return sorted(out, key=lambda i: i.day)


def load(store) -> dict:
    try:
        return dict(json.loads(store.get_meta(STATE) or "{}"))
    except ValueError:
        return {}


def save(store, state: dict, today: date) -> None:
    store.set_meta(STATE, json.dumps({k: v for k, v in state.items() if v["day"] >= today.isoformat()}))


def _when(d: date, today: date) -> str:
    n = (d - today).days
    return f"{d:%a %b %-d} (in {n} day{'s' if n != 1 else ''})"


def plan(items: list[Item], state: dict, today: date, remind_before: int) -> tuple[list[Item], list[Item]]:
    new = [i for i in items if i.key not in state]
    again = [i for i in items if i.key in state and not state[i.key]["done"] and not state[i.key]["reminded"]
             and (i.day - today).days <= remind_before and state[i.key]["sent"] < today.isoformat()]
    return new, again


def message(new: list[Item], again: list[Item], today: date) -> str:
    lines = ["🎁 **Coming up:**"] if new else []
    lines += [f"- {(i.icon + ' ') if i.icon else ''}**{i.title}** · {_when(i.day, today)}" for i in new]
    if again:
        lines.append("⏰ **Still coming up:**")
        lines += [f"- {(i.icon + ' ') if i.icon else ''}**{i.title}** is {i.day:%A} (in {(i.day - today).days} days)"
                  for i in again]
    own = [i for i in new + again if ("|holiday|" in i.key or "|tentative|" in i.key)
           and not i.hint.startswith("“card")]
    lines += [f"{i.icon} {i.hint}" for i in own]
    rest = [i for i in new + again if i not in own]
    if rest:
        first = rest[0]
        who = first.name.split()[0] if first.icon == "🎂" else first.name
        lines.append(f"Say “card for {who}” or “gift for {who}” and I'll add a to-do, or “got it”.")
    else:
        lines.append("Or “got it”.")
    return "\n".join(lines)


def due(config, store, now: datetime, *, events=None, rows=None) -> tuple[list[Item], list[Item], dict]:
    from . import holidays
    cfg, hcfg = config.heads_up, holidays.settings(config)
    if events is None:
        days = [cfg.birthday_days, *(r.days for r in cfg.rules)]
        if hcfg.enabled:
            days += [hcfg.gift_days, hcfg.clash_days + 1]
        events = _events(config, now, max(days))
    state = load(store)
    items = pick(events, now.date(), cfg)
    if hcfg.enabled:
        items = sorted(items + holiday_items(config, now, events, rows), key=lambda i: i.day)
    items = sorted(items + tentative_items(config, now, events), key=lambda i: i.day)
    new, again = plan(items, state, now.date(), cfg.remind_before_days)
    return new, again, state


def holiday_items(config, now: datetime, events, rows=None) -> list[Item]:
    from . import holidays
    hcfg, today = holidays.settings(config), now.date()
    out = [Item(f"{h.day.isoformat()}|holiday|{''.join(sorted(name_tokens(h.name)))}", h.name, h.name, h.day, h.icon,
                hint=f"“card for {h.name}” · done")
           for h in holidays.between(today + timedelta(days=1), today + timedelta(days=hcfg.gift_days), config)
           if h.gift]
    last = today + timedelta(days=hcfg.clash_days)
    hols = holidays.between(today - timedelta(days=4), last + timedelta(days=4), config)
    if not any(today < d <= last for d in holidays.days_off(hols)):
        return out
    if rows is None:
        try:
            rows = _household_rows(config, now)
        except Exception as exc:
            logger.warning("holiday clash check: Household read failed: %s", type(exc).__name__)
            rows = []
    for c in holidays.clashes(rows, events, hols, config, now):
        if not today < c.start.date() <= last:
            continue
        when = "" if c.all_day else f" {c.start:%-I:%M %p}".replace(":00 ", " ")
        out.append(Item(c.key, f"{c.label()}: {c.title}{when}", c.short, c.start.date(),
                        c.holiday.icon, hint=c.commands()))
    return out


def tentative_items(config, now: datetime, events) -> list[Item]:
    me = getattr(getattr(config, "calendar_sync", None), "chat_person", None)
    tomorrow = now.date() + timedelta(days=1)
    out = []
    for e in events:
        if e.start.date() != tomorrow or not e.title.startswith("❔") or (e.person and e.person != me):
            continue
        name = e.title.lstrip("❔ ").strip()
        when = "" if e.all_day else f" {e.start:%-I:%M %p}".replace(":00 ", " ")
        short, d = name.lower(), f"{tomorrow:%b} {tomorrow.day}".lower()
        out.append(Item(f"{tomorrow.isoformat()}|tentative|{e.dedupe_title()}", f"{name}{when}", name, tomorrow,
                        "❔", hint=f"**{name}** is still pencilled in: “confirm {short}” · "
                                  f"“move {short} {d} to …” · “skip {short} {d}”"))
    return out


def _household_rows(config, now: datetime) -> list[dict]:
    h = getattr(config.calendar_sync, "household", None)
    if not (h and h.enabled and h.ha_entity):
        return []
    from .collectors.ha import HomeAssistant
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return HomeAssistant(config.home_assistant, config.tz).calendar_events(h.ha_entity, start, start + timedelta(days=60))


def commit(store, state: dict, new: list[Item], again: list[Item], today: date) -> None:
    for i in new:
        state[i.key] = {"day": i.day.isoformat(), "title": i.title, "name": i.name, "sent": today.isoformat(),
                        "reminded": False, "done": False, "icon": i.icon, "hint": i.hint}
    for i in again:
        state[i.key]["reminded"] = True
        state[i.key]["sent"] = today.isoformat()
    save(store, state, today)


def run_daily(config, store, now: datetime, *, events=None, send=None) -> list[Item] | None:
    cfg = config.heads_up
    today = now.date()
    if not (cfg.enabled and config.matrix.enabled):
        return None
    if now.time() < config.reminders.ping_at or store.get_meta(SENT) == today.isoformat():
        return None
    new, again, state = due(config, store, now, events=events)
    if new or again:
        (send or (lambda text: matrix.send(config.matrix, text, notice=True)))(message(new, again, today))
        logger.info("heads-up sent: %d new, %d reminder(s)", len(new), len(again))
    commit(store, state, new, again, today)
    store.set_meta(SENT, today.isoformat())
    return new + again


def _events(config, now: datetime, days: int):
    from .collectors import merge_events, to_event
    from .collectors.ha import HomeAssistant
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    raw = HomeAssistant(config.home_assistant, config.tz).events(start, start + timedelta(days=days + 1))
    return merge_events([to_event(r, entity, config) for entity, r in raw])


_GIFT = re.compile(r"^(?:(?:get|add|make)\s+(?:a\s+)?)?(?:a\s+)?(card|gift|present)\s+for\s+(.+?)(?:['’]s\s+birthday)?$",
                   re.I)
_GOT = re.compile(r"^(?:ok(?:ay)?,?\s+)?(?:got it|got them|thanks|thank you|noted)$", re.I)
_FOLLOW = re.compile(r"^follow\s+up\s+(?:with|on)\s+(.+)$", re.I)
_DROP = re.compile(r"^(?:drop|stop waiting on|forget about)\s+(.+)$", re.I)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[.!?]+$", "", text.strip()))


class Nudges:

    def __init__(self, config, store, todos, actor):
        self.config, self.store, self.todos, self.actor = config, store, todos, actor

    def handle(self, text: str, now: datetime) -> tuple[str, str] | None:
        t = _clean(text)
        today = now.date()
        m = _GIFT.match(t)
        if m:
            return self._gift(m[1].lower(), m[2], now)
        if _GOT.match(t):
            state = load(self.store)
            open_ = [k for k, v in state.items() if not v["done"] and v["sent"] == today.isoformat()]
            if not open_:
                return None
            if not self.actor.dry_run:
                for k in open_:
                    state[k]["done"] = True
                save(self.store, state, today)
            return "👍 Got it. No more reminders for those.", "heads-up-done"
        m = _FOLLOW.match(t) or _DROP.match(t)
        if m:
            return self._waiting(m[1], follow=bool(_FOLLOW.match(t)), now=now)
        return None

    def _gift(self, what: str, who: str, now: datetime) -> tuple[str, str] | None:
        state = load(self.store)
        want = name_tokens(who)
        hits = [(k, v) for k, v in state.items() if want and want <= name_tokens(v["name"]) and not v["done"]]
        if len(hits) != 1:
            if len(hits) > 1:
                return ("Which one? " + ", ".join(v["name"] for _, v in hits) + ".", "heads-up-ambiguous")
            return None
        key, v = hits[0]
        day = date.fromisoformat(v["day"])
        due = max(day - timedelta(days=2), now.date())
        reply = self.todos.add(f"{what.capitalize()} for {v['name']}", due, now)
        if not self.actor.dry_run:
            state[key]["done"] = True
            save(self.store, state, now.date())
        return reply, f"heads-up-{what}"

    def _waiting(self, who: str, *, follow: bool, now: datetime) -> tuple[str, str] | None:
        from . import waiting
        want = name_tokens(re.sub(r"(?i)^(?:the\s+)?", "", who))
        rows = [r for r in self.store.todos() if r["source"] == "outlook-waiting"]
        hits = [r for r in rows if want and want <= name_tokens(r["title"])]
        if not hits:
            return None
        if len(hits) > 1:
            return ("Which one? " + "; ".join(r["title"].removeprefix("Waiting on ") for r in hits[:4])
                    + ". Say it with a word from the subject.", "waiting-ambiguous")
        r = hits[0]
        conv = r["uid"].removeprefix("outlook-waiting:")
        what = r["title"].removeprefix("Waiting on ")
        prefix = "[dry run] " if self.actor.dry_run else ""
        if follow:
            reply = self.todos.add(f"Follow up with {what}", now.date(), now)
        else:
            reply = f"{prefix}👍 Stopped waiting on {what}."
        if not self.actor.dry_run:
            waiting.drop(self.store, conv, now.date())
            self.store.forget_todo(r["uid"])
        return reply, "waiting-follow-up" if follow else "waiting-drop"
