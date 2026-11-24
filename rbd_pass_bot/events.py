"""Calendar events from chat: add, move, place and cancel, with place lookup, show details and out-of-town questions."""
from __future__ import annotations

import logging
import re
import uuid
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta

from . import doors as doors_
from . import parking as parking_
from . import showpage
from .calwriter import BotCalendar, CalEvent
from .config import Config, LodgingConfig, PlacesConfig
from .lodging import Lodging, from_place
from .db import Store
from .places import ADDRESS, Places, km
from .tickets import Tickets
from .todos import parse_add
from .when import When, start_of, strip_when

logger = logging.getLogger(__name__)

ALARM_MINUTES = 60
DEFAULT_LENGTH = timedelta(hours=1)

_LEAD = r"^(?:(?:please|hey|ok|okay|so|can you|could you|would you|will you|go ahead and)\s+)*"
_STRONG = re.compile(r"\b(?:calendar|appointment|appt|event)\b", re.I)
_CHORES = re.compile(
    r"\b(?:laundry|wash(?:ing|er)?|dryer|dish(?:es|washer)|vacuum\w*|trash|garbage|recycling|bins?|litter|"
    r"cat ?box|litter ?robot|clean\w*|mop\w*|sweep\w*|dust\w*|groceries|grocery|water (?:the )?plants|"
    r"fold\w*|iron\w*|tidy\w*|declutter\w*|chores?|mow\w*|rake|shovel\w*|empty|unload\w*|load the)\b", re.I)
_SOFT = re.compile(
    r"\b(?:booked|book|scheduled?|set up|setup|going out|going to|reservations?|reserved|meeting|dinner|"
    r"lunch|brunch|drinks|party|concert|game|show|movie|date night|flight|visit|check-?up|dentist|doctor|"
    r"vet|haircut|oil change|interview|class|practice|rehearsal)\b", re.I)
_SHARED = re.compile(r"\b(?:we|we're|were|we've|we'll|us|our|both of us|together)\b", re.I)

_FORMS = [
    ("calendar", re.compile(_LEAD + r"(?:add|put|stick|throw)\s+(?P<what>.+?)\s+(?:on|to|in|onto)\s+(?:my |the |our )?"
                            r"calendar(?P<rest>.*)$", re.I)),
    ("calendar", re.compile(_LEAD + r"(?:add|create|make|put|schedule)\s+(?:an? |the )?(?:new )?(?:calendar )?"
                            r"(?:event|appointment|appt)\s*(?::\s*|for\s+|to\s+)?(?P<what>.+)$", re.I)),
    ("story", re.compile(r"(?:^|\b(?:and|so|then)\s+|,\s*)(?:i(?:'ve| have)?\s+|we(?:'ve| have)?\s+)?(?:just\s+|finally\s+)?"
                         r"(?P<verb>set up|setup|booked|scheduled|made)\s+(?P<what>.+)$", re.I)),
    ("going", re.compile(r"^(?:(?:i'm|im|i am|we're|were|we are|i'll be|we'll be|i will be|we will be"
                         r"|\w+ and (?:i|me) are|me and \w+ are|\w+ and (?:i|me) will be)\s+)?"
                         r"going\s+(?P<out>out\s+)?(?:to|for)\s+(?P<what>.+)$", re.I)),
    ("schedule", re.compile(_LEAD + r"(?:schedule|book)\s+(?P<what>.+)$", re.I)),
    ("add", re.compile(_LEAD + r"(?:add|put)\s+(?P<what>.+)$", re.I)),
]
_CANCEL = re.compile(_LEAD + r"(?P<verb>cancel|delete|remove|drop|skip)\s+(?:the |my |our )?(?P<what>.+?)"
                     r"(?:\s+(?:appointment|event))?(?:\s+(?:from|on|off) (?:my |the |our )?calendar)?$", re.I)
_MOVE = re.compile(_LEAD + r"(?:move|reschedule|push|change|shift)\s+(?:the |my |our )?(?P<what>.+?)\s+"
                   r"(?:to|until|till)\s+(?P<when>.+)$", re.I)
_TENTATIVE = re.compile(r"\s*\b(?:tentatively|tentative|for now)\b\s*", re.I)
_PENCIL = re.compile(_LEAD + r"pencil\s+(?:in\s+)?(?:the |my |our )?(?P<what>.+?)\s+(?:in\s+)?"
                     r"(?:for|to|on|at)\s+(?P<when>.+)$", re.I)
_SETTLE = re.compile(_LEAD + r"(?:(?:confirm|lock in|settle)\s+(?:the |my |our )?(?P<what>.+?)"
                     r"|(?:the |my |our )?(?P<what2>.+?)\s+is\s+(?:confirmed|set|settled|locked in|a go|on))[.!]?$", re.I)
_WEEKDAY_ONLY = re.compile(r"(?:(?:next|this)\s+)?(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|nesday|sday|urday)?"
                           r"(?:\s+(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm)?)?", re.I)
_PLACE_SET = re.compile(_LEAD + r"(?:add|set|change|update|put)\s+(?:the\s+|an?\s+)?(?:address|location|place)\s+"
                        r"(?:for|of|on|to)\s+(?:the |my |our )?(?P<what>.+?)\s+(?:to|as)\s+(?P<loc>.+)$", re.I)
_PLACE_ADD = re.compile(_LEAD + r"(?:add|put)\s+(?P<loc>.+?)\s+as\s+the\s+(?:address|location|place)\s+"
                        r"(?:for|of|on|to)\s+(?:the |my |our )?(?P<what>.+)$", re.I)
_PLACE_IS = re.compile(r"^(?:the |my |our )?(?P<what>.+?)\s+is\s+(?:now\s+)?(?:at|@)\s+(?P<loc>.+)$", re.I)
_TIME_ONLY = re.compile(r"\d{1,2}(?::\d{2})?\s*(?:am|pm)?|noon|midnight", re.I)
_ONE_OR_ALL = {"this one": 1, "just this one": 1, "just this": 1, "this": 1, "one": 1, "just that one": 1,
               "all": 2, "all of them": 2, "every": 2, "every one": 2, "everyone": 2, "each": 2, "series": 2,
               "the series": 2, "every week": 2}
def _is_household(r) -> bool:
    return isinstance(r, dict) and r.get("src") == "household"


_LOCATION = re.compile(r"^(?P<what>.+?)\s+(?:at|@)\s+(?P<loc>(?!\d)(?!noon\b|midnight\b)[^,]+?)$", re.I)
_PARK_ASK = re.compile(r"^(?:where (?:do|should|can|will) (?:i|we) park|what(?:'s| is) (?:the )?parking(?: like)?|"
                       r"(?:any |is there )?parking)(?:\s+(?:at|for|near|by) (?P<what>.+?))?\s*\??$", re.I)
_HOTEL_FOR = re.compile(_LEAD + r"(?:find |show |look up |decide on |pick |book )?(?:me |us )?(?:the |a )?"
                        r"(?:hotels?|lodging|where to stay)(?: options)? (?:for|near) (?:the |my |our )?(?P<what>.+)$", re.I)
_DAY_TRIP_FOR = re.compile(_LEAD + r"(?:it's |its |make it )?(?:a )?day trip for (?:the |my |our )?(?P<what>.+)$", re.I)
_UNSURE = re.compile(r"(?:i'm |im |we're |were )?(?:not sure(?: yet)?|unsure|undecided|maybe|tbd|don'?t know(?: yet)?|"
                     r"(?:i'll |we'll |)decide later|not decided(?: yet)?)", re.I)
_STOP = {"the", "my", "our", "a", "an", "appointment", "event", "on", "calendar", "for", "with", "to"}


@dataclass(frozen=True)
class Draft:
    title: str
    shared: bool
    when: When
    location: str = ""
    key: str = ""
    places: tuple = ()
    pick: int = 0
    looked: bool = False
    name_only: bool = False
    geo: tuple | None = None
    doors: time | None = None
    seated: bool = False
    no_doors: bool = False
    note: str = ""
    overnight: bool | None = None
    hotels: tuple = ()
    hotel: object = None
    parking: str = ""
    parking_page: str = ""
    undecided: bool = False
    hotel_only: bool = False

    @property
    def place(self):
        return self.places[self.pick] if self.places and not self.name_only else None


