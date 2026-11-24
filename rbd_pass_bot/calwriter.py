"""Writes to Nextcloud calendars over CalDAV through a dedicated non-admin user: create-only for people's events, If-Match on every edit, UID kept."""
from __future__ import annotations

import hashlib
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote, unquote, urlsplit

import requests

from .config import CalendarSyncConfig

logger = logging.getLogger(__name__)

UID_DOMAIN = "pass-bot.example.com"
_SUFFIX = ".pass-bot.ics"
_KEY = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")
_DAV = "{DAV:}"


@dataclass(frozen=True)
class CalEvent:
    key: str
    title: str
    start: datetime
    end: datetime
    location: str = ""
    description: str = ""
    all_day: bool = False
    alarm_minutes: int | None = None
    geo: tuple[float, float] | None = None

    @property
    def uid(self) -> str:
        return f"{self.key}@{UID_DOMAIN}"

    def body(self) -> str:
        parts = [self.title, _utc(self.start), _utc(self.end), self.location, self.description]
        if self.all_day:
            parts.append("all-day")
        if self.alarm_minutes is not None:
            parts.append(f"alarm {self.alarm_minutes}")
        if self.geo is not None:
            parts.append(f"geo {self.geo[0]:.5f},{self.geo[1]:.5f}")
        return "\n".join(parts)

    def digest(self) -> str:
        return hashlib.sha256(self.body().encode()).hexdigest()[:16]

    def ics(self, now: datetime) -> str:
        lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//homelab//pass-bot//EN", "CALSCALE:GREGORIAN",
                 "BEGIN:VEVENT", f"UID:{self.uid}", f"DTSTAMP:{_utc(now)}",
                 *([f"DTSTART;VALUE=DATE:{self.start:%Y%m%d}", f"DTEND;VALUE=DATE:{self.end:%Y%m%d}"] if self.all_day
                   else [f"DTSTART:{_utc(self.start)}", f"DTEND:{_utc(self.end)}"]),
                 f"SUMMARY:{_esc(self.title)}"]
        if self.location:
            lines.append(f"LOCATION:{_esc(self.location)}")
        if self.description:
            lines.append(f"DESCRIPTION:{_esc(self.description)}")
        if self.geo is not None:
            lines.append(f"GEO:{self.geo[0]:.6f};{self.geo[1]:.6f}")
        lines.append(f"X-PASS-BOT-HASH:{self.digest()}")
        if self.alarm_minutes is not None:
            lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_esc(self.title)}",
                      f"TRIGGER:-PT{self.alarm_minutes}M", "END:VALARM"]
        lines += ["END:VEVENT", "END:VCALENDAR"]
        return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def _utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> str:
    out, raw = [], line.encode()
    while len(raw) > 75:
        cut = 75 if not out else 74
        while cut and (raw[cut] & 0xC0) == 0x80:
            cut -= 1
        out.append(raw[:cut].decode())
        raw = raw[cut:]
    out.append(raw.decode())
    return "\r\n ".join(out)


class TooManyRemovals(RuntimeError):
    pass


class Changed(RuntimeError):
    pass


class _Guard:
    _METHODS = {"PROPFIND", "GET", "PUT", "DELETE", "MKCALENDAR", "REPORT"}

    def __init__(self, cfg: CalendarSyncConfig, session=None):
        self.base = f"{cfg.url.rstrip('/')}/remote.php/dav/calendars/{quote(cfg.username)}/{quote(cfg.calendar)}/"
        self.session = session or requests.Session()
        self.session.auth = (cfg.username, cfg.password)

    def request(self, method: str, path: str = "", *, theirs: bool = False, **kw):
        if method not in self._METHODS:
            raise PermissionError(f"{method} is not allowed on the bot calendar")
        if theirs:
            headers = kw.get("headers") or {}
            if not path or "/" in path or path in (".", "..") or method not in ("GET", "PUT", "DELETE"):
                raise PermissionError(f"{method} {path!r} isn't allowed on people's events")
            if method == "PUT" and not (headers.get("If-Match") or headers.get("If-None-Match") == "*"):
                raise PermissionError("people's events are only written with If-Match or If-None-Match: *")
            if method == "DELETE" and not headers.get("If-Match"):
                raise PermissionError("people's events are only deleted with If-Match")
            return self.session.request(method, self.base + quote(path), timeout=30, **kw)
        if path:
            if not path.endswith(_SUFFIX) or "/" in path or not _KEY.match(path[:-len(_SUFFIX)]):
                raise PermissionError(f"{path!r} isn't one of the bot's own event files")
            if method == "MKCALENDAR":
                raise PermissionError("MKCALENDAR is only for the calendar itself")
        elif method not in ("PROPFIND", "MKCALENDAR", "REPORT"):
            raise PermissionError(f"{method} on the calendar itself is not allowed")
        return self.session.request(method, self.base + path, timeout=30, **kw)


