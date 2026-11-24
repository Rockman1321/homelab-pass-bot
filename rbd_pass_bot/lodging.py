"""Out-of-town events: asks whether you're staying over and suggests hotels near the venue from OpenStreetMap."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from urllib.parse import quote_plus

import requests

from .config import LodgingConfig
from .db import Store
from .places import UA, km

logger = logging.getLogger(__name__)

OVERPASS = ["https://overpass-api.de/api/interpreter",
            "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]
CACHE_FOR = timedelta(days=30)
DRIVE_KM = 8.0
WALK_KMH = 4.8 / 1.3

BRANDS = {
    "Marriott Bonvoy": ["Marriott", "JW Marriott", "Courtyard", "SpringHill Suites", "Fairfield", "Residence Inn",
                        "TownePlace Suites", "Sheraton", "Westin", "W Hotels", "Renaissance", "AC Hotel", "Aloft",
                        "Moxy", "Element", "Four Points", "Le Méridien", "Le Meridien", "Autograph Collection",
                        "Tribute Portfolio", "Ritz-Carlton", "St. Regis", "Delta Hotels", "Gaylord", "Edition",
                        "Luxury Collection", "City Express"],
    "Hilton Honors": ["Hilton", "Hampton", "Homewood Suites", "Home2 Suites", "DoubleTree", "Embassy Suites",
                      "Hilton Garden Inn", "Tru by Hilton", "Canopy", "Curio", "Tapestry", "Conrad", "Waldorf Astoria",
                      "Motto", "Tempo", "Spark by Hilton", "LivSmart", "Signia", "Graduate"],
    "Wyndham Rewards": ["Wyndham", "La Quinta", "Days Inn", "Super 8", "Ramada", "Microtel", "Baymont", "Wingate",
                        "Hawthorn Suites", "TRYP", "Trademark Collection", "Howard Johnson", "Travelodge",
                        "AmericInn", "Dolce", "Registry Collection", "Esplendor"],
    "Choice Privileges": ["Comfort Inn", "Comfort Suites", "Comfort", "Quality Inn", "Sleep Inn", "Clarion", "Cambria",
                          "Econo Lodge", "Rodeway Inn", "MainStay Suites", "Suburban Studios", "WoodSpring Suites",
                          "Ascend", "Everhome", "Radisson", "Country Inn & Suites", "Park Plaza"],
}
_SHORT = {"Marriott Bonvoy": "Bonvoy", "Hilton Honors": "Hilton Honors", "Wyndham Rewards": "Wyndham Rewards",
          "Choice Privileges": "Choice Privileges"}
_BRAND_LIST = sorted(((b, p) for p, bs in BRANDS.items() for b in bs), key=lambda x: -len(x[0]))


def brand_of(name: str, brand_tag: str = "") -> tuple[str, str]:
    for text in (brand_tag, name):
        for b, prog in _BRAND_LIST:
            if re.search(r"(?<![a-z])" + re.escape(b.lower()) + r"(?![a-z])", text.lower()):
                return b, prog
    return "", ""


@dataclass(frozen=True)
class Hotel:
    name: str
    address: str
    lat: float
    lon: float
    brand: str = ""
    program: str = ""
    km: float = 0.0

    @property
    def walk(self) -> int:
        return max(1, round(self.km / WALK_KMH * 60))

    @property
    def location(self) -> str:
        return f"{self.name}, {self.address}" if self.address else self.name

    @property
    def link(self) -> str:
        return "https://www.google.com/maps/search/?api=1&query=" + quote_plus(self.location)

    def line(self, n: int) -> str:
        prog = f" ({_SHORT.get(self.program, self.program)})" if self.program else ""
        far = f"{self.walk} min walk" if self.km <= 2.5 else f"{self.km:.1f} km, a short drive"
        return f"{n}. **{self.name}**{prog}, {far}"


def overpass(lat: float, lon: float, radius_m: int, *, session=requests) -> list[dict]:
    q = f'[out:json][timeout:25];nwr["tourism"="hotel"](around:{radius_m},{lat:.5f},{lon:.5f});out center tags;'
    err: Exception | None = None
    for url in OVERPASS:
        try:
            r = session.post(url, data={"data": q}, headers=UA, timeout=60)
            r.raise_for_status()
            return r.json().get("elements", [])
        except Exception as exc:
            logger.info("overpass %s: %s", url.split("/")[2], type(exc).__name__)
            err = exc
    raise err if err else RuntimeError("no overpass server")


def parse(elements: list[dict], venue: tuple[float, float]) -> list[Hotel]:
    out = []
    for e in elements:
        t = e.get("tags") or {}
        name = (t.get("name") or "").strip()
        lat = e.get("lat") or (e.get("center") or {}).get("lat")
        lon = e.get("lon") or (e.get("center") or {}).get("lon")
        if not name or lat is None or lon is None:
            continue
        street = " ".join(x for x in (t.get("addr:housenumber"), t.get("addr:street")) if x)
        address = ", ".join(x for x in (street, t.get("addr:city"), t.get("addr:state")) if x)
        brand, prog = brand_of(name, t.get("brand", ""))
        out.append(Hotel(name, address, float(lat), float(lon), brand, prog, round(km(venue, (lat, lon)), 2)))
    return out


_FLAGSHIP = {"Marriott Bonvoy": "Marriott", "Hilton Honors": "Hilton", "Wyndham Rewards": "Wyndham",
             "Choice Privileges": "Comfort Inn"}


def photon_hotels(venue: tuple[float, float], queries: list[str], *, session=requests) -> list[Hotel]:
    feats = []
    r = session.get("https://photon.komoot.io/reverse", headers=UA, timeout=20, params={
        "lat": venue[0], "lon": venue[1], "osm_tag": "tourism:hotel", "radius": DRIVE_KM, "limit": 50, "lang": "en"})
    r.raise_for_status()
    feats += r.json().get("features", [])
    for q in queries:
        r = session.get("https://photon.komoot.io/api/", headers=UA, timeout=20, params={
            "q": q, "lat": venue[0], "lon": venue[1], "osm_tag": "tourism:hotel", "limit": 15, "lang": "en"})
        if r.ok:
            feats += r.json().get("features", [])
    out, seen = [], set()
    for f in feats:
        p = f.get("properties") or {}
        name = (p.get("name") or "").strip()
        lon, lat = f["geometry"]["coordinates"]
        d = round(km(venue, (lat, lon)), 2)
        k = (name.lower(), round(lat, 3), round(lon, 3))
        if not name or d > DRIVE_KM or k in seen:
            continue
        seen.add(k)
        street = " ".join(x for x in (p.get("housenumber"), p.get("street")) if x)
        address = ", ".join(x for x in (street, p.get("city"), p.get("state")) if x)
        brand, prog = brand_of(name)
        out.append(Hotel(name, address, float(lat), float(lon), brand, prog, d))
    return out


def from_place(p, venue: tuple[float, float]) -> Hotel:
    brand, prog = brand_of(p.name)
    return Hotel(p.name, p.address, p.lat, p.lon, brand, prog, round(km(venue, (p.lat, p.lon)), 2))


class Lodging:
    def __init__(self, cfg: LodgingConfig, store: Store, *, fetch=None):
        self.cfg, self.store = cfg, store
        self.fetch = fetch or self._default_fetch

    def _default_fetch(self, lat: float, lon: float, radius_m: int):
        queries = list(self.cfg.favorite_brands) + [_FLAGSHIP[p] for p in self.cfg.programs[:2] if p in _FLAGSHIP]
        try:
            hotels = photon_hotels((lat, lon), queries)
            if hotels:
                return hotels
        except Exception as exc:
            logger.info("photon hotels: %s", type(exc).__name__)
        return overpass(lat, lon, radius_m)

    def far(self, drive_minutes: float | None, km_away: float | None) -> bool:
        if not self.cfg.enabled:
            return False
        if drive_minutes is not None:
            return drive_minutes >= self.cfg.out_of_town_minutes
        return km_away is not None and km_away >= self.cfg.out_of_town_km

    def rank(self, hotels: list[Hotel]) -> list[Hotel]:
        order = {p: i for i, p in enumerate(self.cfg.programs)}
        fav = [b.lower() for b in self.cfg.favorite_brands]
        key = lambda h: (order.get(h.program, len(order)), 0 if h.brand.lower() in fav else 1, h.km)
        walk = sorted((h for h in hotels if h.km <= self.cfg.walk_km), key=key)[:self.cfg.show]
        extra = []
        for prog in self.cfg.programs[:2]:
            if any(h.program == prog for h in walk):
                continue
            theirs = sorted((h for h in hotels if h.program == prog and h.km <= DRIVE_KM), key=lambda h: h.km)
            if theirs:
                best = next((h for h in theirs if h.brand.lower() in fav and h.km <= theirs[0].km + 1.5), theirs[0])
                extra.append(best)
        return walk + extra

    def near(self, venue: tuple[float, float], now: datetime) -> list[Hotel] | None:
        ck = f"hotels8:{venue[0]:.4f},{venue[1]:.4f}"
        cached = self.store.get_meta(ck)
        if cached:
            c = json.loads(cached)
            if now - datetime.fromisoformat(c["at"]) < CACHE_FOR:
                return self.rank([Hotel(**h) for h in c["hotels"]])
        try:
            raw = self.fetch(venue[0], venue[1], int(DRIVE_KM * 1000))
            hotels = raw if raw and isinstance(raw[0], Hotel) else parse(raw, venue)
        except Exception as exc:
            logger.warning("hotel lookup failed: %s", type(exc).__name__)
            return None
        self.store.set_meta(ck, json.dumps({"at": now.isoformat(), "hotels": [asdict(h) for h in hotels]}))
        return self.rank(hotels)
