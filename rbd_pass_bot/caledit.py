"""Pure iCalendar edits (move, place, cancel; one occurrence or the whole series) for people's events on the shared calendar."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import icalendar

_SERIES_ONLY = ("RRULE", "RDATE", "EXDATE")

TENTATIVE = "❔"


def is_tentative(summary: str) -> bool:
    return summary.lstrip().startswith(TENTATIVE)


def untentative(summary: str) -> str:
    s = summary.lstrip()
    return s[len(TENTATIVE):].lstrip() if s.startswith(TENTATIVE) else summary


def _mark(v: icalendar.Event, tentative: bool) -> bool:
    old = str(v.get("summary", "") or "")
    new = (old if is_tentative(old) else f"{TENTATIVE} {old}") if tentative else untentative(old)
    if new == old:
        return False
    _set(v, "summary", new)
    return True


def events(cal: icalendar.Calendar) -> list[icalendar.Event]:
    return [c for c in cal.subcomponents if c.name == "VEVENT"]


def master(cal: icalendar.Calendar) -> icalendar.Event:
    ms = [v for v in events(cal) if v.get("recurrence-id") is None]
    if len(ms) != 1:
        raise ValueError("expected one main event in the file")
    return ms[0]


def is_recurring(cal: icalendar.Calendar) -> bool:
    return master(cal).get("rrule") is not None


def _like(dt: datetime | date, ref: datetime | date) -> datetime | date:
    if not isinstance(ref, datetime):
        return dt.date() if isinstance(dt, datetime) else dt
    if not isinstance(dt, datetime):
        dt = datetime(dt.year, dt.month, dt.day, tzinfo=ref.tzinfo)
    if ref.tzinfo is None:
        return dt.replace(tzinfo=None) if dt.tzinfo is None else dt.astimezone().replace(tzinfo=None)
    return dt.astimezone(ref.tzinfo)


def _set(v: icalendar.Event, name: str, value) -> None:
    v.pop(name, None)
    v.add(name, value)


def _touch(v: icalendar.Event, now: datetime) -> None:
    _set(v, "sequence", int(v.get("sequence", 0)) + 1)
    stamp = now.astimezone(timezone.utc)
    _set(v, "last-modified", stamp)
    _set(v, "dtstamp", stamp)


def _rid_of(v: icalendar.Event):
    r = v.get("recurrence-id")
    return r.dt if r is not None else None


def _same(a, b) -> bool:
    if isinstance(a, datetime) and isinstance(b, datetime):
        if (a.tzinfo is None) != (b.tzinfo is None):
            return a.replace(tzinfo=None) == b.replace(tzinfo=None)
        return a == b
    return a == b


def occurrence(cal: icalendar.Calendar, rid: datetime | date) -> icalendar.Event:
    m = master(cal)
    rid = _like(rid, m["dtstart"].dt)
    for v in events(cal):
        if v.get("recurrence-id") is not None and _same(_rid_of(v), rid):
            return v
    o = icalendar.Event()
    for k, val in m.items():
        if k.upper() not in _SERIES_ONLY:
            o[k] = val
    o.add("recurrence-id", rid)
    length = _end(m) - m["dtstart"].dt
    _set(o, "dtstart", rid)
    o.pop("duration", None)
    _set(o, "dtend", rid + length)
    for sub in m.subcomponents:
        o.add_component(sub)
    cal.add_component(o)
    return o


def _end(v: icalendar.Event):
    if v.get("dtend") is not None:
        return v["dtend"].dt
    if v.get("duration") is not None:
        return v["dtstart"].dt + v["duration"].dt
    start = v["dtstart"].dt
    return start + (timedelta(days=1) if not isinstance(start, datetime) else timedelta(0))


def _place(v: icalendar.Event, start: datetime | date, end: datetime | date) -> None:
    ref = v["dtstart"].dt
    _set(v, "dtstart", _like(start, ref))
    v.pop("duration", None)
    _set(v, "dtend", _like(end, ref))


def move(cal: icalendar.Calendar, now: datetime, *, start: datetime | date, end: datetime | date,
         rid: datetime | date | None = None, occ_start: datetime | None = None, series: bool = False,
         tentative: bool = False) -> None:
    m = master(cal)
    if series and m.get("rrule") is not None:
        if occ_start is None:
            raise ValueError("a series move needs the occurrence it was asked from")
        delta = _naive(start) - _naive(occ_start)
        _place(m, _shift(m["dtstart"].dt, delta), _shift(_end(m), delta))
        exdates = m.get("exdate")
        if exdates is not None:
            shifted = [_shift(d.dt, delta) for ex in (exdates if isinstance(exdates, list) else [exdates])
                       for d in ex.dts]
            m.pop("exdate")
            for d in shifted:
                m.add("exdate", d)
        for v in events(cal):
            if v is not m and v.get("recurrence-id") is not None:
                _set(v, "recurrence-id", _shift(_rid_of(v), delta))
                _place(v, _shift(v["dtstart"].dt, delta), _shift(_end(v), delta))
                _touch(v, now)
        _touch(m, now)
        return
    v = occurrence(cal, rid) if rid is not None and m.get("rrule") is not None else m
    _place(v, start, end)
    if tentative:
        _mark(v, True)
    _touch(v, now)


def settle(cal: icalendar.Calendar, now: datetime, *, rid: datetime | date | None = None) -> bool:
    m = master(cal)
    if rid is not None and m.get("rrule") is not None:
        r = _like(rid, m["dtstart"].dt)
        v = next((v for v in events(cal) if v.get("recurrence-id") is not None and _same(_rid_of(v), r)), m)
    else:
        v = m
    if not _mark(v, False):
        return False
    _touch(v, now)
    return True


def set_location(cal: icalendar.Calendar, now: datetime, location: str, geo: tuple[float, float] | None = None, *,
                 rid: datetime | date | None = None, series: bool = False) -> None:
    m = master(cal)
    if series or m.get("rrule") is None:
        targets = events(cal)
    else:
        targets = [occurrence(cal, rid)] if rid is not None else [m]
    for v in targets:
        _set(v, "location", location)
        v.pop("geo", None)
        v.pop("x-apple-structured-location", None)
        if geo is not None:
            v.add("geo", geo)
        _touch(v, now)


def cancel(cal: icalendar.Calendar, now: datetime, *, rid: datetime | date | None = None,
           series: bool = False) -> bool:
    m = master(cal)
    if series or rid is None or m.get("rrule") is None:
        return True
    rid = _like(rid, m["dtstart"].dt)
    for v in list(events(cal)):
        if v.get("recurrence-id") is not None and _same(_rid_of(v), rid):
            cal.subcomponents.remove(v)
    m.add("exdate", rid)
    _touch(m, now)
    return False


def _naive(v) -> datetime:
    if not isinstance(v, datetime):
        return datetime(v.year, v.month, v.day)
    return v.replace(tzinfo=None)


def _shift(v, delta: timedelta):
    if not isinstance(v, datetime):
        return (datetime(v.year, v.month, v.day) + delta).date()
    return (v.replace(tzinfo=None) + delta).replace(tzinfo=v.tzinfo)


class Drift(RuntimeError):
    pass


def current(cal: icalendar.Calendar, rid: datetime | date | None) -> tuple[datetime | date, str] | None:
    m = master(cal)
    if rid is not None and m.get("rrule") is not None:
        r = _like(rid, m["dtstart"].dt)
        for v in events(cal):
            if v.get("recurrence-id") is not None and _same(_rid_of(v), r):
                return v["dtstart"].dt, str(v.get("location", "") or "")
        exd = m.get("exdate")
        for ex in (exd if isinstance(exd, list) else [exd] if exd is not None else []):
            if any(_same(d.dt, r) for d in ex.dts):
                return None
        return r, str(m.get("location", "") or "")
    return m["dtstart"].dt, str(m.get("location", "") or "")


def check(cal: icalendar.Calendar, rid, seen_start: datetime, seen_location: str) -> None:
    now_is = current(cal, rid)
    if now_is is None:
        raise Drift("it's been cancelled since")
    start, location = now_is
    if isinstance(start, datetime):
        same = _same(start if start.tzinfo else start.replace(tzinfo=seen_start.tzinfo), seen_start)
    else:
        same = start == seen_start.date()
    if not same:
        when = f"{start:%a %b %-d}" + (f" {start:%-I:%M %p}" if isinstance(start, datetime) else "")
        raise Drift(f"it's now {when}")
    if location.strip() != (seen_location or "").strip():
        raise Drift(f"its place is now {location.strip() or 'empty'}")
