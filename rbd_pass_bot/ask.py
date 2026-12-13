'Calendar questions in chat ("what\'s on this weekend?", "when\'s the next game?"), read-only from the merged calendars and a followed team\'s schedule, with follow-ups like "where is it?" and "remind me an hour before".'
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from .models import Event

logger = logging.getLogger(__name__)

CONTEXT_FOR = timedelta(minutes=10)
CACHE_FRESH = timedelta(minutes=30)
FETCH_CACHE_FOR = timedelta(minutes=10)
FEED_CACHE_FOR = timedelta(hours=6)
NEXT_DAYS = 90
WORK_END = time(17, 0)
DAY_OFF_EVENING = time(12, 0)
OFF_EARLY = timedelta(minutes=30)
LATE = time(3, 0)

_FILLER = {"the", "a", "an", "my", "our", "his", "her", "their", "this", "that", "next", "on", "for", "of"}
_SOFT = {"game", "play", "playing", "plays", "appointment", "appt", "reservation", "thing", "event", "party", "show", "concert"}
_SPORT = {"game", "hockey", "baseball", "football", "basketball", "match"}
_SPORT_EMOJI = ("🏒", "⚾", "🏈", "🏀", "⚽")

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_DAY = r"(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?"
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_PART = r"(?:\s+(?P<part>night|evening|morning|afternoon))?"
_WINDOW = re.compile(
    r"(?:^|\s)(?:(?:on|for|this|in the|during the)\s+)?"
    r"(?P<w>tonight|tonite|today|this (?:evening|morning|afternoon)|tomorrow" + _PART.replace("part", "tpart")
    + r"|(?:this |the )?weekend|this week|next week"
    + r"|(?:this |next )?(?P<day>" + _DAY + r")" + _PART
    + r"|(?P<mo>\d{1,2})/(?P<d>\d{1,2})"
    + r"|(?P<mon>" + "|".join(_MONTHS) + r")[a-z]*\.?\s+(?P<md>\d{1,2})(?:st|nd|rd|th)?)$")


@dataclass
class Window:
    start: datetime
    end: datetime
    label: str


@dataclass
class Question:
    kind: str
    subject: str = ""
    when: str = ""
    who: str = ""
    next: bool = False


@dataclass
class Context:
    event: Event
    question: Question
    expires: datetime
    from_feed: bool = False


def _day_word(w: str) -> int:
    return next(i for i, d in enumerate(DAYS) if d.startswith(w[:3]))


def evening_starts(d: date, config=None) -> time:
    if d.weekday() < 5:
        off = False
        if config is not None and getattr(getattr(config, "holidays", None), "enabled", False):
            from . import holidays
            off = any(h.off for h in holidays.between(d, d, config))
        if not off:
            hours = getattr(getattr(config, "music", None), "work_hours", None)
            end = hours[1] if hours else WORK_END
            return (datetime.combine(d, end) - OFF_EARLY).time()
    return DAY_OFF_EVENING


def _evening(d: date, tz, config=None) -> tuple[datetime, datetime]:
    return (datetime.combine(d, evening_starts(d, config), tz),
            datetime.combine(d + timedelta(days=1), LATE, tz))


def _part(d: date, part: str | None, tz, config=None) -> tuple[datetime, datetime]:
    if part in ("night", "evening"):
        return _evening(d, tz, config)
    if part == "morning":
        return datetime.combine(d, time(0), tz), datetime.combine(d, time(12), tz)
    if part == "afternoon":
        return datetime.combine(d, time(12), tz), datetime.combine(d, time(17), tz)
    return datetime.combine(d, time(0), tz), datetime.combine(d + timedelta(days=1), time(0), tz)


def _nice_day(d: date, today: date) -> str:
    days = (d - today).days
    if days == 0:
        return "today"
    if days == 1:
        return "tomorrow"
    if 1 < days < 7:
        return d.strftime("%A")
    return d.strftime("%a %b %-d")


