"""Daily sync of the bot's own calendar: gathers what each source wants on it (games you're going to, chat-added events) and reconciles."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import replace
from datetime import date, datetime, timedelta

from . import doors, games
from .calwriter import BotCalendar, CalEvent
from .config import Config
from .db import Store
from .events import ALARM_MINUTES

logger = logging.getLogger(__name__)

SYNC_EVERY = timedelta(hours=24)
_KEY = "last_calsync"


def chat_wanted(store: Store) -> list[CalEvent]:
    out = []
    for r in store.chat_events():
        all_day = bool(r["all_day"])
        out.append(CalEvent(key=r["key"], title=r["title"], start=datetime.fromisoformat(r["start_at"]),
                            end=datetime.fromisoformat(r["end_at"]), location=r["location"] or "",
                            description=doors.description(
                                datetime.fromisoformat(r["doors_at"]) if r["doors_at"] else None,
                                bool(r["seated"]), r["parking"] or ""), all_day=all_day,
                            alarm_minutes=None if all_day else ALARM_MINUTES,
                            geo=(r["lat"], r["lon"]) if r["lat"] is not None else None))
    return out


def with_places(events: list[CalEvent], places, now: datetime) -> list[CalEvent]:
    out = []
    for e in events:
        if e.location and e.geo is None and not re.search(r"\d", e.location):
            hit = next(iter(places.lookup(e.location, now)), None)
            if hit is not None:
                loc = f"{e.location}, {hit.address}" if hit.address else e.location
                e = replace(e, location=loc, geo=(hit.lat, hit.lon))
        out.append(e)
    return out


def run_calsync(config: Config, now: datetime, *, store: Store | None = None, dry_run: bool = False, session=None,
                feed=None, places=None) -> tuple[list[str], list[date]]:
    cs = config.calendar_sync
    events, missing = [], []
    for g in cs.games:
        found, gone = games.wanted(g, feed(g) if feed else games.fetch_feed(g, config.tz))
        events += with_places(found, places, now) if places is not None else found
        missing += gone
    if store is not None:
        events += chat_wanted(store)
    return BotCalendar(cs, session=session).sync(events, now, dry_run=dry_run), missing


def default_places(config: Config, store: Store):
    from .collectors.ha import HomeAssistant
    from .places import Places
    ha = HomeAssistant(config.home_assistant, config.tz)
    return Places(config.places, store, lambda: ha.coords("zone.home"))


def maybe_calsync(config: Config, store: Store, now: datetime) -> None:
    cs = config.calendar_sync
    if not (cs.enabled and cs.username and cs.password):
        return
    last = store.get_meta(_KEY)
    if last and now - datetime.fromisoformat(json.loads(last)["at"]) < SYNC_EVERY:
        return
    changes, missing = run_calsync(config, now, store=store, places=default_places(config, store))
    store.set_meta(_KEY, json.dumps({"at": now.isoformat(), "changes": changes,
                                     "missing": [d.isoformat() for d in missing]}))
    if changes:
        from .household import after_write
        after_write(config, store)
    if changes or missing:
        logger.info("calendar sync: %s%s", "; ".join(changes) or "no changes",
                    f"; no game in the feed on {', '.join(map(str, missing))}" if missing else "")