_MKCAL = """<?xml version="1.0" encoding="utf-8"?>
<c:mkcalendar xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
 <d:set><d:prop><d:displayname>{name}</d:displayname>
  <c:supported-calendar-component-set><c:comp name="VEVENT"/></c:supported-calendar-component-set>
 </d:prop></d:set></c:mkcalendar>"""


class BotCalendar:
    def __init__(self, cfg: CalendarSyncConfig, *, session=None):
        self.cfg = cfg
        self.dav = _Guard(cfg, session)

    def exists(self) -> bool:
        r = self.dav.request("PROPFIND", headers={"Depth": "0"})
        if r.status_code == 207:
            return True
        if r.status_code != 404:
            r.raise_for_status()
            raise RuntimeError(f"unexpected PROPFIND status {r.status_code}")
        return False

    def create(self) -> None:
        name = self.cfg.display_name.replace("&", "&amp;").replace("<", "&lt;")
        r = self.dav.request("MKCALENDAR", data=_MKCAL.format(name=name).encode(),
                             headers={"Content-Type": "application/xml; charset=utf-8"})
        r.raise_for_status()

    def existing(self) -> dict[str, str]:
        r = self.dav.request("PROPFIND", headers={"Depth": "1", "Content-Type": "application/xml"},
                             data=b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop><d:getetag/>'
                                  b'</d:prop></d:propfind>')
        r.raise_for_status()
        out = {}
        for resp in ET.fromstring(r.content).iter(f"{_DAV}response"):
            name = unquote(urlsplit(resp.findtext(f"{_DAV}href") or "").path.rsplit("/", 1)[-1])
            if not name.endswith(_SUFFIX) or not _KEY.match(name[:-len(_SUFFIX)]):
                continue
            g = self.dav.request("GET", name)
            g.raise_for_status()
            m = re.search(r"^X-PASS-BOT-HASH:(\w+)", g.text, re.M)
            out[name[:-len(_SUFFIX)]] = m[1] if m else ""
        return out

    def put(self, e: CalEvent, now: datetime) -> None:
        if not _KEY.match(e.key):
            raise ValueError(f"bad event key {e.key!r}")
        r = self._put_own(e, now)
        if r.status_code == 409:
            stray = self.strays().get(e.key)
            if stray:
                self._reclaim(*stray)
                r = self._put_own(e, now)
        r.raise_for_status()

    def _put_own(self, e: CalEvent, now: datetime):
        return self.dav.request("PUT", e.key + _SUFFIX, data=e.ics(now).encode(),
                                headers={"Content-Type": "text/calendar; charset=utf-8"})

    _BOT_UIDS = ('<?xml version="1.0" encoding="utf-8"?><c:calendar-query xmlns:d="DAV:" '
                 'xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:getetag/><c:calendar-data/></d:prop>'
                 '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
                 '<c:prop-filter name="UID"><c:text-match collation="i;octet">@' + UID_DOMAIN +
                 '</c:text-match></c:prop-filter></c:comp-filter></c:comp-filter></c:filter></c:calendar-query>')

    def strays(self) -> dict[str, tuple[str, str]]:
        import icalendar
        r = self.dav.request("REPORT", headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
                             data=self._BOT_UIDS.encode())
        r.raise_for_status()
        out = {}
        for resp in ET.fromstring(r.content).iter(f"{_DAV}response"):
            name = unquote(urlsplit(resp.findtext(f"{_DAV}href") or "").path.rsplit("/", 1)[-1])
            if name.endswith(_SUFFIX) and _KEY.match(name[:-len(_SUFFIX)]):
                continue
            etag = next((x.text for x in resp.iter(f"{_DAV}getetag") if x.text), "")
            data = next((x.text for x in resp.iter("{urn:ietf:params:xml:ns:caldav}calendar-data") if x.text), "")
            try:
                uids = {str(v.get("uid")) for v in icalendar.Calendar.from_ical(data).walk("VEVENT")}
            except ValueError:
                continue
            if len(uids) != 1 or not etag:
                continue
            key, _, domain = uids.pop().partition("@")
            if domain == UID_DOMAIN and _KEY.match(key):
                out[key] = (name, etag)
        return out

    def _reclaim(self, name: str, etag: str) -> None:
        r = self.dav.request("DELETE", name, theirs=True, headers={"If-Match": etag})
        if r.status_code == 412:
            raise Changed(f"{name} changed while being reclaimed")
        if r.status_code != 404:
            r.raise_for_status()

    def delete(self, key: str) -> None:
        r = self.dav.request("DELETE", key + _SUFFIX)
        if r.status_code != 404:
            r.raise_for_status()

    def sync(self, wanted: list[CalEvent], now: datetime, *, dry_run: bool = False,
             keep=None, max_remove_share: float | None = None) -> list[str]:
        for e in wanted:
            if not _KEY.match(e.key):
                raise ValueError(f"bad event key {e.key!r}")
        exists = self.exists()
        if not exists and not self.cfg.create:
            raise LookupError(f"calendar {self.cfg.calendar!r} isn't there (was the share removed?); not creating it")
        changes = [] if exists else [f"create calendar {self.cfg.display_name!r}"]
        if not exists and not dry_run:
            self.create()
        have = self.existing() if exists else {}
        want = {e.key: e for e in wanted}
        strays = {k: v for k, v in (self.strays() if exists else {}).items() if k in want}
        for key, (name, etag) in sorted(strays.items()):
            if key not in have:
                changes.append(f"reclaim {want[key].title}")
            if not dry_run:
                self._reclaim(name, etag)
        removable = [k for k in have if not (keep and keep(k))]
        gone = sorted(set(removable) - set(want))
        if max_remove_share is not None and len(gone) >= 3 and len(gone) > max_remove_share * len(removable):
            raise TooManyRemovals(f"would remove {len(gone)} of {len(removable)} events; not syncing")
        for key, e in sorted(want.items()):
            if have.get(key) == e.digest():
                continue
            if key not in have and e.end <= now:
                continue
            verb = "update" if key in have else "add"
            changes.append(f"{verb} {e.title} ({e.start:%a %b %-d %-I:%M %p})")
            if not dry_run:
                r = self.dav.request("PUT", key + _SUFFIX, data=e.ics(now).encode(),
                                     headers={"Content-Type": "text/calendar; charset=utf-8"})
                r.raise_for_status()
        for key in gone:
            changes.append(f"remove {key}")
            if not dry_run:
                r = self.dav.request("DELETE", key + _SUFFIX)
                if r.status_code != 404:
                    r.raise_for_status()
        return changes


    _BY_UID = ('<?xml version="1.0" encoding="utf-8"?><c:calendar-query xmlns:d="DAV:" '
               'xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:getetag/></d:prop><c:filter>'
               '<c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT"><c:prop-filter name="UID">'
               '<c:text-match collation="i;octet">{uid}</c:text-match></c:prop-filter></c:comp-filter>'
               '</c:comp-filter></c:filter></c:calendar-query>')

    def find_uid(self, uid: str) -> str:
        esc = uid.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        r = self.dav.request("REPORT", headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
                             data=self._BY_UID.format(uid=esc).encode())
        r.raise_for_status()
        names = [unquote(urlsplit(resp.findtext(f"{_DAV}href") or "").path.rsplit("/", 1)[-1])
                 for resp in ET.fromstring(r.content).iter(f"{_DAV}response")]
        names = [n for n in names if n]
        if len(names) != 1:
            raise LookupError(f"expected one event with that UID, found {len(names)}")
        return names[0]

    def edit(self, uid: str, now: datetime, change) -> str:
        import icalendar
        if uid.endswith("@" + UID_DOMAIN):
            raise PermissionError("the bot's own events are written with put(), not edited")
        name = self.find_uid(uid)
        g = self.dav.request("GET", name, theirs=True)
        g.raise_for_status()
        etag = g.headers.get("ETag", "")
        if not etag:
            raise RuntimeError("Nextcloud sent no ETag; not editing without one")
        cal = icalendar.Calendar.from_ical(g.text)
        if uid not in {str(v.get("uid")) for v in cal.walk("VEVENT")}:
            raise LookupError("that event isn't in the file Nextcloud returned")
        if change(cal):
            r = self.dav.request("DELETE", name, theirs=True, headers={"If-Match": etag})
            result = "deleted"
        else:
            body = cal.to_ical().decode()
            if {str(v.get("uid")) for v in icalendar.Calendar.from_ical(body).walk("VEVENT")} != {uid}:
                raise PermissionError("refusing to write: the event's UID changed")
            r = self.dav.request("PUT", name, theirs=True, data=body.encode(),
                                 headers={"Content-Type": "text/calendar; charset=utf-8", "If-Match": etag})
            result = "changed"
        if r.status_code == 412:
            raise Changed("the event changed since it was read")
        r.raise_for_status()
        return result

    def items(self) -> dict[str, str]:
        r = self.dav.request("PROPFIND", headers={"Depth": "1", "Content-Type": "application/xml"},
                             data=b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop><d:getetag/>'
                                  b'</d:prop></d:propfind>')
        r.raise_for_status()
        out = {}
        for resp in ET.fromstring(r.content).iter(f"{_DAV}response"):
            name = unquote(urlsplit(resp.findtext(f"{_DAV}href") or "").path.rsplit("/", 1)[-1])
            if name.endswith(".ics"):
                g = self.dav.request("GET", name, theirs=True)
                g.raise_for_status()
                out[name] = g.text
        return out

    def import_event(self, name: str, ics: str) -> bool:
        r = self.dav.request("PUT", name, theirs=True, data=ics.encode(),
                             headers={"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"})
        if r.status_code == 412:
            return False
        r.raise_for_status()
        return True