def split_when(text: str, now: datetime, config=None) -> tuple[str, Window | None]:
    m = _WINDOW.search(text)
    if not m:
        return text, None
    rest = text[:m.start()].strip()
    w = m["w"]
    tz, today = now.tzinfo, now.date()
    if w in ("tonight", "tonite", "this evening"):
        s, e = _evening(today, tz, config)
        return rest, Window(max(s, now - timedelta(hours=1)) if now > s else s, e, "tonight")
    if w == "today":
        return rest, Window(now - timedelta(hours=1), datetime.combine(today + timedelta(days=1), time(0), tz), "today")
    if w in ("this morning", "this afternoon"):
        s, e = _part(today, w.split()[1], tz)
        return rest, Window(s, e, w)
    if w.startswith("tomorrow"):
        part = m["tpart"]
        s, e = _part(today + timedelta(days=1), part, tz, config)
        return rest, Window(s, e, f"tomorrow {part}" if part else "tomorrow")
    if w.endswith("weekend"):
        fri = today + timedelta(days=(4 - today.weekday()) % 7) if today.weekday() <= 4 else \
            today - timedelta(days=today.weekday() - 4)
        s = max(_evening(fri, tz, config)[0], now - timedelta(hours=1))
        return rest, Window(s, datetime.combine(fri + timedelta(days=3), time(0), tz), "this weekend")
    if w == "this week":
        end = today + timedelta(days=7 - today.weekday())
        return rest, Window(now - timedelta(hours=1), datetime.combine(end, time(0), tz), "this week")
    if w == "next week":
        mon = today + timedelta(days=7 - today.weekday())
        return rest, Window(datetime.combine(mon, time(0), tz),
                            datetime.combine(mon + timedelta(days=7), time(0), tz), "next week")
    if m["day"]:
        n = _day_word(m["day"].lower())
        ahead = (n - today.weekday()) % 7
        if w.startswith("next ") and ahead == 0:
            ahead = 7
        d = today + timedelta(days=ahead)
        s, e = _part(d, m["part"], tz, config)
        if d == today:
            s = max(s, now - timedelta(hours=1))
        label = DAYS[n].capitalize() + (f" {m['part']}" if m["part"] else "")
        return rest, Window(s, e, "tonight" if d == today and m["part"] in ("night", "evening") else
                            ("today" if d == today and not m["part"] else label))
    if m["mo"] or m["mon"]:
        mo = int(m["mo"]) if m["mo"] else _MONTHS.index(m["mon"][:3]) + 1
        day = int(m["d"] or m["md"])
        try:
            d = date(today.year, mo, day)
        except ValueError:
            return text, None
        if d < today - timedelta(days=30):
            d = d.replace(year=d.year + 1)
        s, e = _part(d, None, tz)
        return rest, Window(s, e, d.strftime("%a %b %-d"))
    return text, None


_FORMS: list[tuple[str, re.Pattern]] = [
    ("time", re.compile(r"^(?:what time|when) (?:is|does|do|'s|are) (?:the )?(?P<next>next )?(?P<s>.+?)"
                        r"(?: (?:start|begin|starting|kick off|kicking off|tip off|drop))?$")),
    ("time", re.compile(r"^(?:what time|when)(?:'s| is|s) (?:the )?(?P<next>next )?(?P<s>.+)$")),
    ("time", re.compile(r"^whens (?:the )?(?P<next>next )?(?P<s>.+)$")),
    ("time", re.compile(r"^what time(?: is| are)? (?:the )?(?P<s>.+?) (?:at|start|starting)$")),
    ("place", re.compile(r"^where(?:'s| is|s| are) (?:the )?(?P<next>next )?(?P<s>.+?)(?: at| going to be| happening)?$")),
    ("list", re.compile(r"^what(?:'s| is|s) (?:on|happening|going on|planned|up)(?: for)?(?P<w> .+)$")),
    ("list", re.compile(r"^what(?:'s| is|s) (?:on )?(?:my|our|the) (?:schedule|calendar|day|plan|plans)"
                        r"(?: look(?:ing)? like)?(?P<w> .+)?$")),
    ("list", re.compile(r"^(?:do|did|will) (?:we|i) have (?:anything|plans|something|stuff)(?: going on| planned| on)?"
                        r"(?P<w> .+)$")),
    ("list", re.compile(r"^(?:is there |are there )?(?:anything|any plans|something)(?: going on| happening| planned| on)?"
                        r"(?P<w> .+)$")),
    ("list", re.compile(r"^(?:are we|am i) (?:doing anything|busy|free)(?P<w> .+)$")),
    ("busy", re.compile(r"^(?:is|does) (?P<who>[a-z]+) (?:busy|free|doing anything|have anything|working)(?P<w> .+)$")),
    ("busy", re.compile(r"^what (?:does|do|is) (?P<who>[a-z]+) (?:have|doing)(?: going on| planned)?(?P<w> .+)$")),
]
_NOT_SUBJECT = re.compile(
    r"^(?:it|that|this|playing|on|the time|the weather|the thermostat|the temp(?:erature)?|my (?:order|package|packages)"
    r"|(?:the )?(?:packages?|order)|.*'s birthday|.*'s (?:address|number|email|phone)|.*\b(?:birthday|bday)"
    r"|the next song|next|the next one|up next)$")


