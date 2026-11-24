'Mail-triggered actions: automated mail whose sender and subject mean "do something" becomes a to-do or a chat ping.'
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone

import requests

from . import outbox
from .collectors import imap
from .collectors.ha import HomeAssistant
from .collectors.outlook import Graph
from .config import Config, MailTrigger
from .db import Store

logger = logging.getLogger(__name__)

DONE_KEY = "mail_triggers_done"
KEEP_DONE = timedelta(days=30)
ESPN_NFL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"


def nfl_first_kickoff(after: datetime, tz, timeout: float = 15) -> datetime | None:
    for k in range(8):
        day = after.astimezone(tz).date() + timedelta(days=k)
        resp = requests.get(ESPN_NFL, params={"dates": day.strftime("%Y%m%d")}, timeout=timeout)
        resp.raise_for_status()
        starts = sorted(datetime.fromisoformat(e["date"].replace("Z", "+00:00"))
                        for e in resp.json().get("events", []))
        later = [s for s in starts if s > after]
        if later:
            return later[0].astimezone(tz)
    return None


DUE = {"nfl_first_kickoff": nfl_first_kickoff}


def _sender(m: dict) -> str:
    return (((m.get("from") or {}).get("emailAddress") or {}).get("address") or "").lower()


def matches(t: MailTrigger, m: dict) -> bool:
    addr = _sender(m)
    sender_ok = addr == t.sender or ("@" not in t.sender and addr.endswith("@" + t.sender))
    return sender_ok and re.search(t.subject, m.get("subject") or "", re.IGNORECASE) is not None


class MailTriggers:
    def __init__(self, config: Config, store: Store, *, graph: Graph | None = None, ha: HomeAssistant | None = None,
                 send=None, imap_fetch=None):
        self.config = config
        self.store = store
        self._graph = graph
        self._imap = imap_fetch
        lists = frozenset(t.todo_list for t in config.email.triggers if t.todo_list)
        self.ha = ha or HomeAssistant(config.home_assistant, config.tz, todo_write=lists)
        self.send = send or (lambda text: outbox.say(config.matrix, store, text))

    @property
    def graph(self) -> Graph:
        if self._graph is None:
            self._graph = Graph(self.config.email)
        return self._graph

    def run(self, now: datetime) -> list[str]:
        triggers = self.config.email.triggers
        done = json.loads(self.store.get_meta(DONE_KEY) or "{}")
        results = []
        for mbx in sorted({t.mailbox or self.config.email.mailbox for t in triggers}):
            mine = [t for t in triggers if (t.mailbox or self.config.email.mailbox) == mbx]
            since = now - timedelta(hours=max(t.max_age_hours for t in mine))
            msgs = self._messages(mbx, since)
            for m in msgs:
                received = datetime.fromisoformat(m["receivedDateTime"].replace("Z", "+00:00"))
                for t in mine:
                    key = f"{t.name}:{m['id']}"
                    if key in done or now - received > timedelta(hours=t.max_age_hours) or not matches(t, m):
                        continue
                    try:
                        result, ok = self._act(t, m, received, now), True
                    except Exception as exc:
                        logger.warning("mail trigger %s failed: %s", t.name, exc)
                        result, ok = f"failed: {exc}", False
                    if ok:
                        done[key] = now.isoformat()
                    self.store.log_action(sender="mail-trigger", message=f"{t.name}: {m.get('subject', '')}",
                                          intent={"kind": "mail-trigger", "trigger": t.name}, reply=result, ok=ok)
                    results.append(f"{t.name}: {result}")
        cutoff = now - KEEP_DONE
        done = {k: v for k, v in done.items() if datetime.fromisoformat(v) > cutoff}
        self.store.set_meta(DONE_KEY, json.dumps(done))
        return results

    def _messages(self, mbx: str, since: datetime) -> list[dict]:
        acct = next((a for a in getattr(self.config.email, "imap", []) if a.name == mbx), None)
        if acct is not None:
            msgs = (self._imap or imap.fetch)(acct, since.date())
            return sorted((m for m in msgs if imap.received(m) >= since), key=imap.received)
        return self.graph.get(f"/users/{mbx}/messages", {
            "$filter": f"receivedDateTime ge {since.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
            "$select": "id,from,subject,receivedDateTime", "$orderby": "receivedDateTime asc", "$top": "100"})

    def _act(self, t: MailTrigger, m: dict, received: datetime, now: datetime) -> str:
        out = []
        if t.todo:
            due = DUE[t.due](received, self.config.tz) if t.due else None
            if due is not None and due <= now:
                return f"skipped, the deadline ({due:%a %-I:%M %p}) has passed"
            self.ha.add_todo(t.todo_list, t.todo, due)
            when = f" (due {due:%a %-I:%M %p})" if due else ""
            self.send(f"📝 Added to your to-dos: **{t.todo}**{when}")
            out.append(f"to-do added{when}")
        if t.ping:
            self.send(t.ping.replace("{subject}", (m.get("subject") or "").strip()))
            out.append("pinged")
        return ", ".join(out) or "matched (no action configured)"


def run_mail_triggers(config: Config, store: Store, now: datetime) -> list[str]:
    if not (config.email.enabled and config.email.triggers and config.matrix.enabled):
        return []
    return MailTriggers(config, store).run(now)
