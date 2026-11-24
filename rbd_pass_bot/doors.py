'Parses "doors at 7" style times for shows from chat, event text and ticket pages.'
from __future__ import annotations

import re
from datetime import datetime, time, timedelta

from .when import clock

DOORS = re.compile(r"[,;(]?\s*\bdoors?(?:\s+open(?:s|ing)?)?(?:\s+(?:at|@))?:?\s+"
                   r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm|a\.m\.|p\.m\.)?\)?", re.I)
SEATED = re.compile(r"\b(?:seated|reserved seat(?:s|ing)?|assigned seat(?:s|ing)?|seats? \w*\d|row \w+|section \w+)\b",
                    re.I)
SHOW = re.compile(r"\b(?:concert|show|gig|comedy|comedian|festival|fest|theat(?:er|re)|musical|tour|"
                  r"live music|band|dj set|symphony|opera|standup|stand-up)\b", re.I)
CHAT_NOTE = "Added from chat by pass-bot."


def find(text: str) -> tuple[str, time | None]:
    m = DOORS.search(text)
    if not m:
        return text, None
    t = clock(int(m["h"]), int(m["m"] or 0), m["ap"] or "")
    rest = re.sub(r"\s{2,}", " ", (text[:m.start()] + " " + text[m.end():])).strip(" ,;")
    return rest, t


def at(doors: time | None, start: datetime) -> datetime | None:
    if doors is None:
        return None
    d = start.replace(hour=doors.hour, minute=doors.minute, second=0, microsecond=0)
    if d > start or start - d > timedelta(hours=6):
        later = d + timedelta(hours=12)
        if later <= start and start - later <= timedelta(hours=6):
            d = later
    return d if d <= start and start - d <= timedelta(hours=6) else None


def from_event(text: str, start: datetime) -> datetime | None:
    return at(find(text)[1], start)


def description(doors: datetime | None, seated: bool = False, parking: str = "") -> str:
    bits = []
    if doors is not None:
        bits.append(f"Doors {doors:%-I:%M %p}{' (seated)' if seated else ''}.")
    if parking:
        bits.append(f"Parking: {parking}")
    return " ".join([*bits, CHAT_NOTE])


PARKING_NOTE = re.compile(r"Parking: (.+?)(?= Added from chat by pass-bot\.|$)")


def short(t: datetime) -> str:
    return f"{t:%-I:%M %p}".replace(":00 ", " ")
