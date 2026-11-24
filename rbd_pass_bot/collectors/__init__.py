"""Runs every collector, normalizes events and merges duplicates across calendars. One failing source never takes the rest of the brief down."""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta

from ..config import Config
from ..models import Collected, Event
from . import icloud, outlook
from .ha import HomeAssistant, parse_ha_event

logger = logging.getLogger(__name__)

_DEDUPE_WINDOW = timedelta(minutes=15)
CALENDAR_CACHE_FOR = timedelta(hours=2)
_RETRY_AFTER_S = 3

_ICLOUD_BACKOFF_KEY = "icloud_backoff_until"
_ICLOUD_DEFAULT_BACKOFF_S = 300
_ICLOUD_RETRY_AFTER_RE = re.compile(r"retry after:\s*(\d+)", re.IGNORECASE)


def classify(summary: str, prefixes: dict[str, str]) -> tuple[str, str | None, bool]:
    title = summary.strip()
    pencilled = title.startswith("❔")
    if pencilled:
        title = title[1:].strip()
    person = None
    for prefix, name in prefixes.items():
        m = re.match(rf"^\s*{re.escape(prefix)}\s*(?::|\s[-–]\s)\s*(.*)$", title, re.IGNORECASE)
        if m:
            title, person = m.group(1).strip(), name
            break
    birthday = bool(re.search(r"birthday", title, re.IGNORECASE))
    return (f"❔ {title}" if pencilled else title), person, birthday


def clean_location(raw: str) -> str:
    parts = [p.strip() for p in raw.splitlines() if p.strip()]
    if len(parts) > 1 and parts[-1] in ("United States", "USA"):
        parts.pop()
    return re.sub(r"\s+", " ", re.sub(r",\s*(?:United States|USA)$", "", ", ".join(parts)))


def to_event(raw: dict, source: str, config: Config) -> Event:
    from .. import birthdays
    start, end, all_day = parse_ha_event(raw, config.tz)
    cd = birthdays.contact_title(raw.get("summary", ""))
    if cd is not None:
        title = birthdays.display(cd, start.date())
        return Event(title=title if cd.kind == "birthday" else f"💍 {title}", start=start, end=end,
                     all_day=all_day, birthday=cd.kind == "birthday", sources=[source], contact=cd.name)
    title, person, birthday = classify(raw.get("summary", ""), config.person_prefixes)
    return Event(title=title, start=start, end=end, all_day=all_day,
                 location=clean_location(raw.get("location") or ""), person=person,
                 birthday=birthday, sources=[source])


def same_event(a: Event, b: Event) -> bool:
    same_when = (
        a.all_day and b.all_day and a.start.date() == b.start.date()
    ) or (
        not a.all_day and not b.all_day and abs(a.start - b.start) <= _DEDUPE_WINDOW
    )
    same_person = a.person == b.person or a.person is None or b.person is None
    return same_when and (same_person and a.dedupe_title() == b.dedupe_title() or same_birthday(a, b))


def same_birthday(a: Event, b: Event) -> bool:
    from ..birthdays import same_person
    if not (a.birthday and b.birthday and a.all_day and b.all_day) or bool(a.contact) == bool(b.contact):
        return False
    made, contact = (b, a) if a.contact else (a, b)
    return same_person(made.title, contact.contact, same_day=True)


def merge_events(events: list[Event]) -> list[Event]:
    merged: list[Event] = []
    for ev in sorted(events, key=lambda e: e.start):
        for kept in merged:
            if same_event(kept, ev):
                kept.sources += [s for s in ev.sources if s not in kept.sources]
                kept.person = kept.person or ev.person
                if ev.contact and not kept.contact:
                    kept.title, kept.contact = ev.title, ev.contact
                if not kept.location and ev.location:
                    kept.location = ev.location
                break
        else:
            merged.append(ev)
    return merged


