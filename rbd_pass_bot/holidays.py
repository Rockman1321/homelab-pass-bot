"""US holidays from date rules (no network), plus repeating events that land on a day-off holiday."""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta


@dataclass(frozen=True)
class Holiday:
    day: date
    name: str
    icon: str
    off: bool
    gift: bool
    federal: bool = False
    before: int = 0
    after: int = 0


def _nth(year: int, month: int, weekday: int, n: int) -> date:
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last = (date(year, month + 1, 1) if month < 12 else date(year + 1, 1, 1)) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def easter(year: int) -> date:
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    return date(year, month, (h + l - 7 * m + 114) % 31 + 1)


MON, THU, SUN = 0, 3, 6


def _rules(y: int) -> list[Holiday]:
    thanks = _nth(y, 11, THU, 4)
    fed = dict(off=True, gift=False, federal=True)
    return [
        Holiday(date(y, 1, 1), "New Year's Day", "🎆", **fed, before=1, after=1),
        Holiday(_nth(y, 1, MON, 3), "Martin Luther King Jr. Day", "🕊️", **fed),
        Holiday(date(y, 2, 14), "Valentine's Day", "❤️", off=False, gift=True),
        Holiday(_nth(y, 2, MON, 3), "Presidents' Day", "🇺🇸", **fed),
        Holiday(easter(y), "Easter", "🐣", off=True, gift=False, before=1),
        Holiday(_nth(y, 5, SUN, 2), "Mother's Day", "💐", off=False, gift=True),
        Holiday(_nth(y, 5, MON, -1), "Memorial Day", "🇺🇸", **fed),
        Holiday(_nth(y, 6, SUN, 3), "Father's Day", "👔", off=False, gift=True),
        Holiday(date(y, 6, 19), "Juneteenth", "✊", **fed),
        Holiday(date(y, 7, 4), "Independence Day", "🎆", **fed, before=1, after=1),
        Holiday(_nth(y, 9, MON, 1), "Labor Day", "🇺🇸", **fed),
        Holiday(_nth(y, 10, MON, 2), "Columbus / Indigenous Peoples' Day", "🇺🇸", **fed),
        Holiday(date(y, 10, 31), "Halloween", "🎃", off=False, gift=False),
        Holiday(date(y, 11, 11), "Veterans Day", "🇺🇸", **fed),
        Holiday(thanks, "Thanksgiving", "🦃", **fed, before=1, after=2),
        Holiday(thanks + timedelta(days=1), "Black Friday", "🛍️", off=True, gift=False),
        Holiday(date(y, 12, 24), "Christmas Eve", "🎄", off=True, gift=False),
        Holiday(date(y, 12, 25), "Christmas", "🎄", off=True, gift=True, federal=True, before=2, after=1),
        Holiday(date(y, 12, 31), "New Year's Eve", "🥂", off=True, gift=False),
    ]


def for_year(y: int, *, skip=(), extra=()) -> list[Holiday]:
    skip = {s.lower() for s in skip}
    out = []
    for h in _rules(y) + [Holiday(date(y, *map(int, x["date"].split("-"))), x["name"], x.get("icon", "📅"),
                                  off=bool(x.get("off", True)), gift=bool(x.get("gift", False)))
                          for x in extra]:
        if h.name.lower() in skip:
            continue
        out.append(h)
        shift = {5: -1, 6: 1}.get(h.day.weekday()) if h.federal else None
        if shift:
            out.append(Holiday(h.day + timedelta(days=shift), f"{h.name} (observed)", h.icon, off=True,
                               gift=False, federal=True))
    return sorted(out, key=lambda h: h.day)


def between(start: date, end: date, config=None) -> list[Holiday]:
    cfg = settings(config)
    years = range(start.year - 1, end.year + 2)
    return [h for y in years for h in for_year(y, skip=cfg.skip, extra=cfg.extra) if start <= h.day <= end]


