"""Microsoft 365 mail through Graph with app-only certificate auth: flagged mail and mail waiting on your reply, headers only."""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

from ..config import EmailConfig

logger = logging.getLogger(__name__)

GRAPH = "https://graph.microsoft.com/v1.0"
_FIELDS = "id,conversationId,subject,from,toRecipients,receivedDateTime,flag,webLink"
_INBOX_FIELDS = _FIELDS + (",microsoft.graph.eventMessage/meetingMessageType"
                           ",microsoft.graph.eventMessage/endDateTime")
_MAX_PAGES = 5


class Graph:
    def __init__(self, cfg: EmailConfig, timeout: float = 30):
        import msal
        from cryptography import x509
        from cryptography.hazmat.primitives.serialization import Encoding

        cert = x509.load_pem_x509_certificate(Path(cfg.cert_path).read_bytes())
        self.cert_expires = cert.not_valid_after_utc
        self.cfg = cfg
        self.timeout = timeout
        self._app = msal.ConfidentialClientApplication(
            cfg.client_id,
            authority=f"https://login.microsoftonline.com/{cfg.tenant_id}",
            client_credential={"private_key": Path(cfg.key_path).read_text(),
                               "thumbprint": hashlib.sha1(cert.public_bytes(Encoding.DER)).hexdigest()},
        )

    def _token(self) -> str:
        result = self._app.acquire_token_for_client(scopes=["https://graph.microsoft.com/.default"])
        if "access_token" not in result:
            raise PermissionError(f"Graph token refused: {result.get('error')}: "
                                  f"{str(result.get('error_description', ''))[:200]}")
        return result["access_token"]

    def get(self, path: str, params: dict | None = None) -> list[dict]:
        headers = {"Authorization": f"Bearer {self._token()}", "Prefer": 'IdType="ImmutableId"'}
        url, items = f"{GRAPH}{path}", []
        for _ in range(_MAX_PAGES):
            resp = requests.get(url, params=params, headers=headers, timeout=self.timeout)
            resp.raise_for_status()
            body = resp.json()
            items += body.get("value", [])
            url, params = body.get("@odata.nextLink"), None
            if not url:
                break
        return items

    def write(self, method: str, path: str, body: dict | None = None) -> dict:
        if "/messageRules" not in path:
            raise PermissionError(f"refusing Graph {method} outside messageRules: {path}")
        resp = requests.request(method, f"{GRAPH}{path}", json=body, timeout=self.timeout,
                                headers={"Authorization": f"Bearer {self._token()}"})
        resp.raise_for_status()
        return resp.json() if resp.content else {}


def _addr(recipient: dict | None) -> str:
    return ((recipient or {}).get("emailAddress") or {}).get("address", "").lower()


def _name(recipient: dict | None) -> str:
    ea = (recipient or {}).get("emailAddress") or {}
    return ea.get("name") or ea.get("address", "?")


