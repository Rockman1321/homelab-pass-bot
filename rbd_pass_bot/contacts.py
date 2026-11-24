"""Contact lookups in chat (address, phone, email, birthday, age) from a Nextcloud address book, read-only and cached."""
from __future__ import annotations

import logging
import re
import threading
import time as _time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime
from urllib.parse import quote_plus

logger = logging.getLogger(__name__)

CACHE_FOR = 600


@dataclass
class Card:
    name: str
    first: str = ""
    last: str = ""
    nicknames: list[str] = field(default_factory=list)
    org: str = ""
    phones: list[tuple[str, str]] = field(default_factory=list)
    emails: list[tuple[str, str]] = field(default_factory=list)
    addresses: list[tuple[str, str]] = field(default_factory=list)
    birthday: tuple[int, int] | None = None
    year: int | None = None


_LABELS = {"cell": "mobile", "mobile": "mobile", "iphone": "iPhone", "home": "home", "work": "work",
           "main": "main", "other": "other", "school": "school", "pager": "pager", "homepage": "home page"}
_SKIP_TYPES = {"pref", "voice", "internet", "x400", "text", "msg", "video", "postal", "parcel", "alex", "intl"}
_US = {"united states", "united states of america", "usa", "us", "u.s.", "u.s.a."}


def _unescape(v: str) -> str:
    return (v.replace("\\n", ", ").replace("\\N", ", ").replace("\\,", ",").replace("\\;", ";")
            .replace("\\\\", "\\").strip())


def _label(params: str, ab_label: str | None) -> str:
    if ab_label:
        m = re.fullmatch(r"_\$!<(.+)>!\$_", ab_label)
        word = (m[1] if m else ab_label).strip()
        return _LABELS.get(word.lower(), word.lower() if m else word)
    types = [t.lower() for t in re.findall(r"type=([^;:]+)", params, re.I) for t in t.split(",")]
    types = [t for t in types if t not in _SKIP_TYPES]
    if "fax" in types:
        rest = [t for t in types if t != "fax"]
        return f"{_LABELS.get(rest[0], rest[0])} fax" if rest else "fax"
    return _LABELS.get(types[0], types[0]) if types else ""


def _address(value: str) -> str:
    parts = [_unescape(p) for p in re.split(r"(?<!\\);", value)] + [""] * 7
    box, ext, street, city, region, postal, country = parts[:7]
    line = ", ".join(p for p in (box, ext, street, city) if p)
    tail = " ".join(p for p in (region, postal) if p)
    out = ", ".join(p for p in (line, tail) if p)
    if country and country.lower() not in _US:
        out = f"{out}, {country}" if out else country
    return out


def parse_vcards(text: str) -> list[Card]:
    out = []
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for raw in re.findall(r"BEGIN:VCARD.*?END:VCARD", text, re.S | re.I):
        raw = re.sub(r"\n[ \t]", "", raw)
        if re.search(r"^X-ADDRESSBOOKSERVER-KIND[^:\n]*:group", raw, re.M | re.I):
            continue
        lines = []
        for ln in raw.split("\n"):
            m = re.match(r"^(?:(?P<group>[\w-]+)\.)?(?P<prop>[A-Za-z-]+)(?P<params>[^:]*):(?P<value>.*)$", ln)
            if m:
                lines.append((m["group"] or "", m["prop"].upper(), m["params"], m["value"]))
        ab = {g: v for g, p, _, v in lines if p == "X-ABLABEL" and g}
        card = Card(name="")
        for g, prop, params, value in lines:
            label = _label(params, ab.get(g) if g else None)
            if prop == "FN":
                card.name = _unescape(value)
            elif prop == "N":
                bits = [_unescape(b) for b in re.split(r"(?<!\\);", value)] + ["", ""]
                card.last, card.first = bits[0], bits[1]
            elif prop == "NICKNAME":
                card.nicknames += [_unescape(n) for n in re.split(r"(?<!\\),", value) if n.strip()]
            elif prop == "ORG":
                card.org = ", ".join(b for b in (_unescape(x) for x in re.split(r"(?<!\\);", value)) if b)
            elif prop == "TEL" and value.strip():
                card.phones.append((label, _us_phone(_unescape(value).removeprefix("tel:"))))
            elif prop == "EMAIL" and value.strip():
                card.emails.append((label, _unescape(value)))
            elif prop == "ADR":
                a = _address(value)
                if a:
                    card.addresses.append((label, a))
            elif prop == "BDAY":
                m = re.search(r"(\d{4}|--)-?(\d{2})-?(\d{2})", value)
                if m:
                    card.birthday = (int(m[2]), int(m[3]))
                    y = int(m[1]) if m[1] != "--" else None
                    card.year = y if y and y >= 1800 and "OMIT-YEAR" not in params.upper() else None
        if not card.name:
            card.name = " ".join(p for p in (card.first, card.last) if p) or card.org
        if card.name:
            out.append(card)
    return out


