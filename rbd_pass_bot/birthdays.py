"""Birthdays and anniversaries from the contact birthdays calendar, merged with hand-made birthday events."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

_CONTACT_TITLE = re.compile(r"^\s*(🎂|💍)\s*(?P<name>.+?)(?:\s*\((?P<year>\d{4})\))?\s*$")
_FILLER = {"birthday", "birthdays", "bday", "b", "day", "party", "happy", "the", "s", "celebration", "dinner"}


@dataclass
class ContactDate:
    name: str
    kind: str
    year: int | None


def contact_title(summary: str) -> ContactDate | None:
    m = _CONTACT_TITLE.match(summary)
    if not m:
        return None
    year = int(m["year"]) if m["year"] else None
    if year is not None and year < 1800:
        year = None
    return ContactDate(m["name"].strip(), "birthday" if m[1] == "🎂" else "anniversary", year)


def display(cd: ContactDate, on: date) -> str:
    n = on.year - cd.year if cd.year and cd.year < on.year else None
    name = re.sub(r"[^\w).]+$", "", cd.name) or cd.name
    if cd.kind == "birthday":
        return f"{name}'s birthday" + (f" (turns {n})" if n else "")
    return f"{name}'s anniversary" + (f" ({n} years)" if n else "")


def name_tokens(text: str) -> set[str]:
    text = re.sub(r"['’]s\b", " ", text.lower())
    words = re.split(r"[^\w]+", text)
    return {w for w in words if w and not any(ch.isdigit() for ch in w) and w != "_" and w not in _FILLER}


def same_person(event_title: str, contact_name: str, same_day: bool = False) -> bool:
    ev, ct = name_tokens(event_title), name_tokens(contact_name)
    return bool(ev) and (ev <= ct or same_day and len(ct) >= 2 and ct <= ev)


@dataclass
class Contact:
    name: str
    birthday: tuple[int, int] | None
    year: int | None


def parse_vcards(text: str) -> list[Contact]:
    out = []
    text = text.replace("&#13;", "").replace("\r\n", "\n")
    for card in re.findall(r"BEGIN:VCARD.*?END:VCARD", text, re.S):
        card = re.sub(r"\n[ \t]", "", card)
        fn = re.search(r"^FN[^:\n]*:(.*)$", card, re.M)
        if not fn or not fn[1].strip() or re.search(r"^X-ADDRESSBOOKSERVER-KIND[^:\n]*:group", card, re.M | re.I):
            continue
        name = fn[1].strip().replace("\\,", ",").replace("&amp;", "&")
        bd = re.search(r"^BDAY([^:\n]*):(.*)$", card, re.M)
        birthday = year = None
        if bd:
            m = re.search(r"(\d{4}|--)-?(\d{2})-?(\d{2})", bd[2])
            if m:
                birthday = (int(m[2]), int(m[3]))
                year = int(m[1]) if m[1] != "--" and "OMIT-YEAR" not in bd[1].upper() else None
                if year is not None and year < 1800:
                    year = None
        out.append(Contact(name, birthday, year))
    return out


def fetch_contacts(config) -> list[Contact]:
    import requests
    from .contacts import nextcloud_url
    cs = config.calendar_sync
    body = ('<c:addressbook-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">'
            '<d:prop><c:address-data/></d:prop></c:addressbook-query>')
    r = requests.request("REPORT", nextcloud_url(config), auth=(cs.username, cs.password), data=body,
                         headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"}, timeout=60)
    r.raise_for_status()
    return parse_vcards(r.text)


@dataclass
class BirthdayEvent:
    title: str
    day: date
    calendar: str


def report(events: list[BirthdayEvent], contacts: list[Contact], shared: set[str]) -> list[str]:
    lines: list[str] = []
    groups: dict[str, list[str]] = {"covered": [], "add": [], "differs": [], "none": [], "ambiguous": []}
    for ev in sorted(events, key=lambda e: (e.day.month, e.day.day)):
        where = "shared, Sam sees it" if ev.calendar in shared else ev.calendar
        when = f"{ev.day:%b %-d}"
        found = [c for c in contacts if same_person(ev.title, c.name)]
        on_day = [c for c in found if c.birthday == (ev.day.month, ev.day.day)]
        if len(found) > 1 and len(on_day) == 1:
            found = on_day
        if not found:
            found = [c for c in contacts if c.birthday == (ev.day.month, ev.day.day)
                     and same_person(ev.title, c.name, same_day=True)]
        if not found:
            groups["none"].append(f"{when}  {ev.title}  ({where}): no contact by that name; stays an event")
        elif len(found) > 1:
            groups["ambiguous"].append(f"{when}  {ev.title}  ({where}): matches "
                                       + ", ".join(c.name for c in found[:4]))
        else:
            c = found[0]
            if c.birthday is None:
                groups["add"].append(f"{when}  {ev.title}  ({where}) -> add birthday {when} to {c.name}")
            elif c.birthday == (ev.day.month, ev.day.day):
                groups["covered"].append(f"{when}  {ev.title}  ({where}) = {c.name}'s contact birthday")
            else:
                groups["differs"].append(f"{when}  {ev.title}  ({where}) but {c.name}'s contact says "
                                         f"{date(2000, *c.birthday):%b %-d}")
    heads = {
        "covered": "Already on the contact (the brief shows it once). Delete the event unless Sam should see it:",
        "add": "Contact found, no birthday on it. Add it on your phone, then decide on the event:",
        "differs": "Contact has a different date. Check which is right:",
        "ambiguous": "More than one contact matches. Add the birthday to the right one by hand:",
        "none": "No matching contact (pets, people not in your contacts). These stay as events:",
    }
    for key in ("covered", "add", "differs", "ambiguous", "none"):
        if groups[key]:
            lines += [heads[key]] + [f"  {l}" for l in groups[key]] + [""]
    only = sorted((c for c in contacts if c.birthday and not any(
                      same_person(e.title, c.name, same_day=c.birthday == (e.day.month, e.day.day))
                      for e in events)), key=lambda c: c.birthday)
    lines.append(f"Birthdays only on contacts (new to the brief): {len(only)}")
    lines += [f"  {date(2000, *c.birthday):%b %-d}  {c.name}" for c in only]
    return lines