def collect_all(config: Config, now: datetime, store=None) -> Collected:
    out = Collected()
    window_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    window_end = window_start + timedelta(days=config.lookahead_days)
    ha = HomeAssistant(config.home_assistant, config.tz)
    raw_events: list[Event] = []

    def attempt(name: str, fn) -> None:
        try:
            fn()
        except Exception as exc:
            logger.warning("collector %s failed: %s", name, exc)
            out.failed[name] = f"{type(exc).__name__}: {exc}"

    def ha_calendars() -> None:
        try:
            raw = ha.events(window_start, window_end)
        except Exception as exc:
            logger.info("HA calendars failed (%s), retrying once", exc)
            time.sleep(_RETRY_AFTER_S)
            try:
                raw = ha.events(window_start, window_end)
            except Exception:
                cached = _cached_calendar(store, now)
                if cached is None:
                    raise
                at, raw = cached
                out.stale["Home Assistant calendars"] = at.strftime("%-I:%M %p")
                logger.warning("HA calendars still failing; using the %s fetch", out.stale["Home Assistant calendars"])
        if store is not None and not out.stale:
            store.set_meta("ha_calendar_cache", json.dumps({
                "at": now.isoformat(), "start": window_start.isoformat(), "events": raw}))
        raw_events.extend(to_event(r, entity, config) for entity, r in raw)

    def ha_tasks() -> None:
        out.tasks = ha.tasks()

    def ha_weather() -> None:
        out.weather = ha.weather_today()

    def icloud_calendar() -> None:
        try:
            raw_events.extend(to_event(raw, "icloud", config)
                              for raw in icloud.fetch_events(config.icloud, window_start, window_end, config.tz))
        except Exception as exc:
            record_icloud_backoff(store, now, exc)
            raise

    def email() -> None:
        out.email = outlook.fetch(config.email, config.tz, now, store)

    attempt("Home Assistant calendars", ha_calendars)
    attempt("Home Assistant to-dos", ha_tasks)
    attempt("weather", ha_weather)
    if config.icloud.enabled:
        backoff_until = icloud_backoff_until(store, now)
        if backoff_until is not None:
            logger.info("iCloud still rate-limited until %s, skipping this cycle's poll", backoff_until.isoformat())
            out.failed["iCloud"] = f"RateLimitError: backing off until {backoff_until.isoformat()}"
        else:
            attempt("iCloud", icloud_calendar)
    if config.email.enabled:
        attempt("email", email)
    if config.email.enabled and config.email.sort.enabled and config.email.bills.enabled:
        from .. import bills as bills_mod
        def bills() -> None:
            out.bills = bills_mod.collect(config, store, now)
        attempt("bills", bills)

    out.events = merge_events(raw_events)
    return out


def record_icloud_backoff(store, now: datetime, exc: Exception) -> None:
    if store is not None and type(exc).__name__ == "RateLimitError":
        m = _ICLOUD_RETRY_AFTER_RE.search(str(exc))
        retry_after_s = int(m.group(1)) if m else _ICLOUD_DEFAULT_BACKOFF_S
        until = now + timedelta(seconds=retry_after_s)
        store.set_meta(_ICLOUD_BACKOFF_KEY, until.isoformat())
        logger.info("iCloud rate-limited, backing off until %s", until.isoformat())


def icloud_backoff_until(store, now: datetime) -> datetime | None:
    if store is None:
        return None
    raw = store.get_meta(_ICLOUD_BACKOFF_KEY)
    if not raw:
        return None
    try:
        until = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return until if now < until else None


def _cached_calendar(store, now: datetime) -> tuple[datetime, list] | None:
    if store is None:
        return None
    try:
        cache = json.loads(store.get_meta("ha_calendar_cache") or "null")
    except ValueError:
        return None
    if not cache:
        return None
    at = datetime.fromisoformat(cache["at"])
    same_window = datetime.fromisoformat(cache["start"]).date() == now.date()
    if now - at > CALENDAR_CACHE_FOR or not same_window:
        return None
    return at, [tuple(pair) for pair in cache["events"]]