def _what(text: str) -> str:
    return re.sub(r"[\s.!?]+$", "", text.strip())


def _title(what: str) -> str:
    t = re.sub(r"\s+(?:on|to|in)\s+(?:my|the|our)\s+calendar\b", "", what, flags=re.I)
    t = re.sub(r"^(?:an?\s+)?appointment\s+(?:for|to get)\s+", "", t, flags=re.I)
    t = re.sub(r"^(?:see|watch|catch|hear)\s+(?=\S)", "", t, flags=re.I)
    t = re.sub(r"^(?:an?|the|my|our|another|me|us)\s+", "", t, flags=re.I)
    t = re.sub(r"\s+(?:(?:for|with) (?:me|us|both of us|(?:both )?\w+ and (?:me|i)|me and \w+)|together)$", "", t,
               flags=re.I).strip(" ,:;-")
    return t[:1].upper() + t[1:] if t else ""


def split(what: str, now: datetime) -> tuple[str, When, str] | None:
    parsed = strip_when(what, now, events=True)
    if parsed is None:
        return None
    what, when = parsed
    location = ""
    m = _LOCATION.match(what)
    if m:
        what, location = m["what"], m["loc"].strip()
        again = strip_when(what, now, events=True)
        if again is None:
            return None
        what, more = again
        when = more.merge(when) if not more.empty else when
    return what, when, location


def evening(when: When, title: str, doors, text: str) -> When:
    if when.at is None or not (8 <= when.at.hour <= 11) or re.search(r"\d\s*(?:am|a\.m\.)", text, re.I):
        return when
    if doors is None and not doors_.SHOW.search(title):
        return when
    shift = lambda t: t.replace(hour=t.hour + 12) if t is not None and 8 <= t.hour <= 11 else t
    return replace(when, at=shift(when.at), until=shift(when.until))


def classify(kind: str, text: str, when: When) -> str | None:
    timed = when.at is not None or when.delta is not None
    dated = timed or when.day is not None or when.all_day
    if kind == "calendar" or (_STRONG.search(text) and kind != "add"):
        return "event"
    if _STRONG.search(text) and dated:
        return "event"
    if _CHORES.search(text):
        return "todo" if (dated or kind != "add") else None
    if kind in ("story", "schedule") or (kind == "going" and dated):
        return "event"
    if _SOFT.search(text) and dated:
        return "event"
    if kind == "going":
        return None
    return "ask" if timed else None


def times(d: Draft, now: datetime) -> tuple[datetime, datetime] | str:
    w = d.when
    if w.all_day:
        if w.day is None:
            return "Which day?"
        start = datetime.combine(w.day, time(0), now.tzinfo)
        return start, start + timedelta(days=1)
    start = start_of(w, now)
    if start is None:
        return "When is it? (e.g. “Tuesday at 2”)"
    if not isinstance(start, datetime):
        return f"What time on {start:%a %b %-d}? Or say “all day”."
    if w.until is not None:
        end = datetime.combine(start.date(), w.until, now.tzinfo)
        if end <= start:
            end += timedelta(days=1)
    else:
        end = start + (w.length or DEFAULT_LENGTH)
    return start, end


def describe(start: datetime, end: datetime, all_day: bool, location: str) -> str:
    if all_day:
        days = (end.date() - start.date()).days
        out = f"{start:%a %b %-d}" + (f" – {end - timedelta(days=1):%a %b %-d}" if days > 1 else "") + " (all day)"
    else:
        fmt = lambda t: t.strftime("%-I:%M %p")
        out = f"{start:%a %b %-d}, {fmt(start)}–{fmt(end)}"
    return out + (f" at {location}" if location else "")