def settings(config):
    from .config import HolidaysConfig
    got = getattr(config, "holidays", None)
    return got if got is not None else HolidaysConfig(enabled=config is None)


def brief_label(h: Holiday) -> str:
    return f"{h.icon} {h.name}"


@dataclass
class Clash:
    holiday: Holiday
    uid: str
    title: str
    short: str
    start: datetime
    end: datetime
    all_day: bool
    theirs: bool
    move_to: datetime | None = None
    exact: bool = True

    def label(self) -> str:
        return f"{self.holiday.name} {self.start:%a}" if self.exact else f"Around {self.holiday.name} {self.start:%a}"

    @property
    def key(self) -> str:
        return f"{self.start.date().isoformat()}|holiday|{self.uid}"

    def commands(self) -> str:
        if self.theirs:
            return f"**{self.title}** is {self.who()}'s; change it in Apple Calendar if needed."
        d = f"{self.start:%b} {self.start.day}".lower()
        out = [f"“skip {self.short} {d}”"]
        if self.move_to is not None:
            to = f"{self.move_to:%b} {self.move_to.day}".lower()
            out.append(f"“move {self.short} {d} to {to} at {_clock(self.move_to)}” "
                       f"({self.move_to:%a} {_clock(self.move_to)} is free; pencilled in until you confirm)")
        return " · ".join(out)

    def who(self) -> str:
        return self.title.split(" - ", 1)[0].split(":", 1)[0].strip()


def _clock(t: datetime) -> str:
    return t.strftime("%-I:%M%p").lower().replace(":00", "")


def days_off(holidays: list[Holiday]) -> dict[date, tuple[Holiday, bool]]:
    out: dict[date, tuple[Holiday, bool]] = {}
    for h in holidays:
        if h.off:
            out.setdefault(h.day, (h, True))
    for h in holidays:
        if h.off:
            for n in range(-h.before, h.after + 1):
                out.setdefault(h.day + timedelta(days=n), (h, False))
    return out


def clashes(rows: list[dict], busy, holidays: list[Holiday], config, now: datetime | None = None) -> list[Clash]:
    from .calwriter import UID_DOMAIN
    from .collectors import classify
    from .collectors.ha import parse_ha_event
    prefixes = getattr(config, "person_prefixes", None) or {"sam": "Sam", "alex": "Alex"}
    me = getattr(getattr(config, "calendar_sync", None), "chat_person", None)
    off = days_off(holidays)
    repeats = Counter(r.get("uid") for r in rows)
    out: list[Clash] = []
    seen: set[str] = set()
    for r in rows:
        uid, summary = r.get("uid") or "", r.get("summary", "")
        if not uid or uid.endswith("@" + UID_DOMAIN) or repeats[uid] < 2:
            continue
        start, end, all_day = parse_ha_event(r, config.tz)
        if start.date() not in off:
            continue
        h, exact = off[start.date()]
        end = end or start + timedelta(hours=1)
        title, person, birthday = classify(summary, prefixes)
        if birthday or re.search(r"(?i)\banniversary\b", summary):
            continue
        c = Clash(h, uid, summary, re.sub(r"\s+", " ", title.lstrip("❔ ").lower()).strip(), start, end, all_day,
                  theirs=person is not None and person != me, exact=exact)
        if c.key in seen:
            continue
        seen.add(c.key)
        if not all_day and not c.theirs:
            c.move_to = _free_slot(c, busy, off, now)
        out.append(c)
    return sorted(out, key=lambda c: c.start)


def _free_slot(c: Clash, busy, off: dict, now: datetime | None = None) -> datetime | None:
    length = c.end - c.start
    for shift in (-1, 1, -2, 2, -3, 3, -4, 4):
        s = c.start + timedelta(days=shift)
        if s.date() in off or (now is not None and s <= now):
            continue
        e = s + length
        if not any(not b.all_day and b.start < e and (b.end or b.start + timedelta(hours=1)) > s for b in busy):
            return s
    return None
