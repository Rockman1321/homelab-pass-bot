"""Leave-by pings for timed events with a location, from live drive time."""
from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import outbox
from . import doors as doors_
from .collectors import classify, clean_location
from .config import Config
from .db import Store

logger = logging.getLogger(__name__)

TICK = 60
REFRESH = timedelta(minutes=10)
EVENTS_FOR = timedelta(minutes=5)
ALREADY_THERE = 4
_SENT = "travel_pinged"
_ARRIVE = re.compile(r"arrive by (\d{1,2}):(\d{2})\s*(am|pm)", re.I)
_CHECK_IN = re.compile(r"\b(?:appointment|appt|dentist|doctor|dr\.?|clinic|vet|check-?up|physical|interview|"
                       r"oil change|haircut|hair cut|dmv|flight|airport|surgery|therapy)\b", re.I)
_RESERVATION = re.compile(r"\b(?:reservation|reserved|dinner|lunch|brunch|table for)\b", re.I)
_VIRTUAL = re.compile(r"\b(?:virtual|online|remote|zoom|teams|teamspeak|discord|google meet|meet\.google|webex|"
                      r"facetime|skype|phone|call|tbd|https?://)", re.I)


@dataclass
class Trip:
    key: str
    title: str
    start: datetime
    location: str
    place: str
    arrive_by: datetime | None = None
    doors: datetime | None = None
    seated: bool = False
    doors_from: str = ""
    parking: str = ""
    floor: int = 0
    lo: int = 5
    hi: int = 15
    minutes: float | None = None
    checked: datetime | None = None
    dest: str = ""

    @property
    def buffer(self) -> int:
        m = self.minutes or 0
        base = self.lo if m < 10 else (self.lo + self.hi) // 2 if m < 25 else self.hi
        return max(self.lo, min(self.hi, max(base, self.floor)))

    @property
    def arrive(self) -> datetime:
        if self.arrive_by:
            return self.arrive_by
        usual = self.start - timedelta(minutes=self.buffer)
        if self.doors is None:
            return usual
        return max(self.doors, usual) if self.seated else self.doors

    @property
    def at_doors(self) -> bool:
        return self.doors is not None and self.arrive_by is None and self.arrive == self.doors

    @property
    def earliest(self) -> datetime:
        return min(x for x in (self.arrive_by, self.doors, self.start - timedelta(minutes=self.hi)) if x)

    @property
    def leave(self) -> datetime | None:
        if self.minutes is None:
            return None
        return (self.arrive - timedelta(minutes=self.minutes)).replace(second=0, microsecond=0)


def _dt(v: dict | str, tz) -> datetime | None:
    raw = v.get("dateTime") if isinstance(v, dict) else v
    if not raw or "T" not in raw:
        return None
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(tz)


def trips(config: Config, raw: list[dict], now: datetime) -> list[Trip]:
    cfg = config.travel
    out = []
    for e in raw:
        start = _dt(e.get("start", ""), config.tz)
        location = clean_location(e.get("location") or "")
        title = (e.get("summary") or "").strip()
        if start is None or not location or _VIRTUAL.search(location) \
                or not (now < start <= now + timedelta(hours=cfg.lookahead_hours)):
            continue
        person = classify(title, config.person_prefixes)[1]
        if person not in (None, "Alex"):
            continue
        arrive_by = None
        m = _ARRIVE.search(e.get("description") or "")
        if m:
            h, mi = int(m[1]) % 12 + (12 if m[3].lower() == "pm" else 0), int(m[2])
            a = start.replace(hour=h, minute=mi, second=0, microsecond=0)
            if a <= start:
                arrive_by = a
        text = f"{title} {e.get('description') or ''}"
        door = doors_.from_event(text, start)
        pk = doors_.PARKING_NOTE.search(e.get("description") or "")
        floor = cfg.buffer_max if _CHECK_IN.search(text) else 10 if _RESERVATION.search(text) else 0
        out.append(Trip(key=f"{e.get('uid') or title}|{start.isoformat()}", title=title, start=start,
                        location=location, place=location.split(",")[0].strip(), arrive_by=arrive_by, floor=floor,
                        lo=cfg.buffer_min, hi=cfg.buffer_max, doors=door,
                        seated=door is not None and bool(doors_.SEATED.search(text)),
                        parking=pk[1].strip() if pk else ""))
    return out


def ping_text(t: Trip, kind: str) -> str:
    mins = round(t.minutes or 0)
    at = f"{t.start:%-I:%M %p}".replace(":00 ", " ")
    early = round((t.start - t.arrive).total_seconds() / 60)
    if t.doors is not None:
        at = f"doors {doors_.short(t.doors)}, starts {at}"
    if kind == "early":
        src = f" (per {t.doors_from})" if t.doors_from else ""
        then = (f"so you'd be there when doors open{src}" if t.at_doors
                else f"so you'd get there about {early} min early")
        park = f"\n🅿️ {t.parking}" if t.parking else ""
        return (f"🚗 Leave by {t.leave:%-I:%M %p} for **{t.title}** ({at} at {t.place}). "
                f"{mins} min with traffic right now, {then}.{park}")
    if kind == "go":
        return f"🚗 Time to go: **{t.title}**, {mins} min to {t.place} ({at})."
    when = f"{at}" if t.doors is not None else f"and it starts at {at}"
    return f"🚗 Leave now for **{t.title}**: {mins} min to {t.place}, {when}."