def parse(text: str, now: datetime, people: dict[str, str] | None = None, config=None) -> Question | None:
    people = people or {}
    from .commands import normalize
    t = normalize(text)
    t = re.sub(r"\b(?:again|exactly|do you know)\b", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    for kind, rx in _FORMS:
        m = rx.match(t)
        if not m:
            continue
        g = m.groupdict()
        if kind in ("list", "busy"):
            when = (g.get("w") or "").strip()
            if when:
                rest, win = split_when(" " + when, now, config)
                if win is None or rest.strip():
                    return None
            elif kind == "busy":
                return None
            who = (g.get("who") or "").lower()
            if kind == "busy" and who not in people and who not in ("i", "we"):
                return None
            return Question(kind, when=when, who=people.get(who, ""))
        rest, win = split_when(g["s"], now, config)
        when = g["s"][len(rest):].strip() if win else ""
        subject = re.sub(r"\s+(?:at|on|for|start|starts|starting|begin|begins|kick off|tip off|open)$", "",
                         rest).strip()
        if not subject or _NOT_SUBJECT.match(subject):
            return None
        return Question(kind, subject=subject, when=when, next=bool(g.get("next")))
    return None


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower().replace("'s", "").replace("’s", ""))


def _near(a: str, b: str) -> bool:
    from .todos import _near as near
    return near(a, b)


def subject_words(subject: str, aliases: dict[str, str]) -> tuple[list[list[str]], bool]:
    s = " " + " ".join(_words(subject)) + " "
    for k, v in sorted(aliases.items(), key=lambda kv: -len(kv[0])):
        s = s.replace(f" {' '.join(_words(k))} ", f" {' '.join(_words(v))} ")
    words = s.split()
    sport = any(w in _SPORT for w in words)
    strict = [w for w in words if w not in _FILLER] or words
    loose = [w for w in strict if w not in _SOFT]
    tries = [strict]
    if loose != strict and (loose or sport):
        tries.append(loose)
    return tries, sport


def matches(ev: Event, want: list[str], sport: bool) -> bool:
    if not want:
        return sport and ev.title.lstrip("❔ ").startswith(_SPORT_EMOJI)
    have = set(_words(f"{ev.title} {ev.person or ''}"))
    return all(w in have or any(_near(w, h) or (len(w) >= 3 and h.startswith(w)) for h in have) for w in want)


