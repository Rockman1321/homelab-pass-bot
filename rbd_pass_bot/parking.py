"""Parking at a venue: what the venue's own site says, then public garages and lots nearby from OpenStreetMap."""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from urllib.parse import quote_plus, urljoin, urlsplit

import requests

from . import showpage
from .places import UA, km

logger = logging.getLogger(__name__)

CACHE_FOR = timedelta(days=30)
PARK = re.compile(r"\bpark(?:ing|ed)?\b|\bgarage\b|\bvalet\b|spothero|parkwhiz|\bparking lot\b", re.I)
_NOT_CARS = re.compile(r"\bbike|bicycle|scooter|ballpark|park district|park ave|park st|parkway|parking ticket"
                       r"|\bpark (?:west|east|place|row)\b", re.I)
_LINK = re.compile(r"park|faq|visit|direction|getting|know.before|plan|venue.info|accessib", re.I)
_PRIVATE = re.compile(r"private|residents?|permit|employee|staff|reserved|tenant|no public", re.I)
WALK_KMH = 4.8 / 1.3


@dataclass(frozen=True)
class Lot:
    name: str
    street: str
    m: int

    @property
    def walk(self) -> int:
        return max(1, round(self.m / 1000 / WALK_KMH * 60))


@dataclass
class Parking:
    notes: list[str] = field(default_factory=list)
    source: str = ""
    lots: list[Lot] = field(default_factory=list)
    maps: str = ""

    @property
    def empty(self) -> bool:
        return not self.notes and not self.lots

    def summary(self, venue: str, *, lots: int = 3) -> str:
        out = []
        if self.notes:
            host = urlsplit(self.source).hostname or "the venue's site"
            out.append(f"🅿️ {venue}'s site ({host.removeprefix('www.')}): " + " ".join(self.notes))
        if self.lots[:lots]:
            out.append("🅿️ Nearby lots: " + " · ".join(f"{x.name} ({x.walk} min walk)" for x in self.lots[:lots]))
        if self.maps:
            out.append(f"[Parking near {venue} on the map]({self.maps})")
        return "\n".join(out)

    def short(self) -> str:
        if self.notes:
            return self.notes[0]
        if self.lots:
            return "Nearby: " + ", ".join(x.name for x in self.lots[:2]) + "."
        return ""


def sentences(text: str, *, limit: int = 3) -> list[str]:
    out = []
    for s in re.split(r"(?<=[.!?])\s+|\n+", text):
        s = re.sub(r"^\s*(?:[QA]:|[-•*]+)\s*", "", s).strip()
        if not PARK.search(s) or _NOT_CARS.search(s) or len(s.split()) < 6 or len(s) > 300:
            continue
        if s.endswith("?"):
            continue
        words = re.findall(r"[A-Za-z][\w']*", s)
        if not s.endswith((".", "!", ")")) and sum(w[0].isupper() for w in words) * 2 >= len(words):
            continue
        if s not in out:
            out.append(s)
        if len(out) >= limit:
            break
    return out


def from_site(site: str, *, fetch=showpage.fetch, pages: int = 3) -> tuple[list[str], str]:
    try:
        home = fetch(site)
    except Exception as exc:
        logger.info("venue site %s: %s", site, type(exc).__name__)
        return [], ""
    found = sentences(showpage._text(home))
    if found:
        return found, site
    host = urlsplit(site).hostname
    links = []
    for href, label in re.findall(r'<a[^>]+href="([^"#]+)"[^>]*>(.*?)</a>', home, re.S | re.I):
        u = urljoin(site, href)
        if urlsplit(u).hostname == host and _LINK.search(href + " " + label) and u not in links and u != site:
            links.append(u)
    links.sort(key=lambda u: 0 if "park" in u.lower() else 1 if "faq" in u.lower() else 2)
    for u in links[:pages]:
        try:
            found = sentences(showpage._text(fetch(u)))
        except Exception as exc:
            logger.info("venue page %s: %s", u, type(exc).__name__)
            continue
        if found:
            return found, u
    return [], ""


def website(name: str, city: str, *, session=requests) -> str:
    from .places import _nominatim_lock
    import rbd_pass_bot.places as places_mod
    with _nominatim_lock:
        time.sleep(max(0.0, 1.1 - (time.monotonic() - places_mod._nominatim_last)))
        r = session.get("https://nominatim.openstreetmap.org/search", headers=UA, timeout=20, params={
            "q": f"{name}, {city}" if city else name, "format": "jsonv2", "extratags": 1, "limit": 1,
            "countrycodes": "us"})
        places_mod._nominatim_last = time.monotonic()
    r.raise_for_status()
    hits = r.json()
    ex = (hits[0].get("extratags") or {}) if hits else {}
    site = ex.get("website") or ex.get("contact:website") or ex.get("url") or ""
    return site if site.startswith(("http://", "https://")) else ""


def photon_lots(venue: tuple[float, float], *, session=requests) -> list[Lot]:
    r = session.get("https://photon.komoot.io/reverse", headers=UA, timeout=20, params={
        "lat": venue[0], "lon": venue[1], "osm_tag": "amenity:parking", "radius": 1, "limit": 30, "lang": "en"})
    r.raise_for_status()
    out = []
    for f in r.json().get("features", []):
        p = f.get("properties") or {}
        name = (p.get("name") or "").strip()
        if not name or _PRIVATE.search(name):
            continue
        lon, lat = f["geometry"]["coordinates"]
        out.append(Lot(name, p.get("street", ""), round(km(venue, (lat, lon)) * 1000)))
    return sorted(out, key=lambda x: x.m)


def maps_link(venue_location: str) -> str:
    return "https://www.google.com/maps/search/?api=1&query=" + quote_plus(f"parking near {venue_location}")


class ParkingLookup:
    def __init__(self, store, *, site_of=None, read_site=None, lots=None):
        self.store = store
        self.site_of = site_of or website
        self.read_site = read_site or from_site
        self.lots = lots or photon_lots

    def get(self, name: str, city: str, location: str, venue: tuple[float, float], now: datetime,
            *, page: str = "") -> Parking:
        ck = f"parking:{venue[0]:.4f},{venue[1]:.4f}"
        cached = self.store.get_meta(ck)
        if cached and not page:
            c = json.loads(cached)
            if now - datetime.fromisoformat(c["at"]) < CACHE_FOR:
                return Parking(notes=c["notes"], source=c["source"], lots=[Lot(**x) for x in c["lots"]],
                               maps=maps_link(location))
        notes, source = [], ""
        try:
            if page:
                notes, source = self.read_site(page)
            if not notes:
                site = self.site_of(name, city)
                if site:
                    notes, source = self.read_site(site)
        except Exception as exc:
            logger.info("venue parking lookup failed: %s", type(exc).__name__)
        try:
            lots = self.lots(venue)
        except Exception as exc:
            logger.info("parking lots lookup failed: %s", type(exc).__name__)
            lots = []
        self.store.set_meta(ck, json.dumps({"at": now.isoformat(), "notes": notes, "source": source,
                                            "lots": [asdict(x) for x in lots]}))
        return Parking(notes=notes, source=source, lots=lots, maps=maps_link(location))
