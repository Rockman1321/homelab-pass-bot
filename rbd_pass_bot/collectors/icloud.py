"""An extra calendar read over CalDAV (iCloud by default), read-only, for events people add outside the shared calendar."""
from __future__ import annotations

import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

import caldav

from ..config import ICloudConfig

for _name in ("caldav", "caldav.lib.vcal"):
    logging.getLogger(_name).addFilter(lambda record: record.levelno >= logging.ERROR)


def fetch_events(cfg: ICloudConfig, start: datetime, end: datetime, tz: ZoneInfo) -> list[dict]:
    with caldav.DAVClient(url=cfg.url, username=cfg.username, password=cfg.app_password) as client:
        calendars = client.principal().calendars()
        matches = [c for c in calendars if (c.name or "").strip() == cfg.calendar_name.strip()]
        if not matches:
            names = ", ".join(sorted(str(c.name) for c in calendars))
            raise LookupError(f"iCloud calendar {cfg.calendar_name!r} not found (have: {names})")
        results = matches[0].search(start=start, end=end, event=True, expand=True)

    out = []
    for r in results:
        comp = r.icalendar_component
        start = comp.get("dtstart").dt
        end = (comp.get("dtend").dt if comp.get("dtend")
               else start + comp.get("duration").dt if comp.get("duration") else None)
        rid = comp.get("recurrence-id")
        out.append({
            "summary": str(comp.get("summary", "")),
            "location": str(comp.get("location", "") or ""),
            "start": _when(start, tz),
            "end": _when(end, tz) if end is not None else None,
            "uid": str(comp.get("uid", "") or ""),
            "recurrence_id": _when(rid.dt, tz).popitem()[1] if rid is not None else "",
        })
    return out


def _when(v: date | datetime, tz: ZoneInfo) -> dict:
    if isinstance(v, datetime):
        return {"dateTime": (v if v.tzinfo else v.replace(tzinfo=tz)).astimezone(tz).isoformat()}
    return {"date": v.isoformat()}