class Events:
    def __init__(self, config: Config, store: Store, actor, *, pending: dict, todos, pending_type,
                 pending_for: timedelta, calendar: BotCalendar | None = None, ha=None, places=None, tickets=None,
                 fetch=None, ask=None):
        self.config = config
        self.store = store
        self.actor = actor
        self.pending = pending
        self.todos = todos
        self.Pending = pending_type
        self.pending_for = pending_for
        self._calendar = calendar
        self.ha = ha
        self._places = places
        self._tickets = tickets
        self.fetch = fetch or showpage.fetch
        if ask is None and getattr(config, "ollama", None) is not None:
            ask = showpage.ollama_ask(config.ollama, getattr(getattr(config, "control", None), "model", "qwen3.5:4b"))
        self.ask = ask
        self.ask_image = None
        if getattr(config, "ollama", None) is not None:
            self.ask_image = showpage.ollama_ask_image(
                config.ollama, getattr(getattr(config, "control", None), "model", "qwen3.5:4b"))
        self._drafts: dict[str, Draft] = {}
        self._lodging = None
        self._parking = None

    @property
    def places(self):
        if self._places is None:
            ha = self.ha
            self._places = Places(getattr(self.config, "places", None) or PlacesConfig(enabled=False), self.store,
                                  (lambda: ha.coords("zone.home")) if ha is not None else None)
        return self._places

    @property
    def tickets(self) -> Tickets:
        if self._tickets is None:
            cfg = getattr(self.config, "places", None)
            self._tickets = Tickets(getattr(cfg, "ticketmaster_api_key", ""), self.store,
                                    getattr(self.config, "tz", None))
        return self._tickets

    def _show(self, d: Draft, start: datetime, now: datetime):
        if d.doors is not None or d.no_doors or d.when.all_day:
            return None
        p = d.place
        geo = (p.lat, p.lon) if p is not None else d.geo
        if geo is None:
            return None
        try:
            return self.tickets.find(geo, start, now)
        except Exception as exc:
            logger.warning("show lookup failed: %s", type(exc).__name__)
            return None

    @property
    def lodging(self) -> Lodging:
        if self._lodging is None:
            self._lodging = Lodging(getattr(self.config, "lodging", None) or LodgingConfig(enabled=False), self.store)
        return self._lodging

    def _stay(self, d: Draft, start: datetime, drive: float | None, now: datetime) -> tuple[str, str, str]:
        p = d.place
        if (d.key and not d.hotel_only) or d.when.all_day or p is None:
            return "", "", ""
        if d.hotel is not None:
            ci, co = self._stay_times(start)
            return (f"🏨 Plus your stay at **{d.hotel.name}**: check in {ci:%a %b %-d %-I %p}, "
                    f"out {co:%a %-I %p}"), "", ""
        if d.undecided and not d.overnight:
            due = self._decide_by(start.date(), now)
            return (f"🏨 Hotel: not decided yet. I'll add a to-do “{self._decide_title(d, start)}” "
                    f"due {due:%a %b %-d} and remind you."), "", ""
        if d.overnight:
            if not d.hotels:
                return (f"🏨 I couldn't look up hotels near {p.name} right now (the map server is busy).", "",
                        "Hotel? → “staying over” to try again, “booked” plus the hotel's name, or “no hotel”")
            nights = f"{start:%a %b %-d} → {start + timedelta(days=1):%a %b %-d}"
            lines = "\n".join(f"{h.line(i)} · [rates]({h.link})" for i, h in enumerate(d.hotels, 1))
            return "", (f"🏨 **Hotels near {p.name}** for {nights}, your programs first "
                        f"(book through the brand's site or app for points):\n{lines}"), \
                "Booked one? → “booked 1” (I'll add the stay too), or “no hotel”"
        if d.overnight is None:
            home = self.places.home
            away = km(home, (p.lat, p.lon)) if home else None
            if self.lodging.far(drive, away):
                trip = f"{int(drive // 60)} h {round(drive % 60)} min" if drive and drive >= 60 else \
                    f"{round(drive)} min" if drive else f"about {round(away)} km"
                return "", "", (f"Staying the night? It's {trip} from home → “staying over” and I'll find "
                                f"hotels near {p.name}, “day trip”, or “not sure” and I'll remind you to decide")
        return "", "", ""

    @property
    def parking(self) -> parking_.ParkingLookup:
        if self._parking is None:
            cfg = getattr(self.config, "places", None)
            if cfg is None or not cfg.enabled:
                self._parking = parking_.ParkingLookup(self.store, site_of=lambda *a: "", lots=lambda v: [],
                                                       read_site=lambda site: ([], ""))
            else:
                self._parking = parking_.ParkingLookup(
                    self.store, read_site=lambda site: parking_.from_site(site, fetch=self.fetch))
        return self._parking

    @staticmethod
    def _city(place) -> str:
        bits = [b.strip() for b in place.address.split(",") if b.strip()]
        return bits[1] if len(bits) > 1 else ""

    def _venue_parking(self, place, now: datetime, page: str = ""):
        try:
            return self.parking.get(place.name, self._city(place), place.location, (place.lat, place.lon), now,
                                    page=page)
        except Exception as exc:
            logger.warning("parking lookup failed: %s", type(exc).__name__)
            return None

    def _parking_line(self, pk) -> str:
        if pk is None or pk.empty:
            return ""
        if pk.notes:
            line = f"🅿️ {pk.notes[0]}"
        else:
            line = "🅿️ Nearby lots: " + " · ".join(f"{x.name} ({x.walk} min walk)" for x in pk.lots[:3])
        return f"{line} ([map]({pk.maps}))" if pk.maps else line

    def _ask_parking(self, what: str | None, now: datetime) -> str | None:
        place = None
        label = ""
        upcoming = [r for r in self.store.chat_events() if r["location"] and datetime.fromisoformat(r["end_at"]) >= now]
        rows = upcoming[:1]
        if what:
            words = [w for w in re.findall(r"[a-z0-9']+", what.lower()) if w not in _STOP]
            rows = self._find(what, now) or [r for r in upcoming if words and all(w in r["location"].lower()
                                                                                  for w in words)]
        if rows and rows[0]["lat"] is not None:
            r = rows[0]
            loc = r["location"]
            name = loc.split(",")[0]
            from .places import Place
            place = Place(name, loc[len(name) + 2:] if loc.startswith(name + ", ") else loc, r["lat"], r["lon"], "event")
            label = f" for **{r['title']}**"
        elif what:
            found = self.places.lookup(what, now)
            place = found[0] if found else None
        if place is None:
            return None if what else "Which place? (e.g. “parking at the theater”)"
        pk = self._venue_parking(place, now)
        if pk is None or pk.empty:
            return f"I couldn't find parking info for {place.name}{label}. [Parking near it on the map]({parking_.maps_link(place.location)})"
        return f"Parking at **{place.name}**{label}:\n" + pk.summary(place.name)

    def _decide_by(self, event_day: date, now: datetime) -> date:
        today = now.date()
        for n in self.lodging.cfg.decide_days_before:
            due = event_day - timedelta(days=n)
            if due > today:
                return due
        return today

    @staticmethod
    def _decide_title(d: Draft, start: datetime) -> str:
        return f"Decide on a hotel for {d.title} ({start:%b %-d})"

    def _check_off_decide(self, d: Draft, now: datetime) -> str:
        ha = getattr(self.todos, "ha", None)
        if ha is None:
            return ""
        try:
            want = f"decide on a hotel for {d.title.lower()}"
            task = next((t for t in ha.tasks() if t.title.lower().startswith(want)), None)
            if task is None:
                return ""
            self.todos.complete(task, now)
            return "\n✅ Checked off the hotel to-do."
        except Exception as exc:
            logger.warning("hotel to-do check-off failed: %s", type(exc).__name__)
            return ""

    def _reopen_stay(self, what: str, sender: str, now: datetime, overnight: bool) -> tuple[str, str] | None:
        rows = [r for r in self._find(what, now) if r["lat"] is not None and not r["title"].startswith("🏨")]
        if not rows:
            return None
        from .places import Place

        def open_(r: dict) -> str:
            start, end = datetime.fromisoformat(r["start_at"]), datetime.fromisoformat(r["end_at"])
            person = self.config.calendar_sync.chat_person
            title, shared = r["title"], True
            if person and title.startswith(f"{person}: "):
                title, shared = title[len(person) + 2:], False
            loc = r["location"] or ""
            name = loc.split(",")[0]
            place = Place(name, loc[len(name) + 2:] if loc.startswith(name + ", ") else loc, r["lat"], r["lon"], "event")
            geo = (r["lat"], r["lon"])
            found = tuple(self.lodging.near(geo, now) or ()) if overnight else ()
            d = Draft(title, shared, When(day=start.date(), at=start.time(), length=end - start), loc, key=r["key"],
                      places=(place,), looked=True, geo=geo, hotel_only=True, overnight=overnight, hotels=found)
            return self._propose(d, sender, now)
        return self._choose(rows, sender, now, open_, "decide the hotel for"), "hotel"

    def _stay_times(self, start: datetime) -> tuple[datetime, datetime]:
        cfg = self.lodging.cfg
        ci = datetime.combine(start.date(), time.fromisoformat(cfg.check_in), start.tzinfo)
        co = datetime.combine(start.date() + timedelta(days=1), time.fromisoformat(cfg.check_out), start.tzinfo)
        return ci, co

    def _drive(self, place) -> float | None:
        if self.ha is None or place is None or self.places.home is None:
            return None
        try:
            home = self.places.home
            return self.ha.travel_minutes(f"{home[0]},{home[1]}", f"{place.lat},{place.lon}")
        except Exception as exc:
            logger.warning("drive estimate failed: %s", type(exc).__name__)
            return None

    def _where(self, d: Draft) -> str:
        if d.place is not None:
            return d.place.short
        return d.location

    @property
    def enabled(self) -> bool:
        cs = getattr(self.config, "calendar_sync", None)
        return bool(cs and cs.enabled and cs.username and cs.password)

    @property
    def calendar(self) -> BotCalendar:
        if self._calendar is None:
            self._calendar = BotCalendar(self.config.calendar_sync)
        return self._calendar

    def _people(self) -> str:
        names = (getattr(self.config, "person_prefixes", None) or {"sam": "Sam", "alex": "Alex"}).values()
        return "|".join(re.escape(n.lower()[:4]) + r"\w*" if len(n) > 4 else re.escape(n.lower()) for n in names)

    def is_shared(self, text: str) -> bool:
        if _SHARED.search(text) or re.search(r"\bboth\b", text, re.I):
            return True
        p, me = self._people(), r"(?:me|i|myself)"
        return bool(re.search(rf"\b(?:(?:{p}) (?:and|&) (?:{me}|{p})|{me} (?:and|&) (?:{p})|with (?:{p}))\b",
                              text, re.I))

    def full_title(self, d: Draft) -> str:
        person = self.config.calendar_sync.chat_person
        return d.title if d.shared or not person else f"{person}: {d.title}"


    def handle(self, text: str, sender: str, now: datetime) -> tuple[str, str] | None:
        if not self.enabled or parse_add(text, now) is not None:
            return None
        m = _PARK_ASK.match(_what(text) + ("?" if text.strip().endswith("?") else ""))
        if m and self.enabled:
            answer = self._ask_parking(m["what"], now)
            if answer is not None:
                return answer, "parking"
        pasted = self._pasted(text, sender, now)
        if pasted is not None:
            return pasted, "propose"
        t = _what(text)
        for rx, overnight in ((_HOTEL_FOR, True), (_DAY_TRIP_FOR, False)):
            m = rx.match(t)
            if m:
                out = self._reopen_stay(m["what"], sender, now, overnight)
                if out is not None:
                    return out
        for parse in (self._cancel, self._move, self._relocate, self._settle):
            out = parse(t, sender, now)
            if out is not None:
                return out
        for kind, rx in _FORMS:
            m = rx.search(t) if kind == "story" else rx.match(t)
            if not m:
                continue
            what = (m["what"] + (m.groupdict().get("rest") or "")).strip()
            what, doors = doors_.find(what)
            seated = bool(doors_.SEATED.search(what))
            what = re.sub(r"[,;]?\s*\(?\b(?:seated|reserved seats?|reserved seating)\b\)?", "", what, flags=re.I).strip()
            if kind == "story" and m["verb"].lower() == "made" and not re.search(r"appointment|reservation", what, re.I):
                continue
            parts = split(what, now)
            if parts is None:
                return None
            title_text, when, location = parts
            verdict = classify(kind, t, when)
            if verdict is None:
                return None
            title = _title(re.sub(rf"\s+(?:for|with) (?:{self._people()})$", "", title_text, flags=re.I))
            if not title:
                return None
            if verdict == "todo":
                return self.todos.add(title, start_of(when, now), now), "todo-add"
            when = evening(when, title, doors, t)
            draft = Draft(title, self.is_shared(t), when, location, doors=doors, seated=seated)
            if verdict == "ask":
                return self._ask_kind(draft, sender, now), "ask"
            return self._propose(draft, sender, now), "propose"
        return None


    @staticmethod
    def _looks_pasted(text: str) -> bool:
        return len(text) > 150 and bool(doors_.DOORS.search(text) or showpage._START.search(text)
                                        or re.search(r"\btickets?\b", text, re.I))

    def _read(self, text: str, now: datetime) -> tuple[list, str]:
        url = showpage.URL.search(text)
        if self._looks_pasted(text):
            shows = showpage.read(showpage.URL.sub(" ", text), now, ask=self.ask, is_html=False)
            if shows or url is None:
                return shows, "" if shows else "I couldn't find show times in that text."
        try:
            html = self.fetch(url[0].rstrip(").,>"))
        except PermissionError as exc:
            return [], f"I won't open that link: {exc}."
        except Exception as exc:
            logger.warning("show page fetch failed: %s", type(exc).__name__)
            return [], "I couldn't open that page (the site didn't answer or blocked me)."
        shows = showpage.read(html, now, ask=self.ask)
        return shows, "" if shows else "I couldn't find show times on that page."

    @staticmethod
    def _note(info) -> str:
        bits = [f"start {doors_.short(datetime.combine(date.today(), info.start))}" if info.start else "",
                f"doors {doors_.short(datetime.combine(date.today(), info.doors))}" if info.doors else ""]
        return f"🔗 Read from {info.source}: " + ", ".join(b for b in bits if b) + "."

    def _pasted(self, text: str, sender: str, now: datetime) -> str | None:
        url = showpage.URL.search(text)
        if url is None and not self._looks_pasted(text):
            return None
        shows, problem = self._read(text, now)
        rest = showpage.URL.sub(" ", text) if url else ""
        parsed = strip_when(_what(rest), now, events=True) if rest.strip() and len(rest) < 150 else None
        day = parsed[1].day if parsed else None
        if not shows:
            return problem if url and len(text.strip()) < 300 else None
        info = showpage.pick(shows, day)
        if info is None:
            listed = [x for x in shows if x.day and x.day >= now.date()][:5]
            if not listed:
                return ("That page lists shows, but none " + (f"on {day:%a %b %-d}" if day else "coming up")
                        + ". Paste the show's own page (or the ticket link) instead?")

            def chose(i: int) -> str:
                return self._from_info(listed[i - 1], "", sender, now)
            self.pending[sender] = self.Pending("choose", now + self.pending_for, count=len(listed), run=chose)
            return "That page lists several shows. Which one?\n" + "\n".join(
                f"{n}. {x.name or 'Show'} ({x.day:%a %b %-d})" for n, x in enumerate(listed, 1))
        return self._from_info(info, parsed[0] if parsed else "", sender, now)

    def _from_info(self, info, typed: str, sender: str, now: datetime) -> str:
        title = info.name or _title(typed) or "Show"
        when = When(day=info.day, at=info.start)
        return self._propose(Draft(title, True, when, info.location, doors=info.doors, note=self._note(info)),
                             sender, now)

    def screenshot(self, image: bytes, sender: str, now: datetime) -> str:
        if self.ask_image is None:
            return "I can't read screenshots here (no local model configured)."
        try:
            shows = showpage.from_image(image, now, self.ask_image)
        except Exception as exc:
            logger.warning("screenshot read failed: %s", type(exc).__name__)
            return "I couldn't read that screenshot (the local model didn't answer). Try again in a bit?"
        p = self.pending.get(sender)
        d = self._drafts.get(sender)
        if p is not None and now <= p.expires and d is not None:
            return self._apply(d, shows, "I couldn't find show times in that screenshot.", sender, now)
        if not shows:
            return "I couldn't find show times in that screenshot. A link to the event page works too."
        return self._from_info(shows[0], "", sender, now)

    def _paste_into(self, d: Draft, text: str, sender: str, now: datetime) -> str:
        url = showpage.URL.search(text)
        if url and d.place is not None and re.search(r"park|faq|visit|direction|getting|plan", url[0], re.I):
            return self._propose(replace(d, parking_page=url[0].rstrip(").,>")), sender, now)
        shows, problem = self._read(text, now)
        if not shows and url and d.place is not None:
            notes, _src = parking_.from_site(url[0].rstrip(").,>"), fetch=self.fetch, pages=0)
            if notes:
                return self._propose(replace(d, parking_page=url[0].rstrip(").,>")), sender, now)
        return self._apply(d, shows, problem, sender, now)

    def _apply(self, d: Draft, shows: list, problem: str, sender: str, now: datetime) -> str:
        info = showpage.pick(shows, d.when.day) if shows else None
        if info is None:
            self._hold(d, sender, now, confirm=False)
            return problem or "That lists several shows and none on this day; which time is yours?"
        when = d.when
        note = self._note(info)
        if when.at is None and info.start is not None:
            when = when.merge(When(at=info.start))
        elif info.start is not None and when.at != info.start:
            note += f" Your time differs; reply “make it {doors_.short(datetime.combine(date.today(), info.start))}” to match."
        if when.day is None and info.day is not None:
            when = replace(when, day=info.day)
        if info.name and info.name.lower() != d.title.lower():
            note += f" Reply “call it {info.name}” to use the page's name."
        return self._propose(replace(d, when=when, doors=info.doors or d.doors, no_doors=False, note=note,
                                     location=d.location or info.location), sender, now)

    def _ask_kind(self, d: Draft, sender: str, now: datetime) -> str:
        def pick(i: int) -> str:
            if i == 1:
                return self._propose(d, sender, now)
            return self.todos.add(d.title, start_of(d.when, now), now)
        self.pending[sender] = self.Pending("choose", now + self.pending_for, run=pick, count=2,
                                            words={"calendar": 1, "event": 1, "calendar event": 1, "to-do": 2,
                                                   "todo": 2, "to do": 2, "reminder": 2, "task": 2})
        return f"**{d.title}**: calendar event or to-do?\n1. 📅 Calendar event\n2. 📝 To-do"

    def _propose(self, d: Draft, sender: str, now: datetime) -> str:
        if d.location and not d.looked and not d.key:
            d = replace(d, places=tuple(self.places.lookup(d.location, now)), pick=0, looked=True)
        span = times(d, now)
        if isinstance(span, str):
            self._hold(d, sender, now, confirm=False)
            return f"**{self.full_title(d)}**: {span}"
        start, end = span
        if end <= now:
            self._hold(d, sender, now, confirm=False)
            return f"{describe(start, end, d.when.all_day, self._where(d))} has already passed. Which day?"
        ready = not d.hotel_only or d.hotel is not None or d.overnight is False
        self._hold(d, sender, now, confirm=ready)
        drive = None if d.when.all_day else self._drive(d.place)
        show = None if d.hotel_only else self._show(d, start, now)
        if show is not None and show.doors_at is not None:
            d = replace(d, doors=show.doors_at.time())
            self._hold(d, sender, now, confirm=ready)
        door = doors_.at(d.doors, start) if not d.when.all_day else None

        details = [f"🗓️ {describe(start, end, d.when.all_day, '')}"]
        where = self._where(d)
        if where:
            trip = ""
            if drive:
                trip = f" · ~{int(drive // 60)} h {round(drive % 60)} min drive" if drive >= 60 else \
                    f" · ~{round(drive)} min drive"
            details.append(f"📍 {where}{trip}")
        if door is not None:
            details.append(f"🚪 Doors {doors_.short(door)}" + (" (seated)" if d.seated else ""))
        if show is not None:
            details.append(f"🎟️ Ticketmaster: **{show.name}** at {show.venue}, {doors_.short(show.start_at)}"
                           + (f", doors {doors_.short(show.doors_at)}" if show.doors_at else ", no doors time listed"))
        stay_line, hotels, stay_ask = self._stay(d, start, drive, now)
        if stay_line:
            details.append(stay_line)
        if d.place is not None and not d.when.all_day and not d.key:
            home = self.places.home
            far = self.lodging.far(drive, km(home, (d.place.lat, d.place.lon)) if home else None)
            if d.doors is not None or doors_.SHOW.search(d.title) or far or d.parking_page:
                pk = self._venue_parking(d.place, now, d.parking_page)
                if pk is not None and pk.short() != d.parking:
                    d = replace(d, parking=pk.short())
                    self._hold(d, sender, now, confirm=True)
                line = self._parking_line(pk)
                if line:
                    details.append(line)
        if d.note:
            details.append(f"ℹ️ {d.note}")

        asks: list[tuple[str, str]] = []
        if door is None and not d.when.all_day and doors_.SHOW.search(d.title) and not d.hotel_only:
            asks.append(("Doors time? → “doors 7”, or “seated” for reserved seats", "doors 7"))
        if stay_ask:
            asks.append((stay_ask, "booked 1" if d.overnight else "day trip"))
        if d.place is not None and len(d.places) > 1:
            other = [f"“{i}” for {p.name}" + (f" ({p.address.split(', ')[1]})" if p.address.count(", ") >= 1 else "")
                     for i, p in enumerate(d.places, 1) if i - 1 != d.pick]
            asks.append(("Wrong place? → " + " · ".join(other), ""))
        elif d.location and d.looked and not d.places and not d.name_only and not d.key \
                and not re.search(r"\d+ \w", d.location):
            asks.append(("I couldn't find an address for that. Want one on the event? → send the street address", ""))
        if show is not None and show.name.lower() != d.title.lower():
            asks.append((f"Use Ticketmaster's name? → “call it {show.name}”", ""))

        if d.hotel_only:
            out = [f"🏨 Hotel for **{self.full_title(d)}**", "\n".join(details)]
            if hotels:
                out.append(hotels)
            if asks:
                out.append("\n".join(f"• {q}" for q, _ in asks))
            if d.hotel is not None:
                out.append("**Reply** “yes” to put the stay on the calendar and check off the hotel to-do, or “no”.")
            elif d.overnight is False:
                out.append("**Reply** “yes” to make it a day trip and check off the hotel to-do, or “no”.")
            else:
                out.append("**Reply** “booked 1” (etc.) once you've booked, “day trip”, or “no” to leave it for now.")
            return "\n\n".join(out)
        head = (f"📅 Move **{self.full_title(d)}**?" if d.key else
                f"📅 Add **{self.full_title(d)}** to the calendar" + (" (shared)" if d.shared else "") + "?")
        out = [head, "\n".join(details)]
        if hotels:
            out.append(hotels)
        if asks:
            out.append("**Before you confirm** (optional):\n" + "\n".join(f"• {q}" for q, _ in asks))
        changes = ["“make it 8pm”", "“for 3 hours”", "“just me”" if d.shared else "“for both of us”",
                   "“at <place>”", "“call it <name>”"]
        example = ", ".join(([e for _, e in asks if e][:2] + ["for 3 hours", "make it 8pm"])[:3 if asks else 2])
        out.append(f"**Reply** “yes” to {'move' if d.key else 'add'} it, or “no” to drop it.\n"
                   f"To change something: {' · '.join(changes)}\n"
                   f"Several at once: one per line, or with commas: “{example}”")
        return "\n\n".join(out)

    def _hold(self, d: Draft, sender: str, now: datetime, *, confirm: bool) -> None:
        self._drafts[sender] = d
        self.pending[sender] = self.Pending(
            "confirm" if confirm else "adjust", now + self.pending_for,
            run=lambda _: self._commit(d, now),
            other=lambda text, at: self._adjust(d, text, sender, at))

    def _adjust(self, d: Draft, text: str, sender: str, now: datetime) -> str | None:
        if showpage.URL.search(text) or self._looks_pasted(text):
            return self._paste_into(d, text, sender, now)
        cur, out, applied = d, None, 0
        for line in (ln.strip() for ln in text.strip().splitlines() if ln.strip()):
            pieces = [line]
            if self._adjust_one(cur, line, sender, now) is None:
                pieces = [p for p in re.split(r"\s*(?:[,;]|\band\b)\s*", line) if p.strip()]
                if len(pieces) < 2:
                    pieces = [line]
            else:
                out, applied, cur = self._last, applied + 1, self._drafts[sender]
                continue
            for piece in pieces:
                if self._adjust_one(cur, piece, sender, now) is None:
                    if not applied:
                        return None
                    self._hold(d, sender, now, confirm=not isinstance(times(d, now), str))
                    return (f"I didn't understand “{piece}”, so I haven't changed anything. The event is "
                            "still waiting: reply “yes” or “no”, or send the changes again.")
                out, applied, cur = self._last, applied + 1, self._drafts[sender]
        return out

    def _adjust_one(self, d: Draft, text: str, sender: str, now: datetime) -> str | None:
        self._last = self._adjust_change(d, text, sender, now)
        return self._last

    def _adjust_change(self, d: Draft, text: str, sender: str, now: datetime) -> str | None:
        t = re.sub(r"[\"“”]", "", _what(text)).strip()
        for _ in range(2):
            t = re.sub(r"^(?:(?:no|actually|wait|oh)[,!]?\s+)*(?:(?:make|change|set) it(?: to)?|move it to|it's|its)"
                       r"\s*:?\s+", "", t, flags=re.I)
        who = rf"(?:{self._people()}|me|i)"
        if re.fullmatch(r"(?:an? |the )?(?:shared |joint )?(?:event |one |calendar event )?(?:that's |thats )?(?:for |with )?"
                        rf"(?:both(?: of us)?|us|the two of us|together|shared|(?:both )?{who} (?:and|&) {who})(?: event)?",
                        t, re.I):
            return self._propose(replace(d, shared=True), sender, now)
        m = re.fullmatch(r"(?:call it|name it|title it|rename it(?: to)?)\s+(?P<t>.+)", t, re.I)
        if m:
            name = m["t"].strip(" \"'“”")
            return self._propose(replace(d, title=name[:1].upper() + name[1:]), sender, now)
        if re.fullmatch(r"(?:it's |its )?(?:for )?(?:both of us|us|the two of us|together|shared)", t, re.I):
            return self._propose(replace(d, shared=True), sender, now)
        if re.fullmatch(r"(?:just )?(?:for )?(?:me|mine|just me|only me|just mine)", t, re.I):
            return self._propose(replace(d, shared=False), sender, now)
        if d.places and re.fullmatch(r"[1-3]", t) and int(t) <= len(d.places):
            return self._propose(replace(d, pick=int(t) - 1, name_only=False), sender, now)
        if re.fullmatch(r"(?:no|without an?|skip the|drop the) address|just the name", t, re.I):
            return self._propose(replace(d, name_only=True), sender, now)
        m = re.fullmatch(r"(?:(?:the )?address(?: is)?:?\s+|it's at\s+|its at\s+|at\s+)?(?P<a>" + ADDRESS.pattern[1:] + ")",
                         t, re.I)
        if m:
            found = tuple(self.places.lookup(m["a"], now))
            return self._propose(replace(d, location=m["a"].strip(), places=found, pick=0, looked=True,
                                         name_only=not found), sender, now)
        m = re.fullmatch(r"(?:at|@)\s+(?P<loc>(?!\d)(?!noon\b|midnight\b).+)", t, re.I)
        if m:
            return self._propose(replace(d, location=m["loc"].strip(), places=(), looked=False, name_only=False),
                                 sender, now)
        if re.fullmatch(r"(?:yes,? )?(?:we're |we are |i'm |im )?(?:staying (?:over|the night|overnight)|overnight|"
                        r"getting a hotel|need a hotel|find (?:a |us a )?hotels?|hotels?)", t, re.I) and d.place:
            found = self.lodging.near((d.place.lat, d.place.lon), now)
            return self._propose(replace(d, overnight=True, hotels=tuple(found or ()), undecided=False), sender, now)
        if _UNSURE.fullmatch(t) and d.place and not d.hotel_only:
            return self._propose(replace(d, overnight=None, hotels=(), hotel=None, undecided=True), sender, now)
        if re.fullmatch(r"(?:it's a |its a |just a )?day trip|(?:we're |were )?not staying|no hotel|"
                        r"(?:we're |were )?(?:driving|coming) (?:back|home)", t, re.I):
            return self._propose(replace(d, overnight=False, hotels=(), hotel=None, undecided=False), sender, now)
        m = re.fullmatch(r"(?:we )?booked (?:the |#|number )?(?P<n>[1-9])|(?:we )?(?:booked|got|are at|'re at|"
                         r"re staying at|'re staying at) (?:a room at |a room |the )?(?P<name>.+)", t, re.I)
        if m and d.overnight is not False and d.place is not None and (not d.key or d.hotel_only):
            venue = (d.place.lat, d.place.lon)
            pick = None
            if m["n"]:
                if int(m["n"]) <= len(d.hotels):
                    pick = d.hotels[int(m["n"]) - 1]
                else:
                    return self._propose(replace(d, note="There's no hotel list to pick from yet; reply “booked” "
                                                         "plus the hotel's name."), sender, now)
            else:
                name = m["name"].strip()
                pick = next((h for h in d.hotels if name.lower() in h.name.lower()), None)
                if pick is None:
                    bits = [b.strip() for b in d.place.address.split(",") if b.strip()]
                    city = bits[1] if len(bits) > 1 else d.place.name
                    near = [x for x in self.places.lookup(f"{name} in {city}", now)
                            if km(venue, (x.lat, x.lon)) <= 10] or \
                           [x for x in self.places.lookup(name, now) if km(venue, (x.lat, x.lon)) <= 10]
                    pick = from_place(near[0], venue) if near else None
                if pick is None:
                    return self._propose(replace(d, note=f"I couldn't find “{name}” near {d.place.name}; "
                                                         "reply with the hotel's street address?"), sender, now)
            return self._propose(replace(d, hotel=pick, overnight=True, note="", undecided=False), sender, now)
        rest, door = doors_.find(t)
        if door is not None and not rest:
            return self._propose(replace(d, doors=door, no_doors=False), sender, now)
        if re.fullmatch(r"(?:no|drop the|remove the) doors(?: time)?", t, re.I):
            return self._propose(replace(d, doors=None, no_doors=True), sender, now)
        if re.fullmatch(r"(?:we're |were |it's |its )?(?:seated|reserved seats?|reserved seating|assigned seats?)", t, re.I):
            return self._propose(replace(d, seated=True), sender, now)
        if re.fullmatch(r"(?:it's |its )?(?:general admission|ga|standing(?: room)?)", t, re.I):
            return self._propose(replace(d, seated=False), sender, now)
        if re.fullmatch(r"(?:no|without a|remove the) location", t, re.I):
            return self._propose(replace(d, location="", places=(), name_only=False), sender, now)
        bare = re.fullmatch(r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)?", t, re.I)
        parsed = strip_when("x at " + t if bare else "x " + t, now, events=True)
        if parsed is None or parsed[0] != "x" or parsed[1].empty:
            return None
        return self._propose(replace(d, when=evening(d.when.merge(parsed[1]), d.title, d.doors, t)), sender, now)

    def _event(self, d: Draft, key: str, now: datetime) -> CalEvent | None:
        span = times(d, now)
        if isinstance(span, str):
            return None
        start, end = span
        p = d.place
        door = None if d.when.all_day else doors_.at(d.doors, start)
        return CalEvent(key=key, title=self.full_title(d), start=start, end=end,
                        location=p.location if p is not None else d.location,
                        description=doors_.description(door, d.seated and door is not None, d.parking),
                        all_day=d.when.all_day,
                        alarm_minutes=None if d.when.all_day else ALARM_MINUTES,
                        geo=(p.lat, p.lon) if p is not None else d.geo)

    def _commit(self, d: Draft, now: datetime) -> str:
        if d.hotel_only:
            prefix = "[dry run] " if self.actor.dry_run else ""
            if d.hotel is not None:
                e = self._event(d, d.key, now)
                msg = self._commit_stay(d, e, now).replace("\n🏨 And ", "🏨 Added your stay at ")
            else:
                msg = f"🚗 Day trip for **{self.full_title(d)}**, no hotel."
            return prefix + msg + self._check_off_decide(d, now)
        key = d.key or f"chat-{uuid.uuid4().hex[:12]}"
        e = self._event(d, key, now)
        if e is None:
            return "Something's missing from that event; start again?"
        prefix = "[dry run] " if self.actor.dry_run else ""
        if self.actor.dry_run:
            self.actor.run(f"calendar {'move' if d.key else 'add'} {e.title!r} {e.start:%Y-%m-%d %H:%M}", lambda: None)
        else:
            door = None if e.all_day else doors_.at(d.doors, e.start)
            self.store.chat_event_save(key, e.title, e.start, e.end, e.all_day, e.location, now, geo=e.geo,
                                       doors=door, seated=d.seated and door is not None, parking=d.parking)
            if not self._write(lambda: self.calendar.put(e, now)):
                return (f"Saved **{e.title}**, but the calendar didn't answer, so I'll keep trying and it'll "
                        "land on the next sync that gets through (I retry every 15 minutes).")
        when = describe(e.start, e.end, e.all_day, e.location)
        if d.key:
            return f"{prefix}📅 Moved **{e.title}** to {when}."
        alert = "" if e.all_day else " Your phone will alert you an hour before."
        stay = self._commit_stay(d, e, now) if d.hotel is not None else ""
        if d.undecided and d.hotel is None and not e.all_day:
            due = self._decide_by(e.start.date(), now)
            self.todos.add(self._decide_title(d, e.start), due, now)
            stay += (f"\n🏨 Added a to-do “{self._decide_title(d, e.start)}” due {due:%a %b %-d}; I'll remind you. "
                     f"When you've decided, say “hotels for {d.title}” or “day trip for {d.title}”.")
        return f"{prefix}📅 Added **{e.title}** to the calendar: {when}.{alert}{stay}"

    def _commit_stay(self, d: Draft, show: CalEvent, now: datetime) -> str:
        h = d.hotel
        ci, co = self._stay_times(show.start)
        title = f"🏨 {h.name}" if d.shared else self.full_title(replace(d, title=f"🏨 {h.name}"))
        e = CalEvent(key=f"chat-{uuid.uuid4().hex[:12]}", title=title, start=ci, end=co, location=h.location,
                     description=doors_.description(None), alarm_minutes=ALARM_MINUTES, geo=(h.lat, h.lon))
        if self.actor.dry_run:
            self.actor.run(f"calendar add {e.title!r} {e.start:%Y-%m-%d %H:%M}", lambda: None)
        else:
            self.store.chat_event_save(e.key, e.title, e.start, e.end, False, e.location, now, geo=e.geo)
            self._write(lambda: self.calendar.put(e, now))
        return f"\n🏨 And **{h.name}**: check in {ci:%a %b %-d %-I %p}, out {co:%a %b %-d %-I %p}."

    def _write(self, fn) -> bool:
        try:
            self.actor.run("write the bot calendar", fn)
            return True
        except Exception as exc:
            logger.warning("calendar write failed: %s", type(exc).__name__)
            self.store.set_meta("last_calsync", "")
            return False


    def _find(self, what: str, now: datetime) -> list[dict]:
        words = [w for w in re.findall(r"[a-z0-9']+", what.lower()) if w not in _STOP]
        if not words:
            return []
        rows = [r for r in self.store.chat_events() if datetime.fromisoformat(r["end_at"]) >= now]
        return [r for r in rows if all(w in r["title"].lower() for w in words)]

    def _choose(self, rows: list[dict], sender: str, now: datetime, act, verb: str) -> str:
        if len(rows) == 1:
            return act(rows[0])
        rows = rows[:5]
        self.pending[sender] = self.Pending("choose", now + self.pending_for, count=len(rows),
                                            run=lambda i: act(rows[i - 1]))
        lines = "\n".join(f"{n}. {r['title']} ({datetime.fromisoformat(r['start_at']):%a %b %-d %-I:%M %p})"
                          for n, r in enumerate(rows, 1))
        return f"Which one should I {verb}?\n{lines}"

    def _cancel(self, t: str, sender: str, now: datetime) -> tuple[str, str] | None:
        m = _CANCEL.fullmatch(t)
        if not m:
            return None
        skip = m["verb"].lower() == "skip"
        if skip:
            parsed = strip_when(m["what"], now, events=True)
            if parsed is None or not parsed[0] or parsed[1].day is None:
                return None
        ic, theirs = self._household_find(m["what"], now)
        rows = ([] if skip else self._find(m["what"], now)) + ic
        if not rows:
            return (self._not_yours(theirs), "cancel") if theirs else None

        def ask(r: dict) -> str:
            if _is_household(r):
                return self._household_cancel(r, sender, now, one=skip)
            start = datetime.fromisoformat(r["start_at"])
            self.pending[sender] = self.Pending("confirm", now + self.pending_for,
                                                run=lambda _: self._do_cancel(r, now))
            return f"Cancel **{r['title']}** ({start:%a %b %-d %-I:%M %p})? (yes / no)"
        return self._choose(rows, sender, now, ask, "cancel"), "cancel"

    def _do_cancel(self, r: dict, now: datetime) -> str:
        if self.actor.dry_run:
            self.actor.run(f"calendar cancel {r['title']!r}", lambda: None)
            return f"[dry run] Would cancel **{r['title']}**."
        self.store.chat_event_cancel(r["key"], now)
        ok = self._write(lambda: self.calendar.delete(r["key"]))
        return f"🗑️ Cancelled **{r['title']}**." + ("" if ok else " (It'll leave the calendar on the next sync.)")

    def _move(self, t: str, sender: str, now: datetime) -> tuple[str, str] | None:
        pencil = _PENCIL.fullmatch(t)
        if pencil:
            t = f"move {pencil['what']} to {pencil['when']}"
        tentative = bool(pencil) or bool(_TENTATIVE.search(t))
        if tentative:
            t = _TENTATIVE.sub(" ", t).strip()
        m = _MOVE.fullmatch(t)
        if not m:
            return None
        ic, theirs = self._household_find(m["what"], now)
        rows = self._find(m["what"], now) + ic
        if not rows:
            return (self._not_yours(theirs), "move") if theirs else None
        bare = re.fullmatch(r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)?", m["when"].strip(), re.I)
        parsed = strip_when(("x at " if bare else "x ") + m["when"].strip(), now, events=True)
        if parsed is None or parsed[0] != "x" or parsed[1].empty:
            return None
        new = parsed[1]

        weekday_only = bool(_WEEKDAY_ONLY.fullmatch(m["when"].strip()))

        def propose(r: dict) -> str:
            if _is_household(r):
                return self._household_move(r, new, sender, now, weekday_only, tentative)
            start, end = datetime.fromisoformat(r["start_at"]), datetime.fromisoformat(r["end_at"])
            person = self.config.calendar_sync.chat_person
            title, shared = r["title"], True
            if person and title.startswith(f"{person}: "):
                title, shared = title[len(person) + 2:], False
            old = When(day=start.date(), all_day=bool(r["all_day"]),
                       at=None if r["all_day"] else start.time(), length=None if r["all_day"] else end - start)
            moved = old.merge(new)
            if r["doors_at"] or doors_.SHOW.search(title):
                moved = evening(moved, title, r["doors_at"], m["when"])
            geo = (r["lat"], r["lon"]) if r["lat"] is not None else None
            door = datetime.fromisoformat(r["doors_at"]).time() if r["doors_at"] else None
            return self._propose(Draft(title, shared, moved, r["location"] or "", key=r["key"], looked=True,
                                       geo=geo, doors=door, seated=bool(r["seated"]), parking=r["parking"] or ""),
                                 sender, now)
        return self._choose(rows, sender, now, propose, "move"), "move"


    def _household_on(self) -> bool:
        h = getattr(self.config.calendar_sync, "household", None)
        return bool(h and h.enabled and h.ha_entity)

    def _household_events(self, now: datetime) -> list[dict]:
        ha = self.ha
        if ha is None or not hasattr(ha, "calendar_events"):
            from .collectors.ha import HomeAssistant
            ha = HomeAssistant(self.config.home_assistant, self.config.tz)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return ha.calendar_events(self.config.calendar_sync.household.ha_entity, start, start + timedelta(days=60))

    def _household_find(self, what: str, now: datetime, tentative: bool = False) -> tuple[list[dict], list[str]]:
        if not self._household_on():
            return [], []
        day = None
        parsed = strip_when(what, now, events=True)
        if parsed is not None and parsed[0] and parsed[1].day is not None:
            what, day = parsed[0], parsed[1].day
        words = [w for w in re.findall(r"[a-z0-9']+", what.lower()) if w not in _STOP]
        if not words:
            return [], []
        from .calwriter import UID_DOMAIN
        from .collectors import classify
        from .collectors.ha import parse_ha_event
        try:
            found = self._household_events(now)
        except Exception as exc:
            logger.warning("Household read failed: %s", type(exc).__name__)
            return [], []
        prefixes = getattr(self.config, "person_prefixes", None) or {"sam": "Sam", "alex": "Alex"}
        me = self.config.calendar_sync.chat_person
        repeats = Counter(e.get("uid") for e in found)
        rows, theirs = [], []
        for e in found:
            uid, summary = e.get("uid") or "", e.get("summary", "")
            if not uid or uid.endswith("@" + UID_DOMAIN) or not all(w in summary.lower() for w in words):
                continue
            start, end, all_day = parse_ha_event(e, self.config.tz)
            end = end or start + timedelta(hours=1)
            if end < now or (day is not None and start.date() != day):
                continue
            _, person, _ = classify(summary, prefixes)
            if person is not None and person != me:
                theirs.append(summary)
                continue
            rows.append({"src": "household", "title": summary, "start_at": start.isoformat(),
                         "end_at": end.isoformat(), "all_day": all_day, "location": e.get("location", ""),
                         "uid": uid, "rid": e.get("recurrence_id") or "",
                         "recurring": bool(e.get("recurrence_id")) or repeats[uid] > 1})
        if tentative:
            rows = [r for r in rows if r["title"].lstrip().startswith("❔")]
        rows.sort(key=lambda r: r["start_at"])
        seen: set[str] = set()
        rows = [r for r in rows if not (r["uid"] in seen or seen.add(r["uid"]))]
        return rows, theirs

    @staticmethod
    def _not_yours(titles: list[str]) -> str:
        return (f"**{titles[0]}** is Sam's, so I'll leave it alone; she (or you) can change it in "
                "Apple Calendar.")

    def _one_or_all(self, r: dict, sender: str, now: datetime, verb: str, then) -> str:
        if not r["recurring"]:
            return then(False)
        day = datetime.fromisoformat(r["start_at"])
        self.pending[sender] = self.Pending("choose", now + self.pending_for, count=2, words=dict(_ONE_OR_ALL),
                                            run=lambda i: then(i == 2))
        return (f"**{r['title']}** repeats. {verb.capitalize()} just {day:%a %b %-d}'s (1), "
                f"or every one (2)?")

    def _when_text(self, r: dict) -> str:
        start = datetime.fromisoformat(r["start_at"])
        return f"{start:%a %b %-d}" + ("" if r["all_day"] else f" {start:%-I:%M %p}")

    def _household_cancel(self, r: dict, sender: str, now: datetime, one: bool = False) -> str:
        def confirm(series: bool) -> str:
            what = f"every **{r['title']}**" if series else f"**{r['title']}** ({self._when_text(r)})"
            self.pending[sender] = self.Pending("confirm", now + self.pending_for,
                                                run=lambda _: self._household_apply(r, now, "cancel", series))
            return f"Cancel {what}? (yes / no)"
        return confirm(False) if one else self._one_or_all(r, sender, now, "cancel", confirm)

    def _holiday_day(self, day: date) -> bool:
        from . import holidays
        if not holidays.settings(self.config).enabled:
            return False
        return day in holidays.days_off(holidays.between(day - timedelta(days=7), day + timedelta(days=7),
                                                         self.config))

    def _household_move(self, r: dict, new: When, sender: str, now: datetime, weekday_only: bool = False,
                        tentative: bool = False) -> str:
        start, end = datetime.fromisoformat(r["start_at"]), datetime.fromisoformat(r["end_at"])
        holiday = self._holiday_day(start.date())
        if weekday_only and new.day is not None:
            shift = (new.day.weekday() - start.weekday()) % 7
            new = replace(new, day=start.date() + timedelta(days=shift if shift <= 3 else shift - 7))
        old = When(day=start.date(), all_day=bool(r["all_day"]),
                   at=None if r["all_day"] else start.time(), length=None if r["all_day"] else end - start)
        span = times(Draft(r["title"], True, old.merge(new)), now)
        if isinstance(span, str):
            return span
        ns, ne = span

        def confirm(series: bool) -> str:
            pencil = not series and (tentative or holiday)
            if series:
                what = f"every **{r['title']}** by the same amount (this one: {self._when_text(r)} → " \
                       f"{describe(ns, ne, bool(r['all_day']), '')})"
            else:
                what = f"**{r['title']}** ({self._when_text(r)}) to {describe(ns, ne, bool(r['all_day']), '')}"
            self.pending[sender] = self.Pending("confirm", now + self.pending_for,
                                                run=lambda _: self._household_apply(r, now, "move", series,
                                                                                 start=ns, end=ne, tentative=pencil))
            return f"Move {what}" + (", pencilled in" if pencil else "") + "? (yes / no)"
        return self._one_or_all(r, sender, now, "move", confirm)

    def _relocate(self, t: str, sender: str, now: datetime) -> tuple[str, str] | None:
        m = _PLACE_SET.match(t) or _PLACE_ADD.match(t)
        if not m:
            m = _PLACE_IS.match(t)
            if not m or _TIME_ONLY.fullmatch(m["loc"].strip()):
                return None
        what, loc = m["what"].strip(), m["loc"].strip().rstrip(".")
        ic, theirs = self._household_find(what, now)
        rows = self._find(what, now) + ic
        if not rows:
            return (self._not_yours(theirs), "relocate") if theirs else None

        def act(r: dict) -> str:
            if not _is_household(r):
                start, end = datetime.fromisoformat(r["start_at"]), datetime.fromisoformat(r["end_at"])
                person = self.config.calendar_sync.chat_person
                title, shared = r["title"], True
                if person and title.startswith(f"{person}: "):
                    title, shared = title[len(person) + 2:], False
                old = When(day=start.date(), all_day=bool(r["all_day"]), at=None if r["all_day"] else start.time(),
                           length=None if r["all_day"] else end - start)
                door = datetime.fromisoformat(r["doors_at"]).time() if r["doors_at"] else None
                return self._propose(Draft(title, shared, old, loc, key=r["key"], doors=door,
                                           seated=bool(r["seated"]), parking=r["parking"] or ""), sender, now)
            location, geo = loc, None
            if not re.search(r"\d", loc):
                hit = next(iter(self.places.lookup(loc, now)), None)
                if hit is not None:
                    location, geo = hit.location, (hit.lat, hit.lon)

            def confirm(series: bool) -> str:
                what = f"every **{r['title']}**" if series else f"**{r['title']}** ({self._when_text(r)})"
                self.pending[sender] = self.Pending(
                    "confirm", now + self.pending_for,
                    run=lambda _: self._household_apply(r, now, "place", series, location=location, geo=geo))
                return f"Set the place for {what} to 📍 {location}? (yes / no)"
            return self._one_or_all(r, sender, now, "change", confirm)
        return self._choose(rows, sender, now, act, "change"), "relocate"

    def _settle(self, t: str, sender: str, now: datetime) -> tuple[str, str] | None:
        m = _SETTLE.fullmatch(t)
        if not m:
            return None
        from .caledit import is_tentative
        rows, _ = self._household_find(m["what"] or m["what2"], now, tentative=True)
        rows = [r for r in rows if is_tentative(r["title"])]
        if not rows:
            return None
        def settle(r: dict) -> str:
            out = self._household_apply(r, now, "settle", False)
            if out.startswith("✅"):
                from . import heads
                state, day = heads.load(self.store), r["start_at"][:10]
                for k, v in state.items():
                    if k.startswith(f"{day}|tentative|"):
                        v["done"] = True
                heads.save(self.store, state, now.date())
            return out
        return self._choose(rows, sender, now, settle, "confirm"), "settle"

    def _household_apply(self, r: dict, now: datetime, action: str, series: bool, *, start=None, end=None,
                      location: str = "", geo=None, tentative: bool = False) -> str:
        from .caledit import Drift
        from .calwriter import Changed
        from .household import after_write
        item = {"title": r["title"], "action": action, "series": series, "all_day": bool(r["all_day"]),
                "recurring": bool(r["recurring"]), "rid": r["rid"], "occ_start": r["start_at"],
                "seen_location": r.get("location") or "",
                "start": start.isoformat() if start else None, "end": end.isoformat() if end else None,
                "location": location, "geo": list(geo) if geo else None, "tentative": tentative}
        label = _edit_label(item)
        if self.actor.dry_run:
            self.actor.run(f"household {action} {r['title']!r}", lambda: None)
            return f"[dry run] Would {action} {label} on the calendar."
        cal = self._household_calendar()
        try:
            self.actor.run(f"{action} an event on the Household calendar",
                           lambda: cal.edit(r["uid"], now, _edit_change(item, self.config.tz, now)))
        except Drift as exc:
            return f"{label} changed since I last looked ({exc}), so I left it alone. Ask again if you still want it."
        except Changed:
            return f"{label} was just changed, so I left it alone. Ask again and I'll start from the new version."
        except Exception as exc:
            logger.warning("Household edit failed: %s", type(exc).__name__)
            return f"I couldn't change {label} just now (Nextcloud didn't answer); it's unchanged. Try again in a bit."
        after_write(self.config, self.store)
        return _edit_done(item, describe)

    def _household_calendar(self):
        if getattr(self, "_household_cal", None) is None:
            from .household import household_calendar
            self._household_cal = household_calendar(self.config)
        return self._household_cal