def _when(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def _item(m: dict, tz) -> dict:
    due = ((m.get("flag") or {}).get("dueDateTime") or {}).get("dateTime")
    return {
        "id": m["id"],
        "conversation_id": m.get("conversationId", ""),
        "subject": (m.get("subject") or "(no subject)").strip(),
        "sender": _name(m.get("from")),
        "sender_address": _addr(m.get("from")),
        "received": _when(m["receivedDateTime"]).astimezone(tz).date().isoformat(),
        "due": due[:10] if due else None,
        "link": m.get("webLink", ""),
    }


def flagged(messages: list[dict], tz) -> list[dict]:
    return [_item(m, tz) for m in messages if (m.get("flag") or {}).get("flagStatus") == "flagged"]


_FORWARD = re.compile(r"^\s*(fwd?|fw)\s*:", re.IGNORECASE)


def _invite_closed(m: dict, now: datetime | None) -> bool:
    kind = m.get("meetingMessageType")
    if not kind or kind == "none":
        return False
    if kind != "meetingRequest":
        return True
    end = (m.get("endDateTime") or {}).get("dateTime")
    if not end or now is None:
        return False
    return datetime.fromisoformat(end.split(".")[0]).replace(tzinfo=timezone.utc) <= now


def awaiting_reply(inbox: list[dict], sent: list[dict], me: str, automated: list[str], tz,
                   ignore_forwards: bool = True, now: datetime | None = None) -> list[dict]:
    me = me.lower()
    last_sent: dict[str, datetime] = {}
    for m in sent:
        conv, when = m.get("conversationId"), m.get("sentDateTime")
        if conv and when:
            last_sent[conv] = max(last_sent.get(conv, _when(when)), _when(when))
    patterns = [re.compile(p, re.IGNORECASE) for p in automated]
    latest: dict[str, dict] = {}
    for m in inbox:
        sender = _addr(m.get("from"))
        if not sender or sender == me or any(p.search(sender) for p in patterns):
            continue
        if me not in {_addr(r) for r in m.get("toRecipients") or []}:
            continue
        if ignore_forwards and _FORWARD.match(m.get("subject") or ""):
            continue
        if _invite_closed(m, now):
            continue
        conv = m.get("conversationId", m["id"])
        received = _when(m["receivedDateTime"])
        if conv in last_sent and last_sent[conv] > received:
            continue
        if conv not in latest or _when(latest[conv]["receivedDateTime"]) < received:
            latest[conv] = m
    return sorted((_item(m, tz) for m in latest.values()), key=lambda i: i["received"])


def fetch(cfg: EmailConfig, tz, now: datetime, store=None) -> dict:
    graph = Graph(cfg)
    mbx = cfg.mailbox
    since = (now - timedelta(days=cfg.reply_window_days)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    flagged_msgs = graph.get(f"/users/{mbx}/messages", {
        "$filter": "flag/flagStatus eq 'flagged'", "$select": _FIELDS, "$top": "50"})
    inbox = graph.get(f"/users/{mbx}/mailFolders/inbox/messages", {
        "$filter": f"receivedDateTime ge {since} and inferenceClassification eq 'focused'",
        "$select": _INBOX_FIELDS, "$orderby": "receivedDateTime desc", "$top": "100"})
    sent = graph.get(f"/users/{mbx}/mailFolders/sentitems/messages", {
        "$filter": f"sentDateTime ge {since}", "$select": "conversationId,sentDateTime", "$top": "200"})
    waiting_items = None
    if cfg.waiting.enabled and store is not None:
        from .. import waiting
        try:
            waiting_items = waiting.collect(graph, cfg, store, now, tz)
        except Exception as exc:
            logger.warning("waiting-on check failed: %s", type(exc).__name__)
    return {
        "waiting": waiting_items,
        "flagged": flagged(flagged_msgs, tz),
        "awaiting": awaiting_reply(inbox, sent, mbx, cfg.automated_senders, tz, cfg.ignore_forwards, now),
        "cert_days_left": (graph.cert_expires - datetime.now(timezone.utc)).days,
        "filed": filed_unread(graph, cfg.sort.mailboxes, cfg.sort.categories) if cfg.sort.enabled else {},
    }


def folders(graph: Graph, mailbox: str) -> dict[str, dict]:
    found = {}
    for path in (f"/users/{mailbox}/mailFolders", f"/users/{mailbox}/mailFolders/inbox/childFolders"):
        for f in graph.get(path, {"$top": "100", "$select": "id,displayName,unreadItemCount"}):
            found.setdefault(f["displayName"].lower(), f)
    return found


def filed_unread(graph: Graph, mailboxes: list[str], categories: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for mbx in mailboxes:
        found = folders(graph, mbx)
        for cat in categories:
            if cat.lower() in found:
                out[cat] = out.get(cat, 0) + found[cat.lower()].get("unreadItemCount", 0)
    return {c: n for c, n in out.items() if n}
