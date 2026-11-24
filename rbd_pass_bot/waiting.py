"""Waiting on: mail you sent to a person that hasn't had a reply, from headers only."""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger(__name__)

STATE = "waiting_state"
_REPLY = re.compile(r"^\s*(re|fwd?|fw|aw|wg)\s*:", re.IGNORECASE)
_SELECT = ("id,conversationId,subject,toRecipients,sentDateTime,"
           "microsoft.graph.eventMessage/meetingMessageType")


def _addr(r: dict | None) -> str:
    return ((r or {}).get("emailAddress") or {}).get("address", "").lower()


def _name(r: dict | None) -> str:
    e = (r or {}).get("emailAddress") or {}
    return (e.get("name") or e.get("address") or "").strip()


def _when(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def candidates(sent: list[dict], own: set[str], automated: list[str]) -> list[dict]:
    patterns = [re.compile(p, re.IGNORECASE) for p in automated]
    first: dict[str, dict] = {}
    for m in sent:
        conv, when = m.get("conversationId"), m.get("sentDateTime")
        if not conv or not when or _REPLY.match(m.get("subject") or ""):
            continue
        if (m.get("meetingMessageType") or "none") != "none":
            continue
        people = [r for r in m.get("toRecipients") or []
                  if _addr(r) and _addr(r) not in own and not any(p.search(_addr(r)) for p in patterns)]
        if not people:
            continue
        if conv not in first or _when(when) < _when(first[conv]["sentDateTime"]):
            first[conv] = {**m, "_people": people}
    out = []
    for m in first.values():
        names = [_name(r) for r in m["_people"]]
        out.append({"conversation_id": m["conversationId"],
                    "to": names[0] + (f" +{len(names) - 1}" if len(names) > 1 else ""),
                    "subject": (m.get("subject") or "(no subject)").strip(),
                    "sent_at": m["sentDateTime"]})
    return sorted(out, key=lambda c: c["sent_at"])


def answered(graph, mailbox: str, conv: str, after: datetime, own: set[str]) -> bool:
    msgs = graph.get(f"/users/{mailbox}/messages", {
        "$filter": f"conversationId eq '{conv.replace(chr(39), chr(39) * 2)}'",
        "$select": "from,receivedDateTime", "$top": "50"})
    return any(_addr(m.get("from")) not in own and m.get("receivedDateTime") and _when(m["receivedDateTime"]) > after
               for m in msgs)


def own_addresses(cfg) -> set[str]:
    return {a.lower() for a in [cfg.mailbox, *cfg.waiting.own_addresses] if a}


def collect(graph, cfg, store, now: datetime, tz) -> list[dict]:
    w = cfg.waiting
    own = own_addresses(cfg)
    state = load(store)
    since = (now - timedelta(days=w.window_days)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sent = graph.get(f"/users/{cfg.mailbox}/mailFolders/sentitems/messages", {
        "$filter": f"sentDateTime ge {since}", "$select": _SELECT, "$orderby": "sentDateTime desc", "$top": "200"})
    out = []
    for c in candidates(sent, own, cfg.automated_senders):
        conv = c["conversation_id"]
        if conv in state["answered"] or conv in state["dropped"]:
            continue
        at = _when(c["sent_at"])
        if now - at < timedelta(days=w.waiting_days):
            continue
        if answered(graph, cfg.mailbox, conv, at, own):
            state["answered"][conv] = now.date().isoformat()
            continue
        out.append({"conversation_id": conv, "to": c["to"], "subject": c["subject"],
                    "sent": at.astimezone(tz).date().isoformat()})
    keep = (now - timedelta(days=w.window_days + 7)).date().isoformat()
    for k in ("answered", "dropped"):
        state[k] = {conv: d for conv, d in state[k].items() if d >= keep}
    save(store, state)
    return out


def load(store) -> dict:
    try:
        state = json.loads(store.get_meta(STATE) or "{}")
    except ValueError:
        state = {}
    return {"answered": dict(state.get("answered") or {}), "dropped": dict(state.get("dropped") or {})}


def save(store, state: dict) -> None:
    store.set_meta(STATE, json.dumps(state))


def drop(store, conv: str, today: date) -> None:
    state = load(store)
    state["dropped"][conv] = today.isoformat()
    save(store, state)


def todo_rows(items: list[dict]) -> list[tuple]:
    return [(f"outlook-waiting:{i['conversation_id']}", f"Waiting on {i['to']}: {i['subject']}", None, i["sent"])
            for i in items]