class TravelWatcher(threading.Thread):
    def __init__(self, config: Config, store: Store, ha, *, send=None, places=None, tickets=None):
        super().__init__(name="travel-pings", daemon=True)
        self.config, self.store, self.ha = config, store, ha
        self.tickets = tickets
        self.places = places
        self.send = send or (lambda text: outbox.say(config.matrix, store, text, ttl=timedelta(minutes=10)))
        self._halt = threading.Event()
        self._trips: dict[str, Trip] = {}
        self._read_at: datetime | None = None
        self._home: tuple[float, float] | None = None

    def run(self) -> None:
        while not self._halt.wait(TICK):
            try:
                self.tick(datetime.now(self.config.tz))
            except Exception:
                logger.exception("travel check failed")

    def stop(self) -> None:
        self._halt.set()

    def _origin(self) -> str:
        here = None
        try:
            here = self.ha.coords(self.config.travel.person)
        except Exception as exc:
            logger.warning("no GPS for %s: %s", self.config.travel.person, type(exc).__name__)
        if here is None:
            if self._home is None:
                self._home = self.ha.coords("zone.home")
            here = self._home
        return f"{here[0]},{here[1]}"

    def _estimate(self, t: Trip, now: datetime) -> None:
        try:
            origin = self._origin()
            try:
                t.minutes = self.ha.travel_minutes(origin, t.dest or t.location)
            except Exception:
                if t.dest or self.places is None:
                    raise
                hit = next(iter(self.places.lookup(t.location, now)), None)
                if hit is None:
                    raise
                t.dest = f"{hit.lat},{hit.lon}"
                t.minutes = self.ha.travel_minutes(origin, t.dest)
        except Exception as exc:
            logger.warning("drive time for %s failed: %s", t.title, type(exc).__name__)
        t.checked = now

    def _doors(self, t: Trip, now: datetime) -> None:
        if t.doors is not None or t.arrive_by is not None or self.tickets is None or self.places is None:
            return
        try:
            hit = next(iter(self.places.lookup(t.location, now)), None)
            show = self.tickets.find((hit.lat, hit.lon) if hit else None, t.start, now)
        except Exception as exc:
            logger.warning("show lookup for %s failed: %s", t.title, type(exc).__name__)
            return
        if show is not None and show.doors_at is not None:
            t.doors, t.doors_from = show.doors_at, "Ticketmaster"

    def tick(self, now: datetime) -> list[str]:
        if not (self.config.travel.enabled and self.config.matrix.enabled):
            return []
        if self._read_at is None or now - self._read_at >= EVENTS_FOR:
            raw = []
            for entity in self.config.home_assistant.calendars:
                raw += self.ha.calendar_events(entity, now, now + timedelta(hours=self.config.travel.lookahead_hours))
            fresh = {t.key: t for t in trips(self.config, raw, now)}
            for k, t in fresh.items():
                if k in self._trips:
                    old = self._trips[k]
                    t.minutes, t.checked, t.dest = old.minutes, old.checked, old.dest
                self._doors(t, now)
            self._trips, self._read_at = fresh, now
        sent = json.loads(self.store.get_meta(_SENT) or "{}")
        lead = timedelta(minutes=self.config.travel.lead_minutes)
        out = []
        for t in list(self._trips.values()):
            if now >= t.start:
                continue
            near = now >= t.earliest - lead - timedelta(hours=1)
            if near and (t.checked is None or now - t.checked >= REFRESH):
                self._estimate(t, now)
            if t.leave is None:
                continue
            due = [k for k, at in (("early", t.leave - lead), ("go", t.leave)) if now >= at and f"{t.key}|{k}" not in sent]
            if not due:
                continue
            if t.checked is None or now - t.checked >= timedelta(minutes=2):
                self._estimate(t, now)
            if t.minutes is not None and t.minutes < ALREADY_THERE:
                kinds, text = due, None
            elif now >= t.leave and all(f"{t.key}|{k}" not in sent for k in ("early", "go")):
                kinds, text = ["early", "go"], ping_text(t, "late")
            else:
                kinds, text = [due[-1]], ping_text(t, due[-1])
                if due[-1] == "go":
                    kinds = ["early", "go"]
            if text:
                self.send(text)
                out.append(text)
            for k in kinds:
                sent[f"{t.key}|{k}"] = now.isoformat()
        if out or len(sent) > 200:
            keep = now - timedelta(days=2)
            sent = {k: v for k, v in sent.items() if datetime.fromisoformat(v) > keep}
        self.store.set_meta(_SENT, json.dumps(sent))
        return out
