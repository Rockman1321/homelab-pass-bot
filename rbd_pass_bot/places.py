"""Place lookup for calendar events: OpenStreetMap first (keyless), Google Places only if a key is set."""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

import requests

from .config import PlacesConfig
from .db import Store

logger = logging.getLogger(__name__)

UA = {"User-Agent": "rbd-pass-bot/1.0 (personal homelab assistant)"}
CACHE_FOR = timedelta(days=90)
MISS_CACHE_FOR = timedelta(days=1)
FAR_KM = 500
_STATS = "places_stats"
_nominatim_lock = threading.Lock()
_nominatim_last = 0.0
_ABBR = {"north": "N", "south": "S", "east": "E", "west": "W", "avenue": "Ave", "street": "St", "road": "Rd",
         "boulevard": "Blvd", "drive": "Dr", "lane": "Ln", "court": "Ct", "place": "Pl", "parkway": "Pkwy",
         "highway": "Hwy", "terrace": "Ter", "circle": "Cir"}
_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO",
    "connecticut": "CT", "delaware": "DE", "district of columbia": "DC", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA",
    "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO", "montana": "MT",
    "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
    "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC", "south dakota": "SD",
    "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY"}
ADDRESS = re.compile(r"^\d+[a-z]?\s+(?!(?:am|pm|a\.m\.|p\.m\.|hours?|hrs?|minutes?|mins?)\b)[a-z0-9.]+(?:\s+\S+)+", re.I)


@dataclass(frozen=True)
class Place:
    name: str
    address: str
    lat: float
    lon: float
    source: str

    @property
    def location(self) -> str:
        if not self.address:
            return self.name
        return self.address if self.address.startswith(self.name) else f"{self.name}, {self.address}"

    @property
    def short(self) -> str:
        bits = [b.strip() for b in self.address.split(",") if b.strip()]
        if bits and bits[0] == self.name:
            return f"**{bits[0]}**" + (f", {bits[1]}" if len(bits) > 1 else "")
        tail = ", ".join(bits[:2])
        return f"**{self.name}**" + (f", {tail}" if tail else "")


def _street(line: str) -> str:
    return " ".join(_ABBR.get(w.lower(), w) for w in line.split())


def _addr(number: str | None, street: str | None, city: str | None, state: str | None) -> str:
    first = " ".join(x for x in (number, _street(street) if street else None) if x)
    st = _STATES.get((state or "").lower(), state or "")
    return ", ".join(x for x in (first, city, st) if x)


def km(a: tuple[float, float], b: tuple[float, float]) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))


def photon(query: str, home: tuple[float, float], *, session=requests) -> list[Place]:
    r = session.get("https://photon.komoot.io/api/", headers=UA, timeout=20,
                    params={"q": query, "lat": home[0], "lon": home[1], "limit": 8, "lang": "en"})
    r.raise_for_status()
    out = []
    for f in r.json().get("features", []):
        p, (lon, lat) = f.get("properties", {}), f["geometry"]["coordinates"]
        name = p.get("name") or " ".join(x for x in (p.get("housenumber"), p.get("street")) if x)
        if name:
            out.append(Place(name, _addr(p.get("housenumber"), p.get("street"), p.get("city") or p.get("town")
                                         or p.get("village") or p.get("district"), p.get("state")),
                             float(lat), float(lon), "photon"))
    return out


def nominatim(query: str, home: tuple[float, float], *, session=requests, bounded: bool = True) -> list[Place]:
    global _nominatim_last
    with _nominatim_lock:
        time.sleep(max(0.0, 1.1 - (time.monotonic() - _nominatim_last)))
        d = 0.6
        params = {"q": query, "format": "jsonv2", "addressdetails": 1, "limit": 5, "countrycodes": "us"}
        if bounded:
            params.update(viewbox=f"{home[1] - d},{home[0] + d},{home[1] + d},{home[0] - d}", bounded=1)
        r = session.get("https://nominatim.openstreetmap.org/search", headers=UA, timeout=20, params=params)
        _nominatim_last = time.monotonic()
    r.raise_for_status()
    out = []
    for x in r.json():
        a = x.get("address", {})
        name = x.get("name") or x["display_name"].split(",")[0]
        out.append(Place(name, _addr(a.get("house_number"), a.get("road"), a.get("city") or a.get("town")
                                     or a.get("village") or a.get("suburb"), a.get("state")),
                         float(x["lat"]), float(x["lon"]), "nominatim"))
    return out


