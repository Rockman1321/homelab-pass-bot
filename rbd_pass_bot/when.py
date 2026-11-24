'Parses time phrases at the end of a chat message ("tomorrow at 10", "in 2 hours", "2 to 4").'
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "half an": 0.5, "half a": 0.5, "a half": 0.5, "an half": 0.5}
_CLOCK = r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm|a\.m\.|p\.m\.)?"
_MON = r"(?P<mon>" + "|".join(_MONTHS) + r")[a-z]*\.?"

_PHRASES = [
    ("range", re.compile(r"\s+(?:from\s+)?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)?\s*(?:-|–|to|until|till)\s*"
                         r"(?P<h2>\d{1,2})(?::(?P<m2>\d{2}))?\s*(?P<ap2>am|pm)?$", re.I), True),
    ("for", re.compile(r"\s+for\s+(?P<n>\d+(?:\.\d+)?|an?|one|two|three|four|half an?)\s*"
                       r"(?P<unit>minutes?|mins?|hours?|hrs?)$", re.I), True),
    ("allday", re.compile(r"\s+(?:all|the whole) day$", re.I), True),
    ("at", re.compile(r"\s+(?:at|by|@|around)\s+" + _CLOCK + r"$", re.I), False),
    ("at", re.compile(r"\s+for\s+(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm|a\.m\.|p\.m\.)$", re.I), False),
    ("at", re.compile(r"\s+for\s+(?P<h>\d{1,2}):(?P<m>\d{2})(?P<ap>)$", re.I), False),
    ("noon", re.compile(r"\s+(?:at |by |around |for )?(?:noon|midday|lunch ?time|(?P<mid>midnight))$", re.I), False),
    ("in", re.compile(r"\s+in\s+(?:(?P<n>\d+(?:\.\d+)?|an?|one|two|three|half an?|an? half)\s+(?P<unit>minutes?|mins?|hours?|hrs?|days?)"
                      r"(?P<half>\s+and\s+a\s+half)?|(?P<n2>\d+(?:\.\d+)?|an?|one|two|three)\s+and\s+a\s+half\s+"
                      r"(?P<unit2>hours?|hrs?))$", re.I), False),
    ("today", re.compile(r"\s+(?:for |by |sometime |later )?(?:today|tonight|this (?:morning|afternoon|evening))$",
                         re.I), False),
    ("tomorrow", re.compile(r"\s+(?:for |by )?tomorrow(?: (?:morning|afternoon|evening|night))?$", re.I), False),
    ("day", re.compile(r"\s+(?:on |by |this |next |for )?(?P<day>" + "|".join(DAYS) + r")$", re.I), False),
    ("date", re.compile(r"\s+(?:on |by |for )?(?P<mo>\d{1,2})/(?P<d>\d{1,2})(?:/(?P<y>\d{2,4}))?$", re.I), False),
    ("date", re.compile(r"\s+(?:on |by |for )?" + _MON + r"\s+(?P<d>\d{1,2})(?:st|nd|rd|th)?$", re.I), False),
]


@dataclass(frozen=True)
class When:
    day: date | None = None
    at: time | None = None
    until: time | None = None
    length: timedelta | None = None
    delta: timedelta | None = None
    all_day: bool = False

    @property
    def empty(self) -> bool:
        return self == When()

    def merge(self, other: "When") -> "When":
        out = self
        for f in ("day", "at", "until", "length", "delta"):
            if getattr(other, f) is not None:
                out = replace(out, **{f: getattr(other, f)})
        if other.at is not None:
            out = replace(out, all_day=False, delta=None,
                          until=other.until)
        if other.all_day:
            out = replace(out, all_day=True, at=None, until=None)
        return out


def clock(h: int, mi: int, ap: str) -> time | None:
    ap = (ap or "").replace(".", "").lower()
    if ap == "pm" and h < 12:
        h += 12
    elif ap == "am" and h == 12:
        h = 0
    elif not ap and 1 <= h <= 7:
        h += 12
    if h > 23 or mi > 59:
        return None
    return time(h, mi)


def _num(n: str) -> float:
    return _WORDS.get(n.lower()) or float(n)


def _date(now: datetime, mo: int, d: int, y: int | None = None) -> date | None:
    try:
        if y is not None:
            return date(y + 2000 if y < 100 else y, mo, d)
        out = date(now.year, mo, d)
    except ValueError:
        return None
    return out if out >= now.date() - timedelta(days=7) else out.replace(year=now.year + 1)


def strip_when(text: str, now: datetime, *, events: bool = False) -> tuple[str, When] | None:
    when, what = When(), text
    for _ in range(5):
        for kind, rx, ev_only in _PHRASES:
            if ev_only and not events:
                continue
            w = rx.search(" " + what)
            if not w:
                continue
            what = (" " + what)[:w.start()].strip().rstrip(",")
            if kind == "range":
                ap2 = w["ap2"] or ""
                end = clock(int(w["h2"]), int(w["m2"] or 0), ap2)
                start = clock(int(w["h"]), int(w["m"] or 0), w["ap"] or (ap2 if int(w["h"]) <= int(w["h2"]) else ""))
                if start is None or end is None:
                    return None
                when = replace(when, at=start, until=end)
            elif kind == "for":
                n, unit = _num(w["n"]), w["unit"].lower()
                when = replace(when, length=timedelta(minutes=n) if unit.startswith("m") else timedelta(hours=n))
            elif kind == "allday":
                when = replace(when, all_day=True)
            elif kind == "at":
                t = clock(int(w["h"]), int(w["m"] or 0), w["ap"] or "")
                if t is None:
                    return None
                when = replace(when, at=t)
            elif kind == "noon":
                when = replace(when, at=time(0, 0) if w["mid"] else time(12, 0))
            elif kind == "in":
                n, unit = (_num(w["n"]), w["unit"].lower()) if w["n"] else (_num(w["n2"]) + 0.5, w["unit2"].lower())
                n += 0.5 if w["half"] else 0
                when = replace(when, delta=timedelta(minutes=n) if unit.startswith("m") else
                               timedelta(hours=n) if unit.startswith("h") else timedelta(days=n))
            elif kind == "today":
                when = replace(when, day=now.date())
            elif kind == "tomorrow":
                when = replace(when, day=now.date() + timedelta(days=1))
            elif kind == "day":
                if when.day is not None:
                    break
                when = replace(when, day=now.date() + timedelta(days=(DAYS.index(w["day"].lower()) - now.weekday()) % 7))
            else:
                mo = int(w["mo"]) if w.groupdict().get("mo") else _MONTHS.index(w["mon"].lower()[:3]) + 1
                y = int(w["y"]) if w.groupdict().get("y") else None
                d = _date(now, mo, int(w["d"]), y)
                if d is None:
                    return None
                when = replace(when, day=d)
            break
        else:
            break
    return what, when


def start_of(when: When, now: datetime) -> datetime | date | None:
    if when.delta is not None:
        return now + when.delta
    if when.at is not None:
        due = datetime.combine(when.day or now.date(), when.at, now.tzinfo)
        if when.day is None and due <= now:
            due += timedelta(days=1)
        return due
    return when.day