class Calendar:
    _lock = threading.Lock()
    _last: dict = {}

    @classmethod
    def remember(cls, events: list[Event], failed: dict[str, str], now: datetime, days: int) -> None:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        with cls._lock:
            cls._last = {"at": now, "start": start, "end": start + timedelta(days=days),
                         "events": list(events), "failed": dict(failed)}

    def __init__(self, config, *, fetch=None):
        self.config = config
        self._fetch = fetch or self._ha_fetch
        self._fetched: tuple[datetime, datetime, datetime, list[Event]] | None = None

    def _ha_fetch(self, start: datetime, end: datetime) -> list[Event]:
        from .collectors import merge_events, to_event
        from .collectors.ha import HomeAssistant
        ha = HomeAssistant(self.config.home_assistant, self.config.tz)
        return merge_events([to_event(r, entity, self.config) for entity, r in ha.events(start, end)])

    def events(self, start: datetime, end: datetime, now: datetime) -> tuple[list[Event], str]:
        with self._lock:
            last = dict(self._last)
        if last and now - last["at"] <= CACHE_FRESH and last["start"] <= start and end <= last["end"]:
            evs = last["events"]
            missing = [n for n in last["failed"] if n in ("Home Assistant calendars", "iCloud")]
            note = f"({' and '.join(missing)} didn't load last time, so this may be missing events.)" if missing else ""
        else:
            f = self._fetched
            if f and now - f[0] <= FETCH_CACHE_FOR and f[1] <= start and end <= f[2]:
                evs = f[3]
            else:
                lo = min(start, now.replace(hour=0, minute=0, second=0, microsecond=0))
                evs = self._fetch(lo, end)
                self._fetched = (now, lo, end, evs)
            icloud = getattr(getattr(self.config, "icloud", None), "enabled", False)
            note = "(I only checked the Nextcloud calendars for this, not iCloud.)" if icloud else ""
        out = [e for e in evs if e.start < end and (e.end or e.start + timedelta(hours=1)) > start
               and not e.birthday]
        return sorted(out, key=lambda e: e.start), note


def _clock(dt: datetime) -> str:
    return dt.strftime("%-I:%M %p")


def _place(ev: Event) -> str:
    return (ev.location or "").split("\n")[0].strip()


def _one_line(ev: Event, today: date, *, day: bool = False) -> str:
    when = "all day" if ev.all_day else _clock(ev.start)
    if day:
        when = f"{_nice_day(ev.start.date(), today)} {when}" if not ev.all_day else \
            f"{_nice_day(ev.start.date(), today)} (all day)"
    where = f", {_place(ev)}" if _place(ev) else ""
    return f"{when} {ev.label()}{where}"


def _when_phrase(ev: Event, now: datetime) -> str:
    d = _nice_day(ev.start.date(), now.date())
    if ev.all_day:
        return f"{d} (all day)" if d in ("today", "tomorrow") else f"on {d} (all day)"
    if d == "today" and ev.start.time() >= WORK_END:
        d = "tonight"
    on = "" if d in ("today", "tonight", "tomorrow") else "on "
    return f"{on}{d} at {_clock(ev.start)}"


def _bold(ev: Event) -> str:
    who = f" ({ev.person})" if ev.person else ""
    return f"**{ev.title}**{who}"


def describe(ev: Event, kind: str, now: datetime, extras: list[str] | None = None) -> str:
    place = _place(ev)
    if kind == "place":
        if place:
            line = f"📍 {_bold(ev)} is at {place} ({_when_phrase(ev, now)})."
        else:
            return f"{_bold(ev)} ({_when_phrase(ev, now)}) has no location on the calendar."
    else:
        line = f"{_bold(ev)} is {_when_phrase(ev, now)}" + (f", at {place}" if place else "") + "."
        if not ev.all_day and ev.end and kind == "time" and (ev.end - ev.start) >= timedelta(minutes=30):
            line += f" Until {_clock(ev.end)}."
    if extras:
        line += " " + " ".join(extras)
    return line


_FOLLOW = [
    ("place", re.compile(r"^(?:and )?where(?:'s| is|s)?(?: it| that| that at| it at)?(?: again)?$")),
    ("time", re.compile(r"^(?:and )?(?:what time|when)(?:'s| is|s| does)?(?: it| that)?(?: start| begin| again)?$")),
    ("doors", re.compile(r"^(?:and )?when do (?:the )?doors open$|^(?:what time are )?doors$")),
    ("drive", re.compile(r"^(?:and )?how (?:long|far)(?: will it take| is it| does it take)?(?: to get| to drive)?"
                         r"(?: there| to it)?$")),
    ("remind", re.compile(r"^remind me (?:(?P<n>\d+|an?|one|two|half an?) (?P<unit>minutes?|mins?|hours?|hrs?) "
                          r"before(?: it| that)?|before(?: it| that)?|(?:about it|about that))$")),
    ("cancel", re.compile(r"^(?:cancel|delete|remove) (?:it|that)$")),
    ("move", re.compile(r"^(?:move|push|change) (?:it|that) (?P<rest>to .+)$")),
]
_AGAIN = re.compile(r"^(?:and|what about|how about|ok and|and what about) (?P<w>.+)$")
_NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "half a": 0.5, "half an": 0.5}


