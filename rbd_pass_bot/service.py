"""One poll cycle: collect, decide whether anything changed, build the brief, publish to HA and Matrix."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, datetime, timedelta

from . import ollama, outbox
from .brief import Brief, build_brief, new_today_events
from .collectors import collect_all
from .collectors.ha import HomeAssistant
from .config import Config
from .db import Store
from .models import Collected
from .todos import send_due_soon, send_evening

logger = logging.getLogger(__name__)


def _hash(snapshot: dict) -> str:
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def is_morning_due(config: Config, store: Store, now: datetime) -> bool:
    return now.time() >= config.morning_brief_at and not store.has_morning_brief(now.date().isoformat())


def email_items(email: dict) -> tuple[list[tuple], list[tuple]]:
    flags = [(f"outlook-flag:{m['id']}", f"📧 {m['subject']} ({m['sender']})", m["due"], None)
             for m in email.get("flagged", [])]
    flagged_convs = {m["conversation_id"] for m in email.get("flagged", [])}
    awaiting = [(f"outlook-reply:{m['conversation_id']}", f"Reply to {m['sender']}: {m['subject']}",
                 None, m["received"])
                for m in email.get("awaiting", []) if m["conversation_id"] not in flagged_convs]
    return flags, awaiting


def _track_todos(collected: Collected, store: Store, now: datetime, *, write: bool) -> None:
    today = now.date().isoformat()
    if write and "Home Assistant to-dos" not in collected.failed:
        store.sync_todos([(t.uid, t.title, t.due.isoformat() if t.due else None) for t in collected.tasks], today)
        store.set_meta("todos_synced_date", today)
    if write and collected.email is not None and "email" not in collected.failed:
        flags, awaiting = email_items(collected.email)
        store.sync_todos(flags, today, source="outlook-flag")
        store.sync_todos(awaiting, today, source="outlook-reply")
        if collected.email.get("waiting") is not None:
            from . import waiting
            store.sync_todos(waiting.todo_rows(collected.email["waiting"]), today, source="outlook-waiting")
    if write and collected.bills is not None and "bills" not in collected.failed:
        from . import bills
        store.sync_todos(bills.todo_rows(collected.bills["found"], collected.bills.get("holds")), today, source="bill")
    seen = {r["uid"]: date.fromisoformat(r["first_seen"]) for r in store.todos()}
    for t in collected.tasks:
        t.first_seen = seen.get(t.uid)


def _gather_needs(config: Config, store: Store, collected: Collected, now: datetime) -> None:
    from . import holidays, needs
    if getattr(getattr(config, "holidays", None), "enabled", False):
        collected.holidays = holidays.between(now.date(), now.date() + timedelta(days=config.lookahead_days), config)
    try:
        collected.needs = needs.gather(config, store, now)
    except Exception as exc:
        logger.error("needs-you list failed: %s", exc)


def preview(config: Config, store: Store, now: datetime, *, headline: bool = True) -> Brief:
    collected = collect_all(config, now, store)
    _track_todos(collected, store, now, write=False)
    _gather_needs(config, store, collected, now)
    baseline = store.morning_snapshot(before=now.date().isoformat())
    return build_brief(collected, now, baseline, _headline_fn(config) if headline else (lambda p: ""))


def _headline_fn(config: Config):
    return (lambda p: ollama.generate(config.ollama, p)) if config.ollama.headline else None


def run_cycle(config: Config, store: Store, now: datetime, *, force: bool = False) -> Brief | None:
    today = now.date().isoformat()
    morning = is_morning_due(config, store, now)
    collected = collect_all(config, now, store)
    from .ask import Calendar
    Calendar.remember(collected.events, collected.failed, now, config.lookahead_days)
    _track_todos(collected, store, now, write=True)
    _gather_needs(config, store, collected, now)
    if "Home Assistant to-dos" not in collected.failed:
        try:
            send_due_soon(config, store, collected.tasks, now)
        except Exception as exc:
            logger.error("due-soon ping failed: %s", exc)
        try:
            send_evening(config, store, collected.tasks, now)
        except Exception as exc:
            logger.error("evening nudge failed: %s", exc)

    probe = build_brief(collected, now, store.morning_snapshot(before=today), lambda p: "")
    input_hash = _hash({"facts": probe.facts, "date": today})
    if not (morning or force) and input_hash == store.get_meta("last_input_hash"):
        logger.info("no input changes, nothing to publish")
        return None

    brief = build_brief(collected, now, store.morning_snapshot(before=today), _headline_fn(config))
    kind = "morning" if morning else "update"
    brief_id = store.add_brief(kind=kind, local_date=today, status=brief.status, markdown=brief.markdown,
                               snapshot=brief.snapshot, degraded=brief.degraded)

    published = False
    try:
        HomeAssistant(config.home_assistant, config.tz).publish_brief(brief.status, brief.markdown, brief.degraded)
        store.mark(brief_id, published_ha=True)
        published = True
    except Exception as exc:
        logger.error("HA publish failed: %s", exc)

    if config.matrix.enabled:
        try:
            if morning:
                outbox.say(config.matrix, store, brief.markdown)
                store.mark(brief_id, posted_matrix=True)
                store.set_meta("announced_today", json.dumps({"date": today, "keys": []}))
            else:
                _announce_new_events(config, store, brief, now)
        except Exception as exc:
            logger.error("Matrix post failed: %s", exc)

    if published:
        store.set_meta("last_input_hash", input_hash)
    logger.info("published %s brief #%d: %s", kind, brief_id, brief.status)
    return brief


def _announce_new_events(config: Config, store: Store, brief: Brief, now: datetime) -> None:
    today = now.date().isoformat()
    state = json.loads(store.get_meta("announced_today", "{}") or "{}")
    already = set(state.get("keys", [])) if state.get("date") == today else set()
    new = new_today_events(store.morning_snapshot(on=today), brief.snapshot, already, now)
    if not new:
        return
    outbox.say(config.matrix, store, "**New on the calendar:**\n" + "\n".join(f"- {label}" for _, label in new),
               notice=True)
    store.set_meta("announced_today", json.dumps({"date": today, "keys": sorted(already | {k for k, _ in new})}))