_cache: dict[str, tuple[float, list[Card]]] = {}
_cache_lock = threading.Lock()


def addressbook_enabled(config) -> bool:
    c, cs = config.contacts_sync, config.calendar_sync
    return bool(c.enabled and c.addressbook and cs.url and cs.username and cs.password)


def nextcloud_url(config) -> str:
    cs = config.calendar_sync
    return f"{cs.url.rstrip('/')}/remote.php/dav/addressbooks/users/{cs.username}/{config.contacts_sync.addressbook}/"


def fetch(config) -> list[Card]:
    import requests
    url = nextcloud_url(config)
    with _cache_lock:
        hit = _cache.get(url)
        if hit and _time.monotonic() - hit[0] < CACHE_FOR:
            return hit[1]
    cs = config.calendar_sync
    body = ('<c:addressbook-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">'
            '<d:prop><c:address-data/></d:prop></c:addressbook-query>')
    r = requests.request("REPORT", url, auth=(cs.username, cs.password), data=body,
                         headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"}, timeout=60)
    r.raise_for_status()
    cards = parse_report(r.content)
    with _cache_lock:
        _cache[url] = (_time.monotonic(), cards)
    return cards


def _us_phone(n: str) -> str:
    m = re.fullmatch(r"\s*(?:\+?1)?(\d{3})(\d{3})(\d{4})\s*", n)
    return f"({m[1]}) {m[2]}-{m[3]}" if m else n.strip()


def parse_report(xml: bytes | str) -> list[Card]:
    root = ET.fromstring(xml)
    text = "\n".join(el.text or "" for el in root.iter("{urn:ietf:params:xml:ns:carddav}address-data"))
    return parse_vcards(text)


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.lower().replace("'s", "").replace("’s", ""))
            if w not in ("the", "my", "our", "of")]


def _near(a: str, b: str) -> bool:
    from .todos import _near as near
    return near(a, b)


def find(cards: list[Card], who: str, aliases: dict[str, str]) -> list[Card]:
    key = " ".join(_words(who))
    if not key:
        return []
    alias = {" ".join(_words(k)): v for k, v in aliases.items()}.get(key)
    if alias:
        exact = [c for c in cards if c.name.lower() == alias.lower()]
        return exact or find(cards, alias, {})
    want = key.split()
    scored = []
    for c in cards:
        have = set(_words(" ".join([c.name, c.first, c.last, c.org, *c.nicknames])))
        exact = sum(w in have for w in want)
        near = sum(1 for w in want if w not in have and any(
            _near(w, h) or (len(w) >= 3 and h.startswith(w)) for h in have))
        if exact + near == len(want):
            scored.append((exact, c))
    if not scored:
        return []
    best = max(s for s, _ in scored)
    out = [c for s, c in scored if s == best]
    full = [c for c in out if c.name.lower() == key]
    return full or out


_FIELD = {"address": "address", "addy": "address", "home address": "address", "mailing address": "address",
          "street address": "address",
          "number": "phone", "phone": "phone", "phone number": "phone", "cell": "phone", "cell number": "phone",
          "cell phone": "phone", "mobile": "phone", "mobile number": "phone", "home number": "phone",
          "work number": "phone", "phone #": "phone", "#": "phone",
          "email": "email", "email address": "email", "e-mail": "email",
          "birthday": "birthday", "bday": "birthday", "birth date": "birthday", "date of birth": "birthday",
          "info": "all", "contact info": "all", "contact details": "all",
          "contact card": "all"}
_F = "|".join(sorted((re.escape(k) for k in _FIELD), key=len, reverse=True))
_Q = r"(?:what(?:'s| is|s)|whats|give me|send me|tell me|get me|do (?:you|we|i) (?:have|know)|can you (?:give|send|get) me|i need)?"
_FORMS = [
    re.compile(r"^where (?:does|do) (?P<who>.+?) live(?: now| again)?$"),
    re.compile(r"^when(?:'s| is|s) (?P<who>.+?)(?:'s|s') (?:birthday|bday)$"),
    re.compile(r"^how old (?:is|will) (?P<who>.+?)(?: be| turning)?$"),
    re.compile(r"^(?:look up|lookup|pull up) (?:the contact (?:for )?)?(?P<who>.+)$"),
    re.compile(rf"^{_Q}\s*(?P<who>.+?)(?:'s|s')\s+(?P<field>{_F})(?:\s+again)?$"),
    re.compile(rf"^{_Q}\s*(?:the\s+)?(?P<field>{_F})\s+(?:for|of|on)\s+(?P<who>.+)$"),
]
_KIND = {0: "address", 1: "birthday", 2: "age", 3: "all"}


