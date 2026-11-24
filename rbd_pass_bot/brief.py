"""Builds the brief from one poll's data. Every date, time, count and list is rendered here from source data; the LLM only writes the optional headline."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from .models import Collected, Event, Task

logger = logging.getLogger(__name__)

_LIST_CAP = 5

_WEATHER_TEXT = {
    "clear-night": "Clear", "cloudy": "Cloudy", "exceptional": "Unusual weather", "fog": "Foggy",
    "hail": "Hail", "lightning": "Thunderstorms", "lightning-rainy": "Thunderstorms and rain",
    "partlycloudy": "Partly cloudy", "pouring": "Heavy rain", "rainy": "Rain", "snowy": "Snow",
    "snowy-rainy": "Wintry mix", "sunny": "Sunny", "windy": "Windy", "windy-variant": "Windy and cloudy",
}


@dataclass
class Brief:
    status: str
    markdown: str
    facts: str
    snapshot: dict[str, Any]
    degraded: list[str]


def snapshot_of(c: Collected, now: datetime) -> dict[str, Any]:
    return {
        "date": now.date().isoformat(),
        "events": {e.key(): {"label": e.label(), "start": e.start.isoformat()} for e in c.events},
        "todos": {t.uid: t.title for t in c.tasks},
        "failed": sorted(c.failed),
    }


def diff(baseline: dict[str, Any] | None, current: dict[str, Any], now: datetime) -> list[str]:
    if not baseline:
        return []
    lines = []
    failed = baseline.get("failed", []) + current.get("failed", [])
    if not _calendar_failed(failed):
        old, new = baseline["events"], current["events"]
        added = [new[k] for k in new if k not in old]
        removed = [old[k] for k in old if k not in new and datetime.fromisoformat(old[k]["start"]) >= now]
        for e in sorted(added, key=lambda e: e["start"])[:_LIST_CAP]:
            lines.append(f"New: {e['label']} ({_short_date(datetime.fromisoformat(e['start']))})")
        for e in sorted(removed, key=lambda e: e["start"])[:_LIST_CAP]:
            lines.append(f"Removed: {e['label']} ({_short_date(datetime.fromisoformat(e['start']))})")

    if "Home Assistant to-dos" not in failed:
        cleared = [title for uid, title in baseline["todos"].items() if uid not in current["todos"]]
        for title in cleared[:_LIST_CAP]:
            lines.append(f"Done: {title}")
    return lines


def _calendar_failed(failed) -> bool:
    return any("calendar" in f.lower() or f == "iCloud" for f in failed)


def _short_date(dt: datetime | date) -> str:
    return dt.strftime("%a %b %-d")


def _time(e: Event) -> str:
    return "All day" if e.all_day else e.start.strftime("%-I:%M %p")


def _event_line(e: Event) -> str:
    line = f"- **{_time(e)}** · {e.title}"
    if e.person:
        line += f" — *{e.person}*"
    if e.location:
        line += f" · {e.location}"
    return line


def _age(t: Task, today: date) -> str:
    days = (today - t.first_seen).days if t.first_seen else 0
    return f" · {days}d" if days >= 3 else ""


def _capped(lines: list[str]) -> list[str]:
    if len(lines) <= _LIST_CAP:
        return lines
    return lines[:_LIST_CAP] + [f"- …and {len(lines) - _LIST_CAP} more"]


def render_facts(c: Collected, now: datetime, changes: list[str]) -> tuple[str, str]:
    today = now.date()
    by_day: dict[date, list[Event]] = {}
    for e in c.events:
        by_day.setdefault(e.start.date(), []).append(e)
    for evs in by_day.values():
        evs.sort(key=lambda e: (not e.all_day, e.start))

    out: list[str] = []
    calendars_ok = not _calendar_failed(c.failed)

    overdue_tasks = sorted((t for t in c.tasks if t.due and t.due < today), key=lambda t: t.due)
    shown: set[str] = set()
    if c.needs is not None:
        from .needs import brief_block
        block, shown = brief_block(c.needs)
        out += block
    elif overdue_tasks:
        out.append("### 🔺 Urgent")
        out += _capped([f"- ⚠️ {t.title} (was due {_short_date(t.due)})" for t in overdue_tasks])
        out.append("")

    todays = by_day.get(today, [])
    out.append(f"### Today · {_short_date(today)}")
    if c.weather:
        hi = f", high {c.weather.high:.0f}°" if c.weather.high is not None else ""
        lo = f" / low {c.weather.low:.0f}°" if c.weather.low is not None else ""
        condition = _WEATHER_TEXT.get(c.weather.condition, c.weather.condition.replace("-", " ").capitalize())
        out.append(f"*{condition}{hi}{lo}*")
    hols: dict[date, list[str]] = {}
    for h in c.holidays or []:
        hols.setdefault(h.day, []).append(f"{h.icon} {h.name}")
    out += [f"**{x}**" for x in hols.get(today, [])]
    birthdays = [e for e in todays if e.birthday]
    for b in birthdays:
        out.append(f"🎂 **{b.title}**")
    rest = [e for e in todays if not e.birthday and (e.all_day or e.end is None or e.end >= now)]
    empty = "- Calendar unavailable" if not calendars_ok else "- Nothing on the calendar"
    out += [_event_line(e) for e in rest] or ([] if birthdays else [empty])

    tomorrow = today + timedelta(days=1)
    out.append(f"\n### Tomorrow · {_short_date(tomorrow)}")
    tm = by_day.get(tomorrow, [])
    out += [f"**{x}**" for x in hols.get(tomorrow, [])]
    out += [f"🎂 **{e.title}**" if e.birthday else _event_line(e) for e in tm] or (
        ["- Calendar unavailable"] if not calendars_ok else ["- Nothing yet"])

    later = [d for d in sorted(set(by_day) | set(hols)) if d > tomorrow]
    if later:
        out.append("\n### Later this week")
        for d in later:
            names = ", ".join(hols.get(d, []) + [("🎂 " if e.birthday else "") + e.label() for e in by_day.get(d, [])])
            out.append(f"- **{d.strftime('%a')}** · {names}")

    due_soon = [t for t in c.tasks if t.due and today <= t.due <= today + timedelta(days=7)]
    undated = [t for t in c.tasks if not t.due and t.uid not in shown]
    if due_soon or undated:
        out.append("\n### To-dos")
        out += _capped([f"- {t.title} (due {_short_date(t.due)})" for t in due_soon]
                       + [f"- {t.title}{_age(t, today)}" for t in undated])

    if c.email or c.bills:
        out += _render_email(c.email or {}, today, c.bills, shown)

    if changes:
        out.append("\n### Since yesterday")
        out += _capped([f"- {line}" for line in changes])

    if c.stale.get("Home Assistant calendars"):
        out.append(f"\n*Calendar as of {c.stale['Home Assistant calendars']}; Home Assistant isn't answering right now*")
    if c.failed:
        out.append("\n*Couldn't reach: " + ", ".join(sorted(c.failed)) + "*")

    n_today = len([e for e in todays if not e.birthday]) if calendars_ok else None
    n_overdue = len(overdue_tasks)
    parts = [f"{n_today} today" if n_today is not None else "calendar unavailable"]
    if n_overdue:
        parts.append(f"{n_overdue} overdue")
    if birthdays:
        parts.append("🎂 birthday")
    return "\n".join(out), " · ".join(parts)


def _render_email(email: dict[str, Any], today: date, bills: dict[str, Any] | None = None,
                  shown: set[str] = frozenset()) -> list[str]:
    flagged_convs = {m["conversation_id"] for m in email.get("flagged", [])}
    lines = []
    for m in email.get("flagged", []):
        if f"outlook-flag:{m['id']}" in shown:
            continue
        due = date.fromisoformat(m["due"]) if m.get("due") else None
        when = (f" (⚠️ was due {_short_date(due)})" if due and due < today
                else f" (due {_short_date(due)})" if due else "")
        lines.append(f"- 🚩 {m['subject']} · {m['sender']}{when}")
    for m in email.get("awaiting", []):
        if m["conversation_id"] in flagged_convs or f"outlook-reply:{m['conversation_id']}" in shown:
            continue
        days = (today - date.fromisoformat(m["received"])).days
        if days >= 1:
            lines.append(f"- ↩️ {m['sender']}: {m['subject']} · {days}d")
    for m in email.get("waiting") or []:
        if f"outlook-waiting:{m['conversation_id']}" in shown:
            continue
        days = (today - date.fromisoformat(m["sent"])).days
        lines.append(f"- 📤 Waiting on {m['to']}: {m['subject']} · {days}d")
    if bills:
        from .bills import brief_lines
        lines += brief_lines(bills["found"], today, bills["after_days"], bills.get("holds"), shown)
    if email.get("filed"):
        lines.append("- 🗂️ Filed, unread: " + " · ".join(f"{c} {n}" for c, n in email["filed"].items()))
    days_left = email.get("cert_days_left")
    if days_left is not None and days_left <= 30:
        lines.append(f"- ⚠️ The bot's mail certificate expires in {days_left} days (renew it and upload the new one to the app registration)")
    return ["\n### Email", *_capped(lines)] if lines else []


HEADLINE_PROMPT = """You write the 1-3 sentence headline at the top of a household's daily brief.
Today is {today}. Below is the brief itself. Say what matters most today and
why: conflicts, anything overdue, birthdays, anything that needs preparation.
Be warm and plain. Use only facts that appear below. An event's day is the
section it's listed under: say "today" or "tonight" only for events under
"Today", and "tomorrow" only for events under "Tomorrow". Never write clock
times, and never say how long ago something was due; "overdue" is enough.
Only call something overdue if it is marked ⚠️; a to-do with no date is just
open. Don't mention things that aren't happening (no "no birthdays").
When an event is marked with a person's name, call it theirs (their name
plus 's). Mention only events and to-dos listed below. No greeting.