def _edit_label(item: dict) -> str:
    return f"every **{item['title']}**" if item["series"] else f"**{item['title']}**"


def _edit_change(item: dict, tz, now: datetime):
    from . import caledit as ed
    occ = datetime.fromisoformat(item["occ_start"])
    if occ.tzinfo is None:
        occ = occ.replace(tzinfo=tz)
    rid = None
    if item["recurring"]:
        rid = datetime.fromisoformat(item["rid"]) if item["rid"] else occ
        if item["all_day"]:
            rid = rid.date()
        elif rid.tzinfo is None:
            rid = rid.replace(tzinfo=tz)
    start = datetime.fromisoformat(item["start"]) if item.get("start") else None
    end = datetime.fromisoformat(item["end"]) if item.get("end") else None
    if item["all_day"] and start is not None:
        start, end = start.date(), end.date()

    def change(cal) -> bool:
        ed.check(cal, rid, occ, item.get("seen_location", ""))
        if item["action"] == "cancel":
            return ed.cancel(cal, now, rid=rid, series=item["series"])
        if item["action"] == "move":
            ed.move(cal, now, start=start, end=end, rid=rid, occ_start=occ, series=item["series"],
                    tentative=bool(item.get("tentative")))
        elif item["action"] == "settle":
            ed.settle(cal, now, rid=rid)
        else:
            ed.set_location(cal, now, item["location"], tuple(item["geo"]) if item.get("geo") else None,
                            rid=rid, series=item["series"])
        return False
    return change


def _edit_done(item: dict, describe_) -> str:
    if item["action"] == "cancel":
        return f"🗑️ Cancelled {_edit_label(item)}."
    if item["action"] == "settle":
        from .caledit import untentative
        return f"✅ **{untentative(item['title'])}** is confirmed."
    if item["action"] == "move":
        start, end = datetime.fromisoformat(item["start"]), datetime.fromisoformat(item["end"])
        when = describe_(start, end, item['all_day'], '')
        if item.get("tentative"):
            from .caledit import untentative
            name = untentative(item["title"])
            short = re.sub(r"^\w+ [-–:] ?", "", name).lower()
            return f"📅 Pencilled **{name}** in for {when}. Say “confirm {short}” once it's settled."
        return f"📅 Moved {_edit_label(item)} to {when}."
    return f"📍 {_edit_label(item)} is now at {item['location']}."