def parse(text: str) -> tuple[str, str] | None:
    t = re.sub(r"[?.!\s]+$", "", text.strip().lower()).replace("’", "'")
    for i, rx in enumerate(_FORMS):
        m = rx.match(t)
        if m:
            who = m["who"].strip()
            if who in ("the", "this", "that", "it", "his", "her", "their", "your", "my") or not who:
                return None
            return who, (_FIELD[m["field"]] if "field" in m.groupdict() and m["field"] else _KIND[i])
    return None


def _map(addr: str) -> str:
    return f"https://maps.apple.com/?q={quote_plus(addr)}"


def _next_birthday(c: Card, today: date) -> date:
    m, d = c.birthday
    for y in (today.year, today.year + 1):
        try:
            nb = date(y, m, d)
        except ValueError:
            nb = date(y, 3, 1)
        if nb >= today:
            return nb
    return nb


def _birthday_line(c: Card, today: date) -> str:
    nb = _next_birthday(c, today)
    day = nb.strftime("%B %-d")
    days = (nb - today).days
    when = "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days" if days < 60 else ""
    if c.year:
        age = nb.year - c.year
        tail = f"turns {age} " + (when or nb.strftime("%a %b %-d, %Y")) if days else f"turns {age} today"
        return f"{day}, {c.year} ({tail})"
    return f"{day}" + (f" ({when})" if when else "")


def _labelled(items: list[tuple[str, str]]) -> str:
    return " · ".join(f"{label} {v}" if label else v for label, v in items)


def answer(c: Card, kind: str, today: date) -> str:
    who = f"**{c.name}**"
    missing = f"{c.name} has no {{}} on the card. (Add it on your phone: the bot's copy is read-only.)"
    if kind == "address":
        if not c.addresses:
            return missing.format("address")
        lines = [f"🏠 {who}: {a}" + (f" ({label})" if label and len(c.addresses) > 1 else "")
                 + f" · [map]({_map(a)})" for label, a in c.addresses]
        return "\n".join(lines)
    if kind == "phone":
        return f"📞 {who}: {_labelled(c.phones)}" if c.phones else missing.format("phone number")
    if kind == "email":
        return f"✉️ {who}: {_labelled(c.emails)}" if c.emails else missing.format("email")
    if kind in ("birthday", "age"):
        if not c.birthday:
            return missing.format("birthday")
        if kind == "age" and not c.year:
            return f"🎂 {who}: {_birthday_line(c, today)}. The card has no birth year, so I can't tell the age."
        if kind == "age":
            nb = _next_birthday(c, today)
            now_age = nb.year - c.year - (0 if nb == today else 1)
            return f"🎂 {who} is {now_age}; birthday {_birthday_line(c, today)}."
        return f"🎂 {who}: {_birthday_line(c, today)}"
    lines = [f"📇 {who}" + (f" · {c.org}" if c.org and c.org != c.name else "")]
    if c.phones:
        lines.append(f"📞 {_labelled(c.phones)}")
    if c.emails:
        lines.append(f"✉️ {_labelled(c.emails)}")
    for label, a in c.addresses:
        lines.append(f"🏠 {label + ': ' if label else ''}{a} · [map]({_map(a)})")
    if c.birthday:
        lines.append(f"🎂 {_birthday_line(c, today)}")
    if len(lines) == 1:
        lines.append("Nothing else is on the card.")
    return "\n".join(lines)


class ContactChat:
    def __init__(self, config, *, fetch_cards=None):
        self.config = config
        self.fetch_cards = fetch_cards or (lambda: fetch(config))

    def handle(self, text: str, now: datetime) -> tuple[str, str, list[Card], str] | None:
        q = parse(text)
        if q is None:
            return None
        who, kind = q
        try:
            cards = self.fetch_cards()
        except Exception as exc:
            logger.warning("contact lookup: contacts unavailable: %s", type(exc).__name__)
            return "Can't reach the contacts right now.", "contact-error", [], kind
        aliases = getattr(getattr(self.config, "contacts", None), "aliases", {}) or {}
        found = find(cards, who, aliases)
        logger.info("contact lookup: %d match(es)", len(found))
        if not found:
            if kind == "all" or kind == "age":
                return None
            return f"I don't see a contact called “{who}”.", "contact-none", [], kind
        if len(found) > 1:
            lines = "\n".join(f"{n}. {c.name}" for n, c in enumerate(found[:5], 1))
            return f"Which one?\n{lines}", "contact-which", found[:5], kind
        return answer(found[0], kind, now.date()), f"contact-{kind}", [], kind
