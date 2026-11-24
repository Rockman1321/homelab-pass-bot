"""Mail sorting: suggests a folder per sender, files the approved ones with Exchange inbox rules, and does one-click unsubscribe on request."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import requests

from . import matrix
from .collectors.outlook import Graph, folders
from .config import Config
from .db import Store
from .models import Actor
from .ollama import auth_headers

logger = logging.getLogger(__name__)

RULE_PREFIX = "pass-bot: "
RULE_SHAPE = "2026-11-15 subdomains+auth"
LOOKBACK = timedelta(days=30)
RESUGGEST_AFTER = timedelta(days=7)
BATCH_FOR = timedelta(days=7)
UNSUB_GRACE = timedelta(days=10)
_CHUNK = 40
_KEEP_CATS = {"Promotions", "Newsletters", "Travel", "Jobs"}
_UNSUB_CATS = {"Promotions", "Newsletters", "Travel", "Jobs"}
_INBOX = "Inbox"
_DOM = r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}"
_MBX = r"[a-z0-9.-]+@?[a-z0-9.-]*"
_DOMS = rf"@?{_DOM}(?:(?:,? and |, ?| )@?{_DOM})*"
_Q = "[\"“”'‘’]"


@dataclass
class Sender:
    mailbox: str
    domain: str
    count: int = 0
    opened: int = 0
    subjects: list[str] = field(default_factory=list)
    unsub: bool = False
    names: dict[str, int] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return max(self.names, key=self.names.get) if self.names else self.domain


def _domain(m: dict) -> str:
    addr = ((m.get("from") or {}).get("emailAddress") or {}).get("address", "")
    return addr.rsplit("@", 1)[-1].lower() if "@" in addr else ""


def _headers(m: dict) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in m.get("internetMessageHeaders") or []}


def _aligned(signer: str, domain: str) -> bool:
    signer = signer.lower()
    return signer == domain or domain.endswith("." + signer) or signer.endswith("." + domain)


def one_click_url(headers: dict[str, str], domain: str) -> str | None:
    if headers.get("list-unsubscribe-post", "").replace(" ", "").lower() != "list-unsubscribe=one-click":
        return None
    dkim = re.findall(r"dkim=(\w+)[^;]*?header\.d=([\w.-]+)", headers.get("authentication-results", ""))
    if not any(result == "pass" and _aligned(signer, domain) for result, signer in dkim):
        return None
    urls = re.findall(r"<(https://[^>]+)>", headers.get("list-unsubscribe", ""))
    return urls[0] if urls else None


_GUESSES = [
    ("Jobs", r"indeed|linkedin|ziprecruiter|glassdoor|monster|dice\.com|careers|jobs?\b", r"\bjobs?\b|hiring", False),
    ("Alerts", r"alert|notif|monitor|status|uptime|cloudflare|level\.io|pagerduty", r"alert|down|incident|outage", True),
    ("Travel", r"air|airline|hotel|marriott|hilton|hyatt|ihg|choicehotels|cruise|hollandamerica|expedia|"
               r"booking|airbnb|delta|united|southwest|amtrak", r"\bflights?\b|\bcruises?\b|sailing", False),
    ("Bills", r"$^", r"\bbill\b|statement|payment due|autopay|invoice|amount due", True),
    ("Orders", r"$^", r"\border\b|receipt|shipped|delivered|purchase", True),
    ("Newsletters", r"^newsletter|^news\.|substack", r"newsletter|digest|weekly|issue #", False),
]


def guess(s: Sender) -> str | None:
    subjects = " ".join(s.subjects).lower()
    for cat, dom_re, subj_re, needs_no_unsub in _GUESSES:
        if needs_no_unsub and s.unsub:
            continue
        if re.search(dom_re, s.domain) or re.search(subj_re, subjects):
            return cat
    return "Promotions" if s.unsub else None


_LLM_SYSTEM = ("Sort an email sender into one folder. 'Inbox' means mail from a person, or mail that "
               "needs attention. Answer with the folder only.")


def llm_guess(config: Config, s: Sender, categories: list[str], timeout: float = 60) -> str | None:
    try:
        resp = requests.post(f"{config.ollama.url}/api/chat", timeout=timeout,
                             headers=auth_headers(config.ollama), json={
            "model": config.control.model, "stream": False, "think": False,
            "options": {"temperature": 0},
            "format": {"type": "object", "required": ["folder"],
                       "properties": {"folder": {"type": "string", "enum": [*categories, _INBOX]}}},
            "messages": [{"role": "system", "content": _LLM_SYSTEM},
                         {"role": "user", "content": f"Sender domain: {s.domain}\nRecent subjects:\n- "
                          + "\n- ".join(s.subjects[:5])
                          + f"\nHas an unsubscribe link: {'yes' if s.unsub else 'no'}"}],
        })
        resp.raise_for_status()
        folder = json.loads(resp.json()["message"]["content"]).get("folder")
    except Exception as exc:
        logger.warning("mail sort: model guess for %s failed: %s", s.domain, exc)
        return None
    return folder if folder in categories else None


def _short(mailbox: str) -> str:
    return mailbox.split("@")[0] + "@"


def _numbers(spec: str, count: int) -> list[int]:
    if spec.strip() == "all":
        return list(range(1, count + 1))
    nums = [int(n) for n in re.findall(r"\d+", spec)]
    bad = [n for n in nums if not 1 <= n <= count]
    if not nums or bad:
        raise LookupError(f"The last list has {count} sender{'s' if count != 1 else ''}; "
                          f"pick numbers from 1 to {count}.")
    return sorted(set(nums))


class MailSort:
    def __init__(self, config: Config, store: Store, actor: Actor, graph: Graph | None = None):
        self.config = config
        self.cfg = config.email.sort
        self.store = store
        self.actor = actor
        self._graph = graph
        self._folders: dict[str, dict] = {}

    @property
    def graph(self) -> Graph:
        if self._graph is None:
            self._graph = Graph(self.config.email)
        return self._graph

    def folders(self, mailbox: str) -> dict[str, dict]:
        if mailbox not in self._folders:
            self._folders[mailbox] = folders(self.graph, mailbox)
        return self._folders[mailbox]

    def _decide(self, mailbox: str, domain: str, category: str) -> None:
        self.actor.run(f"{mailbox}: {domain} -> {category}",
                       lambda: self.store.decide_sender(mailbox, domain, category))

    def _category(self, name: str) -> str | None:
        return next((c for c in self.cfg.categories if c.lower() == name.lower()), None)

    def _folder(self, name: str, mailbox: str) -> str | None:
        f = self.folders(mailbox).get(name.strip().lower())
        return None if f is None else self._category(name) or f["displayName"]

    def _target(self, folder: str, hint: str | None) -> tuple[str, str]:
        boxes = self.cfg.mailboxes
        if hint:
            local = hint.split("@")[0]
            mbx = next((m for m in boxes if m.split("@")[0] == local), None)
            if mbx is None:
                raise LookupError(f"“{hint}” isn't one of the mailboxes: {', '.join(map(_short, boxes))}.")
            have = [mbx] if self._folder(folder, mbx) else []
        else:
            have = [m for m in boxes if self._folder(folder, m)]
        if not have:
            where = _short(mbx) if hint else "None of the mailboxes"
            raise LookupError(f"{where} has no “{folder}” folder. Create it in Outlook first.")
        if len(have) > 1:
            raise LookupError(f"{', '.join(map(_short, have))} each have a {self._folder(folder, have[0])} folder. "
                              f"Say which, e.g. “… in {_short(have[0])}”.")
        return have[0], self._folder(folder, have[0])


    def senders(self, mailbox: str, now: datetime) -> list[Sender]:
        since = (now - LOOKBACK).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        msgs = self.graph.get(f"/users/{mailbox}/mailFolders/inbox/messages", {
            "$filter": f"receivedDateTime ge {since}", "$orderby": "receivedDateTime desc",
            "$select": "from,subject,isRead,internetMessageHeaders", "$top": "100"})
        out: dict[str, Sender] = {}
        for m in msgs:
            d = _domain(m)
            if not d:
                continue
            s = out.setdefault(d, Sender(mailbox, d))
            s.count += 1
            s.opened += bool(m.get("isRead"))
            if len(s.subjects) < 5:
                s.subjects.append((m.get("subject") or "").strip())
            s.unsub = s.unsub or one_click_url(_headers(m), d) is not None
            name = (((m.get("from") or {}).get("emailAddress") or {}).get("name") or "").strip()
            if name and "@" not in name:
                s.names[name] = s.names.get(name, 0) + 1
        return sorted(out.values(), key=lambda s: -s.count)

    def _fit(self, cat: str | None, mailbox: str) -> str | None:
        found = self.folders(mailbox)
        if cat and cat.lower() in found:
            return cat
        return "Promotions" if cat and "promotions" in found else None

    def suggest(self, now: datetime, *, force: bool = False) -> str | None:
        decided = {(r["mailbox"], r["domain"]) for r in self.store.mail_senders()}
        recent = json.loads(self.store.get_meta("mail_suggested") or "{}")
        never = set(self.cfg.never_domains)
        items = []
        for mbx in self.cfg.mailboxes:
            for s in self.senders(mbx, now):
                key = f"{mbx}|{s.domain}"
                if s.count < self.cfg.min_messages or (mbx, s.domain) in decided or s.domain in never:
                    continue
                if not force and key in recent and now - datetime.fromisoformat(recent[key]) < RESUGGEST_AFTER:
                    continue
                cat = self._fit(guess(s) or llm_guess(self.config, s, self.cfg.categories), mbx)
                if cat:
                    items.append({"mailbox": mbx, "domain": s.domain, "name": s.name, "category": cat,
                                  "count": s.count, "opened": s.opened, "unsub": s.unsub})
        items = sorted(items, key=lambda i: -i["count"])[: self.cfg.max_suggestions]
        order = {m: k for k, m in enumerate(self.cfg.mailboxes)}
        items.sort(key=lambda i: (order[i["mailbox"]], -i["count"]))
        followups = self._unsub_followups(now)
        if not items and not followups:
            return None
        if not self.actor.dry_run:
            for i in items:
                recent[f"{i['mailbox']}|{i['domain']}"] = now.isoformat()
            self.store.set_meta("mail_suggested", json.dumps(recent))
        self.store.set_meta("mail_batch", json.dumps({"at": now.isoformat(), "items": items}))
        return self._render(items, followups)

    @staticmethod
    def _render(items: list[dict], followups: list[str]) -> str:
        out = []
        if items:
            out.append(f"📬 **Mail sorting**: {len(items)} sender{'s' if len(items) != 1 else ''} "
                       "to sort (last 30 days)")
            last = None
            for n, i in enumerate(items, 1):
                if i["mailbox"] != last:
                    out.append(f"\n**{i['mailbox']}**\n")
                    last = i["mailbox"]
                out.append(f"- **{n} · {i.get('name') or i['domain']}** → {i['category']}"
                           f"{' 🔕' if i['unsub'] else ''}  \n"
                           f"  `{i['domain']}` · {i['count']} emails, {i['opened']} read")
            out.append("\n**Reply with:**\n")
            out.append("- `file all`: file every one as suggested")
            out.append("- `file 1 3`: only those numbers")
            out.append("- `file 2 as orders`: a different folder")
            out.append("- `keep 4`: leave it in the Inbox, don't ask again")
            if any(i["unsub"] for i in items):
                out.append("- `unsubscribe 1`: stop the emails (🔕 ones only)")
        if followups:
            out.append("\n**Still arriving after unsubscribing:**")
            out += [f"- {line}" for line in followups]
        return "\n".join(out)

    def _unsub_followups(self, now: datetime) -> list[str]:
        lines = []
        for r in self.store.mail_senders():
            if not r["unsubscribed_at"] or r["unsub_checked"]:
                continue
            at = datetime.fromisoformat(r["unsubscribed_at"])
            if now - at < UNSUB_GRACE:
                continue
            since = (at + timedelta(days=2)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            msgs = self.graph.get(f"/users/{r['mailbox']}/messages", {
                "$filter": f"receivedDateTime ge {since}", "$select": "from", "$top": "100"})
            n = sum(_domain(m) == r["domain"] for m in msgs)
            if n:
                lines.append(f"`{r['domain']}` ({_short(r['mailbox'])}): {n} since "
                             f"{at.astimezone(now.tzinfo):%b %-d}. They're still filed to {r['category']}; "
                             f"unsubscribe on their site to stop them")
            self.store.mark_unsubscribed(r["mailbox"], r["domain"], checked=True)
        return lines

    def _batch(self, now: datetime) -> list[dict]:
        batch = json.loads(self.store.get_meta("mail_batch") or "null")
        if not batch or now - datetime.fromisoformat(batch["at"]) > BATCH_FOR:
            raise LookupError("There's no recent sender list to answer. Say “sort my mail” for a new one.")
        return batch["items"]


    def handle_command(self, text: str, now: datetime) -> tuple[str, str] | None:
        t = re.sub(r"[.!?]+$", "", text.strip().lower())
        if m := re.fullmatch(r"file (all|[\d ,&and]+?)(?: (?:as|to|in|into) (\w+))?", t):
            return self._file(m.group(1), m.group(2), now), "file"
        if m := re.fullmatch(rf"file ({_DOMS}) (?:as|to|into|in) (.+?)(?: in ({_MBX}))?", t):
            return self._file_domains(re.findall(_DOM, m.group(1)), m.group(2), m.group(3)), "file"
        if m := re.fullmatch(rf"route @?({_DOM}) {_Q}(.+?){_Q} (?:to|into|as|in) (.+?)(?: in ({_MBX}))?", t):
            return self._route(m.group(1), m.group(2), m.group(3), m.group(4)), "route"
        if m := re.fullmatch(rf"stop routing @?({_DOM})(?: {_Q}(.+?){_Q})?", t):
            return self._unroute(m.group(1), m.group(2)), "unroute"
        if m := re.fullmatch(r"(?:keep|leave|skip) (all|[\d ,&and]+)(?: in (?:the )?inbox)?", t):
            return self._keep(m.group(1), now), "keep"
        if m := re.fullmatch(r"unsubscribe(?: (?:me )?from)? (all|[\d ,&and]+|[a-z0-9.-]+\.[a-z]{2,})", t):
            return self._unsubscribe_cmd(m.group(1), now), "unsubscribe"
        if m := re.fullmatch(r"stop filing (?:mail from )?@?([a-z0-9.-]+\.[a-z]{2,})", t):
            return self._stop(m.group(1)), "stop"
        if re.fullmatch(r"(?:mail|email) rules|what (?:mail )?am i filing", t):
            return self._list(), "list"
        if re.fullmatch(r"(?:sort|check|tidy) (?:my )?(?:mail|email|inbox(?:es)?)", t):
            return self.suggest(now, force=True) or "Nothing new to sort: every frequent sender is decided.", "suggest"
        return None

    def _file(self, spec: str, override: str | None, now: datetime) -> str:
        items = self._batch(now)
        picks = [items[n - 1] for n in _numbers(spec, len(items))]
        cat = None
        if override:
            cat = self._category(override)
            if cat is None:
                raise LookupError(f"“{override}” isn't one of the folders: {', '.join(self.cfg.categories)}.")
        missing = [p["mailbox"] for p in picks if cat and cat.lower() not in self.folders(p["mailbox"])]
        if missing:
            raise LookupError(f"{', '.join(sorted(set(map(_short, missing))))} has no {cat} folder. "
                              "Create it in Outlook, or pick another.")
        for p in picks:
            self._decide(p["mailbox"], p["domain"], cat or p["category"])
        named = ", ".join(f"`{p['domain']}` → {cat or p['category']}" for p in picks)
        return f"Filing {named}. {self.sync({p['mailbox'] for p in picks})}"

    def _file_domains(self, domains: list[str], folder: str, hint: str | None) -> str:
        mbx, name = self._target(folder, hint)
        domains = list(dict.fromkeys(domains))
        for d in domains:
            self._decide(mbx, d, name)
        named = f"`{domains[0]}`" if len(domains) == 1 else \
            f"{len(domains)} senders ({', '.join(f'`{d}`' for d in domains)})"
        return f"Filing {named} → {name} in {_short(mbx)}. {self.sync({mbx})}"

    def _route(self, domain: str, subject: str, folder: str, hint: str | None) -> str:
        mbx, name = self._target(folder, hint)
        subject = subject.strip()
        self.actor.run(f"{mbx}: route {domain} “{subject}” -> {name}",
                       lambda: self.store.add_route(mbx, domain, subject, name))
        return (f"Routing `{domain}` mail with “{subject}” in the subject → {name} in {_short(mbx)}, "
                f"ahead of any other filing. {self.sync({mbx})}")

    def _unroute(self, domain: str, subject: str | None) -> str:
        have = [r for r in self.store.mail_routes() if r["domain"] == domain
                and (subject is None or r["subject"] == subject.strip())]
        if not have:
            raise LookupError(f"I'm not routing `{domain}`{f' “{subject}”' if subject else ''} anywhere.")
        self.actor.run(f"unroute {domain} {subject or '(all)'}",
                       lambda: self.store.remove_routes(domain, subject.strip() if subject else None))
        return f"Stopped routing `{domain}`{f' “{subject}”' if subject else ''}. {self.sync({r['mailbox'] for r in have})}"

    def _keep(self, spec: str, now: datetime) -> str:
        items = self._batch(now)
        picks = [items[n - 1] for n in _numbers(spec, len(items))]
        for p in picks:
            self._decide(p["mailbox"], p["domain"], _INBOX)
        names = ", ".join(f"`{p['domain']}`" for p in picks)
        return f"OK, leaving {names} in the Inbox. I won't ask again."

    def _unsubscribe_cmd(self, spec: str, now: datetime) -> str:
        if re.fullmatch(r"all|[\d ,&and]+", spec):
            items = self._batch(now)
            picks = [items[n - 1] for n in _numbers(spec, len(items))]
            if spec == "all":
                picks = [p for p in picks if p["unsub"]]
            decided = {(r["mailbox"], r["domain"]): r["category"] for r in self.store.mail_senders()}
            for p in picks:
                if (p["mailbox"], p["domain"]) not in decided:
                    self._decide(p["mailbox"], p["domain"], p["category"])
            targets = [(p["mailbox"], p["domain"]) for p in picks]
            note = self.sync({m for m, _ in targets})
        else:
            targets = [(r["mailbox"], r["domain"]) for r in self.store.mail_senders() if r["domain"] == spec]
            if not targets:
                raise LookupError(f"I haven't filed `{spec}` anywhere. File it first (it has to be marketing).")
            note = ""
        lines = [self.unsubscribe(mbx, alex, now) for mbx, alex in targets]
        return "\n".join(f"- {line}" for line in lines) + (f"\n{note}" if note else "")

    def unsubscribe(self, mailbox: str, domain: str, now: datetime) -> str:
        row = next((r for r in self.store.mail_senders(mailbox) if r["domain"] == domain), None)
        if row is None or row["category"] not in _UNSUB_CATS:
            return f"`{domain}`: not unsubscribing. Only senders filed as {'/'.join(sorted(_UNSUB_CATS))} qualify."
        msgs = self.graph.get(f"/users/{mailbox}/messages", {
            "$select": "from,internetMessageHeaders", "$orderby": "receivedDateTime desc", "$top": "100"})
        latest = next((m for m in msgs if _domain(m) == domain), None)
        url = one_click_url(_headers(latest), domain) if latest else None
        if url is None:
            return (f"`{domain}`: no signed one-click unsubscribe in their mail. It's still filed to "
                    f"{row['category']}; use the link at the bottom of one of their emails to stop it.")

        def post():
            resp = requests.post(url, data={"List-Unsubscribe": "One-Click"}, timeout=30)
            resp.raise_for_status()
            return resp.status_code
        try:
            status = self.actor.run(f"POST one-click unsubscribe for {domain} via {urlsplit(url).hostname}", post)
        except requests.RequestException as exc:
            return f"`{domain}`: their unsubscribe page refused ({exc.__class__.__name__}). It's still filed."
        if self.actor.dry_run:
            return f"[dry run] `{domain}`: would unsubscribe via {urlsplit(url).hostname}"
        self.store.mark_unsubscribed(mailbox, domain, at=now)
        return (f"`{domain}`: unsubscribed (HTTP {status}). I'll check on "
                f"{(now + UNSUB_GRACE):%b %-d} that it stopped.")

    def _stop(self, domain: str) -> str:
        mailboxes = sorted({r["mailbox"] for r in self.store.mail_senders() if r["domain"] == domain})
        if not mailboxes:
            raise LookupError(f"I'm not filing `{domain}` anywhere.")
        self.actor.run(f"forget {domain}", lambda: self.store.forget_sender(domain))
        return f"Stopped filing `{domain}`; new mail from it lands in the Inbox. {self.sync(set(mailboxes))}"

    def _list(self) -> str:
        rows = [r for r in self.store.mail_senders() if r["category"] != _INBOX]
        routes = self.store.mail_routes()
        if not rows and not routes:
            return "I'm not filing anything yet. Say “sort my mail” for suggestions."
        out = []
        for mbx in self.cfg.mailboxes:
            mine = [f"- {r['folder']}: `{r['domain']}` when the subject has “{r['subject']}”"
                    for r in routes if r["mailbox"] == mbx]
            mine += [f"- {r['category']}: `{r['domain']}`{' 🔕' if r['unsubscribed_at'] else ''}"
                     for r in rows if r["mailbox"] == mbx]
            if mine:
                out += [f"**{mbx}**", *mine]
        return "\n".join(out)


    def _keep_in_inbox(self, marketing: bool) -> list[str]:
        return list(dict.fromkeys([*(self.cfg.keep_subjects if marketing else []), *self.cfg.auth_subjects]))

    def desired_rules(self, mailbox: str) -> list[dict]:
        rows = [r for r in self.store.mail_senders(mailbox) if r["category"] != _INBOX]
        found = self.folders(mailbox)
        rules = []
        routes: dict[tuple[str, str], list[str]] = {}
        for r in self.store.mail_routes(mailbox):
            routes.setdefault((r["domain"], r["folder"]), []).append(r["subject"])
        for (domain, folder), subjects in sorted(routes.items()):
            if folder.lower() not in found:
                logger.warning("mail sort: %s has no %s folder; route for %s not filed", mailbox, folder, domain)
                continue
            rules.append({"displayName": f"{RULE_PREFIX}{folder} ({domain})", "isEnabled": True,
                          "conditions": {"senderContains": _match_domains([domain]), "subjectContains": sorted(subjects)},
                          **({"exceptions": {"subjectContains": keep}} if (keep := self._keep_in_inbox(False)) else {}),
                          "actions": {"moveToFolder": found[folder.lower()]["id"], "stopProcessingRules": True}})
        extra = sorted({r["category"] for r in rows} - set(self.cfg.categories))
        for cat in [*self.cfg.categories, *extra]:
            domains = sorted(r["domain"] for r in rows if r["category"] == cat)
            if not domains:
                continue
            if cat.lower() not in found:
                logger.warning("mail sort: %s has no %s folder; %d sender(s) not filed", mailbox, cat, len(domains))
                continue
            for k in range(0, len(domains), _CHUNK):
                body = {"displayName": RULE_PREFIX + cat + (f" ({k // _CHUNK + 1})" if k else ""),
                        "isEnabled": True,
                        "conditions": {"senderContains": _match_domains(domains[k:k + _CHUNK])},
                        "actions": {"moveToFolder": found[cat.lower()]["id"], "stopProcessingRules": True}}
                keep = self._keep_in_inbox(cat in _KEEP_CATS)
                if keep:
                    body["exceptions"] = {"subjectContains": keep}
                rules.append(body)
        return rules

    def sync(self, mailboxes: set[str]) -> str:
        pending = set(json.loads(self.store.get_meta("mail_rules_dirty") or "[]")) | set(mailboxes)
        done = set()
        for mbx in sorted(pending):
            try:
                self._sync_one(mbx)
                done.add(mbx)
            except requests.HTTPError as exc:
                logger.warning("mail sort: rule sync for %s failed: %s", mbx, exc)
        left = sorted(pending - done)
        if not self.actor.dry_run:
            self.store.set_meta("mail_rules_dirty", json.dumps(left))
        if not left:
            return "Rules updated."
        return ("Saved, but Exchange isn't letting me write rules yet; I'll keep retrying and file them "
                "as soon as it does.")

    def _sync_one(self, mailbox: str) -> None:
        path = f"/users/{mailbox}/mailFolders/inbox/messageRules"
        existing = self.graph.get(path)
        ours = {r["displayName"]: r for r in existing if r.get("displayName", "").startswith(RULE_PREFIX)}
        after = max((r.get("sequence", 0) for r in existing if r.get("displayName") not in ours), default=0)
        desired = self.desired_rules(mailbox)

        def write(action: str, rule: dict, rule_id: str, fn) -> None:
            self.actor.run(f"{mailbox}: {action} rule {rule['displayName']}", fn)

        for i, body in enumerate(desired):
            body["sequence"] = after + 1 + i
            old = ours.pop(body["displayName"], None)
            if old is None:
                write("create", body, "", lambda b=body: self.graph.write("POST", path, b))
            elif _differs(old, body):
                write("update", body, old["id"],
                      lambda b=body, o=old: self.graph.write("PATCH", f"{path}/{o['id']}", b))
        for name, old in ours.items():
            write("delete", old, old["id"], lambda o=old: self.graph.write("DELETE", f"{path}/{o['id']}"))


def _match_domains(domains: list[str]) -> list[str]:
    return [p for d in domains for p in (f"@{d}", f".{d}")]


def _differs(old: dict, new: dict) -> bool:
    def key(r):
        return (sorted(x.lower() for x in (r.get("conditions") or {}).get("senderContains") or []),
                sorted(x.lower() for x in (r.get("conditions") or {}).get("subjectContains") or []),
                sorted(x.lower() for x in (r.get("exceptions") or {}).get("subjectContains") or []),
                (r.get("actions") or {}).get("moveToFolder"), r.get("sequence"), r.get("isEnabled"))
    return key(old) != key(new)


def run_mail_sort(config: Config, store: Store, now: datetime) -> None:
    if not (config.email.enabled and config.email.sort.enabled):
        return
    sorter = MailSort(config, store, Actor())
    if store.get_meta("mail_rules_shape") != RULE_SHAPE:
        store.set_meta("mail_rules_dirty", json.dumps(sorted(config.email.sort.mailboxes)))
        store.set_meta("mail_rules_shape", RULE_SHAPE)
    if json.loads(store.get_meta("mail_rules_dirty") or "[]"):
        sorter.sync(set())
    today = now.date().isoformat()
    if now.time() < config.email.sort.suggest_at or store.get_meta("mail_suggest_date") == today:
        return
    text = sorter.suggest(now)
    if text and config.matrix.enabled:
        matrix.send(config.matrix, text)
    store.set_meta("mail_suggest_date", today)
