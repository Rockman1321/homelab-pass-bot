"""Stale-reminder pings: once a day, the to-dos that have sat too long, with backoff so an ignored one doesn't nag daily."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime

from . import matrix
from .collectors import classify
from .config import Config
from .db import Store

logger = logging.getLogger(__name__)


@dataclass
class Ping:
    uid: str
    title: str
    reason: str


def _short_date(d: date) -> str:
    return d.strftime("%a %b %-d")


def due_pings(rows, today: date, config: Config) -> list[Ping]:
    cfg = config.reminders
    out = []
    for r in rows:
        _, person, _ = classify(r["title"], config.person_prefixes)
        if person in cfg.skip_people:
            continue
        if r["source"] == "bill":
            age = (today - date.fromisoformat(r["first_seen"])).days
            if age < config.email.bills.ping_after_days:
                continue
            if r["due"] and date.fromisoformat(r["due"]) >= today:
                continue
            reason = f"no payment seen {age}d" + (f" · usual payment was due by {_short_date(date.fromisoformat(r['due']))}"
                                                  if r["due"] else "")
        elif r["source"] == "outlook-waiting":
            age = (today - date.fromisoformat(r["first_seen"])).days
            if age < config.email.waiting.waiting_days:
                continue
            reason = f"no reply {age}d"
        elif r["due"]:
            due = date.fromisoformat(r["due"])
            if due >= today:
                continue
            reason = f"overdue since {_short_date(due)}"
        else:
            age = (today - date.fromisoformat(r["first_seen"])).days
            if age < cfg.stale_after_days:
                continue
            reason = f"{'waiting' if r['source'] in ('wedding', 'outlook-reply') else 'open'} {age}d"
        if r["last_pinged"]:
            gap = cfg.backoff_days[min(r["ping_count"], len(cfg.backoff_days)) - 1]
            if (today - date.fromisoformat(r["last_pinged"])).days < gap:
                continue
        out.append(Ping(uid=r["uid"], title=r["title"], reason=reason))
    return out


def format_pings(pings: list[Ping]) -> str:
    lines = [f"- {p.title} · {p.reason}" for p in pings]
    return "**Reminders sitting a while:**\n" + "\n".join(lines)


def run_daily_ping(config: Config, store: Store, now: datetime) -> list[Ping] | None:
    if not (config.reminders.enabled and config.matrix.enabled):
        return None
    today = now.date().isoformat()
    if now.time() < config.reminders.ping_at or store.get_meta("reminder_ping_date") == today:
        return None
    if store.get_meta("todos_synced_date") != today:
        logger.warning("skipping reminder ping: to-do list not synced today")
        return None

    pings = due_pings(store.todos(), now.date(), config)
    if pings:
        matrix.send(config.matrix, format_pings(pings), notice=True)
        store.mark_pinged([p.uid for p in pings], today)
        logger.info("reminder ping sent: %d item(s)", len(pings))
    store.set_meta("reminder_ping_date", today)
    return pings
