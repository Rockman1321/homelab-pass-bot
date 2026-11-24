"""Games you're going to, from a team's subscribed ICS feed plus the dates in config, put on the bot's calendar."""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from .calwriter import CalEvent
from .config import GamesConfig

logger = logging.getLogger(__name__)


def parse_feed(text: str, tz: ZoneInfo) -> list[dict]:
    text = re.sub(r"\r?\n[ \t]", "", text)
    out = []
    for block in text.split("BEGIN:VEVENT")[1:]:
        f = {}
        for line in block.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                f.setdefault(k.split(";")[0].upper(), v.replace("\\,", ",").replace("\\;", ";").replace("\\n", " "))
        if "ECAL" in f.get("LOCATION", ""):
            continue
        try:
            start = datetime.strptime(f.get("DTSTART", ""), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        out.append({"start": start.astimezone(tz), "summary": f.get("SUMMARY", "").strip(),
                    "location": f.get("LOCATION", "").strip()})
    return out


def _opponent(summary: str, team: str) -> tuple[str, bool]:
    s = re.sub(r"^[^\w]+", "", summary).strip()
    m = re.match(r"(?P<away>.+?)\s+(?:@|at)\s+(?P<home>.+)$", s)
    if not m:
        return s, True
    if team.lower() in m["home"].lower():
        return m["away"].strip(), True
    return m["home"].strip(), False


def wanted(cfg: GamesConfig, feed: list[dict]) -> tuple[list[CalEvent], list[date]]:
    by_day: dict[date, dict] = {}
    for g in feed:
        if cfg.team.lower() in g["summary"].lower():
            by_day.setdefault(g["start"].date(), g)
    events, missing = [], []
    for d in cfg.going:
        g = by_day.get(d)
        if g is None:
            missing.append(d)
            continue
        opp, home = _opponent(g["summary"], cfg.team)
        start = g["start"]
        arrive = start - timedelta(minutes=cfg.arrive_minutes)
        events.append(CalEvent(
            key=f"{cfg.key}-{d.isoformat()}",
            title=f"{cfg.emoji} {cfg.short} {'vs' if home else '@'} {opp}".strip(),
            start=start, end=start + timedelta(minutes=cfg.length_minutes),
            location=g["location"],
            description=f"Puck drop {start:%-I:%M %p}. Arrive by {arrive:%-I:%M %p}. "
                        f"Added by pass-bot from the {cfg.short} schedule."))
    return events, missing


def fetch_feed(cfg: GamesConfig, tz: ZoneInfo) -> list[dict]:
    r = requests.get(cfg.feed_url, timeout=30)
    r.raise_for_status()
    return parse_feed(r.text, tz)