def google(query: str, home: tuple[float, float], key: str, radius_km: float, *, session=requests) -> list[Place]:
    r = session.post("https://places.googleapis.com/v1/places:searchText", timeout=20,
                     headers={"X-Goog-Api-Key": key,
                              "X-Goog-FieldMask": "places.displayName,places.formattedAddress,places.location"},
                     json={"textQuery": query, "maxResultCount": 5, "locationBias": {"circle": {
                         "center": {"latitude": home[0], "longitude": home[1]},
                         "radius": min(50000.0, radius_km * 1000)}}})
    r.raise_for_status()
    out = []
    for x in r.json().get("places", []):
        addr = re.sub(r",\s*(?:USA|United States)$", "", x.get("formattedAddress", ""))
        addr = re.sub(r"\s+\d{5}(?:-\d{4})?$", "", addr)
        out.append(Place(x.get("displayName", {}).get("text", ""), addr,
                         x["location"]["latitude"], x["location"]["longitude"], "google"))
    return out


_GENERIC = {"the", "a", "an", "in", "at", "of", "on", "and", "by", "near", "theatre", "theater", "hall", "bar",
            "grill", "restaurant", "pub", "club", "arena", "center", "centre", "stadium", "hotel", "inn", "cafe",
            "café", "park", "venue", "room", "ballroom", "house", "lounge", "music", "live", "auto", "automotive",
            "shop", "store", "st", "street", "ave", "avenue", "rd", "road", "il", "wi"}
_IN_CITY = re.compile(r"^(?:the\s+)?(?P<name>.+?)\s+in\s+(?P<city>[a-z .'-]{3,30}?)(?:,?\s+(?:il|wi|mn|mi|ia))?$", re.I)


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower().replace("é", "e")))


def relevant(query: str, p: Place) -> bool:
    if ADDRESS.match(query.strip()):
        return True
    m = _IN_CITY.match(query.strip())
    key = _words(m["name"] if m else query) - _GENERIC - (_words(m["city"]) if m else set())
    return not key or bool(key & _words(f"{p.name} {p.address}"))


def far_query(query: str) -> str:
    m = _IN_CITY.match(query.strip())
    return f"{m['name']}, {m['city']}" if m else query


class Places:
    def __init__(self, cfg: PlacesConfig, store: Store, home, *, providers=None):
        self.cfg = cfg
        self.store = store
        self._home = home
        self.providers = providers

    @property
    def home(self) -> tuple[float, float] | None:
        if callable(self._home):
            try:
                self._home = self._home()
            except Exception as exc:
                logger.warning("couldn't read home location: %s", type(exc).__name__)
                return None
        return self._home

    def _chain(self):
        if self.providers is not None:
            return self.providers
        chain = [("photon", photon), ("nominatim", nominatim)]
        if self.cfg.google_api_key:
            chain.append(("google", lambda q, h: google(q, h, self.cfg.google_api_key, self.cfg.radius_km)))
        return chain

    def _count(self, key: str) -> None:
        stats = json.loads(self.store.get_meta(_STATS) or "{}")
        stats[key] = stats.get(key, 0) + 1
        self.store.set_meta(_STATS, json.dumps(stats))

    def lookup(self, query: str, now: datetime) -> list[Place]:
        if not (self.cfg.enabled and self.home and query.strip()):
            return []
        norm = re.sub(r"\s+", " ", query.strip().lower())
        cached = self.store.get_meta(f"place:{norm}")
        if cached:
            c = json.loads(cached)
            if now - datetime.fromisoformat(c["at"]) < (CACHE_FOR if c["places"] else MISS_CACHE_FOR):
                return [Place(**p) for p in c["places"]]
        found: list[Place] = []
        seen: dict[str, list[Place]] = {}
        for limit in (self.cfg.radius_km, FAR_KM):
            chain = self._chain()
            if limit == FAR_KM and self.providers is None:
                chain = [*chain, ("nominatim", lambda q, h: nominatim(far_query(q), h, bounded=False))]
            for i, (name, fn) in enumerate(chain):
                name = name if i < len(self._chain()) else f"{name}_far"
                if name not in seen:
                    try:
                        seen[name] = fn(query, self.home)
                    except Exception as exc:
                        logger.warning("place lookup via %s failed: %s", name, type(exc).__name__)
                        seen[name] = []
                hits = [p for p in seen[name] if km(self.home, (p.lat, p.lon)) <= limit and relevant(query, p)]
                if hits:
                    self._count(f"{name}_hits")
                    found = _dedupe(hits)[:3]
                    break
            if found:
                break
        else:
            self._count("misses")
        self._count("lookups")
        self.store.set_meta(f"place:{norm}", json.dumps({"at": now.isoformat(),
                                                         "places": [asdict(p) for p in found]}))
        return found


def _dedupe(places: list[Place]) -> list[Place]:
    out, seen = [], set()
    for p in places:
        key = (p.name.lower(), round(p.lat, 3), round(p.lon, 3))
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out