{facts}
"""

_CLOCK_TIME = re.compile(r"\s*\b(?:at|by|from|around)?\s*\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?(?![a-z])", re.IGNORECASE)
_NOTHING_SENTENCE = re.compile(r"^no\b.*\b(birthday|conflict|event|appointment)s?\b", re.IGNORECASE)


_EVENT_TIME_PREFIX = re.compile(r"^- \*\*\d{1,2}:\d{2} [AP]M\*\* · ", re.MULTILINE)
_ANY_TIME = re.compile(r" \d{1,2}:\d{2} [AP]M\b")


def _facts_for_llm(facts: str) -> str:
    return _ANY_TIME.sub("", _EVENT_TIME_PREFIX.sub("- ", facts))


def _clean_headline(text: str, has_overdue: bool) -> str:
    text = text.replace("**", "")
    lines = [re.sub(r"^\W*headline\W*", "", ln, flags=re.IGNORECASE).strip() for ln in text.strip().splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith("#")]
    if len(lines) > 1 and lines[0][-1] not in ".!?":
        lines = lines[1:]
    kept = []
    for sentence in re.split(r"(?<=[.!?])\s+", " ".join(lines)):
        if not sentence or _NOTHING_SENTENCE.match(sentence):
            continue
        if not has_overdue and "overdue" in sentence.lower():
            continue
        cleaned = re.sub(r"\s+([.,!?;:])", r"\1", _CLOCK_TIME.sub("", sentence))
        if sentence[-1] in ".!?" and not cleaned.endswith(sentence[-1]):
            cleaned += sentence[-1]
        kept.append(cleaned)
    out = " ".join(kept)
    if out and (out[-1] not in ".!?" or len(out) > 350):
        logger.warning("discarding malformed headline: %.120s", out)
        return ""
    return out


def _join(items: list[str], cap: int = 3) -> str:
    shown = items[:cap] + ([f"{len(items) - cap} more"] if len(items) > cap else [])
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]


_GREET = {"Thanksgiving", "Christmas", "Easter", "New Year's Day", "Independence Day", "Halloween",
          "Valentine's Day", "Mother's Day", "Father's Day"}


def template_headline(c: Collected, now: datetime) -> str:
    today, tomorrow = now.date(), now.date() + timedelta(days=1)
    calendars_ok = not _calendar_failed(c.failed)
    todays = [e for e in c.events if e.start.date() == today]
    sentences = [f"Happy {h.name}!" if h.name in _GREET else f"{h.name} today."
                 for h in c.holidays or [] if h.day == today]
    sentences += [f"{e.title} today." for e in todays if e.birthday]
    upcoming = sorted((e for e in todays if not e.birthday and (e.all_day or e.end is None or e.end >= now)),
                      key=lambda e: (not e.all_day, e.start))
    if upcoming:
        evening = all(not e.all_day and e.start.hour >= 17 for e in upcoming)
        sentences.append(f"{'Tonight' if evening else 'Today'}: {_join([e.label() for e in upcoming])}.")
    elif calendars_ok and not sentences:
        tm = [e.label() for e in c.events if e.start.date() == tomorrow and not e.birthday]
        sentences.append(f"Nothing on the calendar today; tomorrow: {_join(tm)}." if tm
                         else "Nothing on the calendar today.")
    overdue = [t.title for t in c.tasks if t.due and t.due < today]
    if overdue:
        sentences.append(f"Overdue: {_join(overdue, cap=2)}.")
    return " ".join(sentences)


def _when(t: datetime, now: datetime) -> str:
    days = (t.date() - now.date()).days
    day = {0: "today", 1: "tomorrow", -1: "yesterday"}.get(days, t.strftime("%a"))
    return f"{day} {t.strftime('%-I:%M %p')}"


def build_brief(c: Collected, now: datetime, baseline: dict[str, Any] | None, headline_fn) -> Brief:
    snapshot = snapshot_of(c, now)
    facts, status = render_facts(c, now, diff(baseline, snapshot, now))
    degraded = sorted(c.failed)
    if headline_fn is None:
        headline = template_headline(c, now)
        markdown = (headline + "\n\n" + facts) if headline else facts
        return Brief(status=status[:255], markdown=markdown, facts=facts, snapshot=snapshot, degraded=degraded)
    try:
        prompt = HEADLINE_PROMPT.format(today=now.strftime("%A, %B %-d"), facts=_facts_for_llm(facts))
        headline = _clean_headline(headline_fn(prompt),
                                   has_overdue="overdue" in status)
    except Exception as exc:
        logger.warning("headline generation failed: %s", exc)
        headline = ""
        degraded.append("headline (Ollama)")
    markdown = (headline + "\n\n" + facts) if headline else facts
    return Brief(status=status[:255], markdown=markdown, facts=facts, snapshot=snapshot, degraded=degraded)


def new_today_events(morning: dict[str, Any] | None, current: dict[str, Any], already: set[str],
                     now: datetime) -> list[tuple[str, str]]:
    if not morning:
        return []
    horizon = (now + timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    for key, e in current["events"].items():
        start = datetime.fromisoformat(e["start"])
        if key not in morning["events"] and key not in already and now.date() <= start.date() and start < horizon:
            out.append((key, f"{e['label']} ({_short_date(start)}"
                             f"{'' if start.hour == 0 and start.minute == 0 else start.strftime(' %-I:%M %p')})"))
    return out
