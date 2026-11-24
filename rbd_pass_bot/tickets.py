"""Ticketmaster lookups for shows at a venue on a day, searched by the venue's coordinates."""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone

import requests

from . import doors as doors_
from .db import Store
from .places import km

logger = logging.getLogger(__name__)

URL = "https://app.ticketmaster.com/discovery/v2/events.json"
CACHE_FOR = timedelta(hours=12)
_STATS = "tickets_stats"
NEAR_KM = 0.3
WITHIN = timedelta(hours=2)


@dataclass(frozen=True)
class Show:
    name: str
    venue: str
    start: str
    doors: str = ""
    url: str = ""

    @property
    def start_at(self) -> datetime:
        return datetime.fromisoformat(self.start)

    @property
    def doors_at(self) -> datetime | None:
        return datetime.fromisoformat(self.doors) if self.doors else None


def _when(d: dict, tz) -> datetime | None:
    if d.get("dateTime"):
        return datetime.fromisoformat(d["dateTime"].replace("Z", "+00:00")).astimezone(tz)
    if d.get("localDate") and d.get("localTime"):
        return datetime.fromisoformat(f"{d['localDate']}T{d['localTime']}").replace(tzinfo=tz)
    return None


def parse(body: dict, place: tuple[float, float], tz) -> list[Show]:
    out = []
    for e in (body.get("_embedded") or {}).get("events", []):
        venues = (e.get("_embedded") or {}).get("venues") or [{}]
        v = venues[0]
        loc = v.get("location") or {}
        try:
            if km(place, (float(loc["latitude"]), float(loc["longitude"]))) > NEAR_KM:
                continue
        except (KeyError, ValueError):
            continue
        start = _when((e.get("dates") or {}).get("start") or {}, tz)
        if start is None:
            continue
        door = _when(e.get("doorsTimes") or (e.get("dates") or {}).get("doorsTimes") or {}, tz)
        if door is None:
            door = doors_.from_event(f"{e.get('pleaseNote') or ''} {e.get('info') or ''}", start)
        if door is not None and not (start - timedelta(hours=6) <= door <= start):
            door = None
        out.append(Show(e.get("name", "").strip(), v.get("name", ""), start.isoformat(),
                        door.isoformat() if door else "", e.get("url", "")))
    return out


def search(key: str, place: tuple[float, float], day, tz, *, session=requests) -> list[Show]:
    lo = datetime.combine(day, time(0), tz).astimezone(timezone.utc)
    r = session.get(URL, timeout=20, params={
        "apikey": key, "latlong": f"{place[0]:.5f},{place[1]:.5f}", "radius": 1, "unit": "miles",
        "startDateTime": f"{lo:%Y-%m-%dT%H:%M:%SZ}",
        "endDateTime": f"{lo + timedelta(days=1):%Y-%m-%dT%H:%M:%SZ}", "size": 50, "sort": "date,asc"})
    r.raise_for_status()
    return parse(r.json(), place, tz)


class Tickets:
    def __init__(self, key: str, store: Store, tz, *, fetch=None):
        self.key, self.store, self.tz = key, store, tz
        self.fetch = fetch or (lambda place, day: search(self.key, place, day, self.tz))

    def _count(self, k: str) -> None:
        stats = json.loads(self.store.get_meta(_STATS) or "{}")
        stats[k] = stats.get(k, 0) + 1
        self.store.set_meta(_STATS, json.dumps(stats))

    def day(self, place: tuple[float, float], day, now: datetime) -> list[Show] | None:
        ck = f"tm:{place[0]:.4f},{place[1]:.4f}:{day.isoformat()}"
        cached = self.store.get_meta(ck)
        if cached:
            c = json.loads(cached)
            if now - datetime.fromisoformat(c["at"]) < CACHE_FOR:
                return [Show(**s) for s in c["shows"]]
        try:
            shows = self.fetch(place, day)
        except Exception as exc:
            logger.warning("ticketmaster lookup failed: %s", type(exc).__name__)
            self._count("errors")
            return None
        self._count("lookups")
        self._count("hits" if shows else "empty")
        self.store.set_meta(ck, json.dumps({"at": now.isoformat(), "shows": [asdict(s) for s in shows]}))
        return shows

    def find(self, place: tuple[float, float] | None, start: datetime, now: datetime) -> Show | None:
        if not self.key or place is None:
            return None
        shows = self.day(place, start.date(), now) or []
        near = [s for s in shows if abs(s.start_at - start) <= WITHIN]
        return min(near, key=lambda s: abs(s.start_at - start), default=None)