class AskChat:
    def __init__(self, config, store=None, *, calendar: Calendar | None = None, feed=None, ha=None):
        self.config = config
        self.store = store
        self.calendar = calendar or Calendar(config)
        self._feed = feed
        self._feed_cache: dict[str, tuple[datetime, list[dict]]] = {}
        self.ha = ha
        self.context: dict[str, Context] = {}
        self._asked: dict[str, Question] = {}

    @property
    def people(self) -> dict[str, str]:
        prefixes = getattr(self.config, "person_prefixes", None) or {}
        return {str(k).lower(): str(v) for k, v in prefixes.items()}

    @property
    def aliases(self) -> dict[str, str]:
        return getattr(getattr(self.config, "ask", None), "aliases", {}) or {}


    def handle(self, text: str, sender: str, now: datetime) -> tuple[str, str, list[Event] | None] | None:
        q = parse(text, now, self.people, self.config)
        if q is None:
            return None
        return self.answer(q, sender, now)

    def follow_up(self, text: str, sender: str, now: datetime) -> tuple | None:
        ctx = self.context.get(sender)
        if ctx is None or now > ctx.expires:
            self.context.pop(sender, None)
            return None
        from .commands import normalize
        t = normalize(text)
        for kind, rx in _FOLLOW:
            m = rx.match(t)
            if not m:
                continue
            ev = ctx.event
            ctx.expires = now + CONTEXT_FOR
            if kind in ("place", "time"):
                return "reply", describe(ev, kind, now, self._extras(ev, kind))
            if kind == "doors":
                doors = self._doors(ev)
                return "reply", (f"Doors for {_bold(ev)} open at {_clock(doors)}." if doors else
                                 f"I don't have a doors time for {_bold(ev)}. It starts at {_clock(ev.start)}.")
            if kind == "drive":
                return "reply", self._drive(ev)
            if kind == "remind":
                if ev.all_day:
                    return "rewrite", f"remind me about {self._bare(ev)} on {ev.start:%-m/%-d}"
                before = timedelta(hours=1)
                if m.groupdict().get("n"):
                    n = float(m["n"]) if m["n"].isdigit() else _NUM.get(m["n"], 1)
                    before = timedelta(minutes=n) if m["unit"].startswith("m") else timedelta(hours=n)
                at = ev.start - before if "before" in t else ev.start
                if at <= now:
                    return "reply", f"{_bold(ev)} starts at {_clock(ev.start)}, so that time has already passed."
                return "rewrite", f"remind me about {self._bare(ev)} on {at:%-m/%-d} at {at:%-I:%M %p}"
            if kind in ("cancel", "move") and ctx.from_feed:
                return "reply", f"{_bold(ev)} isn't on your calendar, so there's nothing to {kind}."
            if kind == "cancel":
                return "rewrite", f"cancel the {self._bare(ev)}"
            if kind == "move":
                return "rewrite", f"move the {self._bare(ev)} {m['rest']}"
        m = _AGAIN.match(t)
        w = m["w"] if m else t
        rest, win = split_when(" " + w, now, self.config)
        if win is not None and not rest.strip():
            q = Question(ctx.question.kind, ctx.question.subject, w, ctx.question.who)
            reply, action, choices = self.answer(q, sender, now)
            if choices:
                return "choose", reply, choices
            return "reply", reply
        return None

    def picked(self, sender: str, ev: Event, now: datetime) -> str:
        return self.pick(sender, self._asked.pop(sender, Question("time")), ev, now)

    def pick(self, sender: str, q: Question, ev: Event, now: datetime) -> str:
        self._hold(sender, ev, q, now)
        return describe(ev, q.kind, now, self._extras(ev, q.kind))


    def answer(self, q: Question, sender: str, now: datetime) -> tuple[str, str, list[Event] | None]:
        _, win = split_when(" " + q.when, now, self.config) if q.when else ("", None)
        if q.kind in ("list", "busy"):
            if win is None:
                win = Window(now - timedelta(hours=1),
                             datetime.combine(now.date() + timedelta(days=1), time(0), now.tzinfo), "today")
            evs, note = self.calendar.events(win.start, win.end, now)
            if q.who:
                evs = [e for e in evs if e.person in (q.who, None)]
            logger.info("ask/%s: %d events", q.kind, len(evs))
            return self._list(evs, win, q, now, note), q.kind, None

        tries, sport = subject_words(q.subject, self.aliases)

        def find(evs: list[Event]) -> list[Event]:
            for want in tries:
                hit = [e for e in evs if matches(e, want, sport)]
                if hit:
                    return hit
            return []

        if win is not None:
            if win.label == "today":
                win = Window(datetime.combine(now.date(), time(0), now.tzinfo), win.end, win.label)
            evs, note = self.calendar.events(win.start, win.end, now)
            found = find(evs)
        else:
            evs, note = self.calendar.events(now - timedelta(hours=1), now + timedelta(days=7), now)
            found = find(evs)
            if not found:
                evs, note = self.calendar.events(now - timedelta(hours=1), now + timedelta(days=NEXT_DAYS), now)
                found = find(evs)
        logger.info("ask/%s: %d matches", q.kind, len(found))
        if not found:
            game = self._feed_game(tries[-1], win, now)
            if game is not None:
                self._hold(sender, game, q, now, from_feed=True)
                return (f"Not on your calendar, but {_bold(game)} is {_when_phrase(game, now)}"
                        + (f", at {_place(game)}" if _place(game) else "") + ".", "feed", None)
            if win is not None:
                rest, _ = self.calendar.events(win.start, win.end, now)
                head = f"I don't see “{q.subject}” {win.label}."
                return head + (" " + self._list(rest, win, Question("list"), now, note) if rest else ""), "none", None
            return f"I don't see “{q.subject}” on the calendar in the next {NEXT_DAYS} days.", "none", None
        titles = {e.dedupe_title() for e in found}
        soonest_alone = win is None and (len(found) == 1 or found[0].start.date() != found[1].start.date())
        if len(titles) == 1 or q.next or soonest_alone:
            return self.pick(sender, q, found[0], now) + (f" {note}" if note else ""), q.kind, None
        found = found[:5]
        self._asked[sender] = q
        lines = "\n".join(f"{n}. {_one_line(e, now.date(), day=True)}" for n, e in enumerate(found, 1))
        return f"Which one?\n{lines}", "choose", found

    def _list(self, evs: list[Event], win: Window, q: Question, now: datetime, note: str) -> str:
        whose = f"on {q.who}'s calendar " if q.who else ""
        if not evs:
            text = f"Nothing {whose}{win.label}." if whose else f"Nothing on the calendar {win.label}."
            return text + (f" {note}" if note else "")
        many_days = len({e.start.date() for e in evs}) > 1
        lines = "\n".join(f"- {_one_line(e, now.date(), day=many_days)}" for e in evs[:12])
        more = f"\n…and {len(evs) - 12} more." if len(evs) > 12 else ""
        head = {"tonight": "Tonight", "today": "Today", "tomorrow": "Tomorrow"}.get(win.label, win.label[0].upper()
                                                                                 + win.label[1:])
        who = f" ({q.who})" if q.who else ""
        return f"📅 **{head}**{who}:\n{lines}{more}" + (f"\n{note}" if note else "")


    def _hold(self, sender: str, ev: Event, q: Question, now: datetime, from_feed: bool = False) -> None:
        self.context[sender] = Context(ev, q, now + CONTEXT_FOR, from_feed)

    @staticmethod
    def _bare(ev: Event) -> str:
        return re.sub(r"^[^\w]+", "", ev.title.replace("❔", "")).strip()

    def _chat_row(self, ev: Event):
        if self.store is None:
            return None
        try:
            rows = self.store.chat_events()
        except Exception:
            return None
        key = ev.dedupe_title()
        for r in rows:
            start = datetime.fromisoformat(r["start_at"])
            if start.date() == ev.start.date() and re.sub(r"[^a-z0-9]+", "", r["title"].lower()) == key:
                return r
        return None

    def _doors(self, ev: Event) -> datetime | None:
        r = self._chat_row(ev)
        if r is not None and r["doors_at"]:
            return datetime.fromisoformat(r["doors_at"]).astimezone(ev.start.tzinfo)
        return None

    def _extras(self, ev: Event, kind: str) -> list[str]:
        out = []
        doors = self._doors(ev)
        if doors and kind == "time":
            out.append(f"Doors {_clock(doors)}.")
        r = self._chat_row(ev)
        if r is not None and r["parking"] and kind == "place":
            out.append(f"🅿️ {r['parking']}")
        return out

    def _drive(self, ev: Event) -> str:
        place = _place(ev)
        if not place:
            return f"{_bold(ev)} has no location on the calendar, so I can't check the drive."
        if self.ha is None:
            return "I can't check drive times right now."
        try:
            here = None
            person = getattr(getattr(self.config, "travel", None), "person", "")
            if person:
                try:
                    here = self.ha.coords(person)
                except Exception:
                    here = None
            here = here or self.ha.coords("zone.home")
            mins = self.ha.travel_minutes(f"{here[0]},{here[1]}", place)
        except Exception as exc:
            logger.warning("ask drive time failed: %s", type(exc).__name__)
            mins = None
        if mins is None:
            return f"I couldn't get a drive time to {place}."
        leave = ev.start - timedelta(minutes=round(mins) + 10)
        tail = f" Leave by about {_clock(leave)} to get there 10 minutes early." if not ev.all_day else ""
        return f"🚗 About {round(mins)} min to {place} with current traffic.{tail}"

    def _feed_game(self, want: list[str], win: Window | None, now: datetime) -> Event | None:
        for g in getattr(self.config, "games", []) or []:
            names = set(_words(f"{g.short} {g.team} {g.key}"))
            if not want or not all(w in names or any(_near(w, n) for n in names) for w in want):
                continue
            feed = self._games(g, now)
            lo = win.start if win else now - timedelta(hours=1)
            hi = win.end if win else now + timedelta(days=NEXT_DAYS)
            for item in sorted(feed, key=lambda f: f["start"]):
                if g.team.lower() in item["summary"].lower() and lo <= item["start"] < hi:
                    from .games import _opponent
                    opp, home = _opponent(item["summary"], g.team)
                    return Event(title=f"{g.emoji} {g.short} {'vs' if home else '@'} {opp}".strip(),
                                 start=item["start"], end=item["start"] + timedelta(minutes=g.length_minutes),
                                 all_day=False, location=item["location"], sources=["feed"])
        return None

    def _games(self, g, now: datetime) -> list[dict]:
        hit = self._feed_cache.get(g.key)
        if hit and now - hit[0] <= FEED_CACHE_FOR:
            return hit[1]
        try:
            if self._feed is not None:
                feed = self._feed(g)
            else:
                from .games import fetch_feed
                feed = fetch_feed(g, self.config.tz) if g.feed_url else []
        except Exception as exc:
            logger.warning("ask: %s feed failed: %s", g.short, type(exc).__name__)
            return []
        self._feed_cache[g.key] = (now, feed)
        return feed


_QUESTION = re.compile(r"^(?:what|when|where|who|why|how|is|are|do|does|did|will|can|should|which)\b|\?\s*$", re.I)
QUESTION_MISS = ("I didn't catch that. For questions, I can answer about the calendar (“what's on tonight?”, "
                 "“what time is the game?”), contacts, bills and what needs you. Say “help” for more.")


def looks_like_question(text: str) -> bool:
    return bool(_QUESTION.search(text.strip()))
