"""Bills with no payment seen yet, from mail headers only, grouped by company, with chat commands to mark them paid, on autopay or ignored."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from .collectors.outlook import Graph, folders
from .config import Config
from .db import Store

logger = logging.getLogger(__name__)

_SELECT = "id,subject,from,receivedDateTime"

PAYMENT = re.compile(
    r"\bpayment (?:has been |was |is )?(?:received|posted|processed|confirm(?:ed|ation)|successful|"
    r"complete(?:d)?|sent|scheduled|applied|accepted)"
    r"|\bthanks?(?: you)? for (?:your |the )?(?:recent |online )?payment"
    r"|\bwe(?:'ve| have)? (?:received|got) your (?:recent |online )?payment"
    r"|\b(?:auto-?pay|automatic payment)s? (?:payment )?(?:was |has been |is )?"
    r"(?:processed|successful|complete(?:d)?|confirm(?:ed|ation)|scheduled|received)"
    r"|\bpayment receipt\b|\breceipt for (?:your )?payment"
    r"|\byou(?:'ve| have)? (?:just )?paid\b|\b(?:bill|invoice) (?:has been |was )?paid\b"
    r"|\bpayment went through\b"
    r"|\bpayment is (?:processing|being processed|on (?:its|the) way)\b",
    re.IGNORECASE)
BILL = re.compile(
    r"\b(?:e-?)?(?:bill|statement|invoice)s? (?:is |are |has |have )?(?:now )?(?:been )?(?:ready|available|posted)"
    r"|\bnew (?:e-?)?(?:bill|statement|invoice)\b"
    r"|\bpayment (?:is )?(?:due|coming up|reminder)|\b(?:amount|balance|minimum payment) due\b"
    r"|\bbill (?:reminder|is due|due)\b|\bpast due\b|\bupcoming (?:payment|bill|auto-?pay)"
    r"|\bpay in 4 payment\b|^(?:your )?(?:monthly |latest )?(?:e-?)?(?:bill|statement|invoice)\b"
    r"|\bmonthly statements?\b",
    re.IGNORECASE)
PROMO = re.compile(r"\b(?:save|saving|lower your|discount|offer|deal|% off|\d+% |win\b|reward|upgrade|"
                   r"introducing|refer a friend|sweepstakes)", re.IGNORECASE)


def kind(subject: str) -> str:
    if PAYMENT.search(subject):
        return "payment"
    if PROMO.search(subject):
        return ""
    return "bill" if BILL.search(subject) else ""


_TWO_PART = {"co", "com", "org", "net", "gov", "ac"}


def company_domain(address: str, same_company: dict[str, str] | None = None) -> str:
    host = address.rsplit("@", 1)[-1].lower().strip(".")
    labels = host.split(".")
    keep = 3 if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _TWO_PART else 2
    alex = ".".join(labels[-keep:])
    return (same_company or {}).get(alex, alex)


_PAYEE = [re.compile(p, re.IGNORECASE) for p in (
    r"^receipt for your payment to (?P<p>.+)$",
    r"^your payment to (?P<p>.+?) has been (?:processed|sent|completed)$",
    r"^you sent an automatic payment to (?P<p>.+)$",
    r"^receipt from (?P<p>.+?) for your \$.* purchase$",
    r"^(?P<p>[^:$]{2,40}): \$[\d,]+(?:\.\d\d)? [A-Z]{3}$",
)]
_LEGAL = re.compile(r"[\s,]+(?:inc|llc|l\.l\.c|ltd|corp|corporation|corporatio|co|pbc|plc)\.?$", re.IGNORECASE)


def payee(subject: str) -> tuple[str, str] | None:
    s = subject.strip()
    for rx in _PAYEE:
        m = rx.match(s)
        if m:
            name = re.sub(r"(?:\.{3}|…)$", "", m["p"].strip()).strip(" .,")
            name = re.sub(r"\s*#\s*\d+$", "", name)
            while _LEGAL.search(name):
                name = _LEGAL.sub("", name)
            key = re.sub(r"[^a-z0-9]", "", re.sub(r"\.com$", "", name.lower()))[:16]
            return (name, key) if key else None
    return None


@dataclass
class Message:
    id: str
    subject: str
    sender: str
    domain: str
    received: date
    kind: str


@dataclass
class Company:
    domain: str
    name: str
    bill: Message | None = None
    paid_on: date | None = None
    paid_by: str = ""
    mode: str = ""
    history: list[Message] = field(default_factory=list)

    @property
    def unpaid(self) -> bool:
        return self.bill is not None and self.paid_on is None and self.mode == ""


def _short(d: date) -> str:
    return d.strftime("%b %-d")


def _parse(m: dict, tz, same_company: dict[str, str], payee_domains: list[str] = ()) -> Message | None:
    ea = (m.get("from") or {}).get("emailAddress") or {}
    addr = (ea.get("address") or "").lower()
    if "@" not in addr:
        return None
    subject = (m.get("subject") or "").strip()
    name = (ea.get("name") or "").strip() or addr.split("@")[1]
    received = datetime.fromisoformat(m["receivedDateTime"].replace("Z", "+00:00")).astimezone(tz).date()
    domain, k = company_domain(addr, same_company), kind(subject)
    if domain in payee_domains and (p := payee(subject)):
        domain, name, k = f"{domain}/{p[1]}", f"{p[0]} via {domain.split('.')[0].title()}", "payment"
    return Message(id=m["id"], subject=subject, sender=name, domain=domain, received=received, kind=k)


def summarize(messages: list[Message], marks: dict[str, str], payment_before_days: int = 2) -> list[Company]:
    by: dict[str, Company] = {}
    names: dict[str, dict[str, int]] = {}
    for m in sorted(messages, key=lambda m: m.received):
        if not m.kind:
            continue
        c = by.setdefault(m.domain, Company(domain=m.domain, name=m.domain))
        c.history.append(m)
        names.setdefault(m.domain, {}).setdefault(m.sender, 0)
        names[m.domain][m.sender] += 1
        if m.kind == "bill":
            c.bill = m
    out = []
    for alex, c in by.items():
        c.name = _clean_name(max(names[alex], key=names[alex].get), alex)
        c.mode = marks.get(f"mode:{alex}", "")
        if c.bill is not None:
            floor = c.bill.received - timedelta(days=payment_before_days)
            pay = next((m for m in c.history if m.kind == "payment" and m.received >= floor), None)
            if pay is not None:
                c.paid_on, c.paid_by = pay.received, "payment email"
            elif f"paid:{c.bill.id}" in marks:
                c.paid_on, c.paid_by = date.fromisoformat(marks[f"paid:{c.bill.id}"]), "you said paid"
        out.append(c)
    return sorted(out, key=lambda c: (c.bill.received if c.bill else date.min), reverse=True)


_NAME_NOISE = re.compile(r"\b(?:no-?reply|do not reply|notifications?|billing|alerts?|customer service|"
                         r"team|e-?bill|payments?|online|services?)\b|[<>\"]", re.IGNORECASE)


def _clean_name(name: str, domain: str) -> str:
    cleaned = re.sub(r"\s+", " ", _NAME_NOISE.sub(" ", name)).strip(" -|,.")
    if not cleaned or "@" in cleaned:
        return domain.split(".")[0].title()
    return cleaned


def sources(config: Config) -> list[tuple[str, str]]:
    cfg = config.email.bills
    out = []
    for mbx in cfg.mailboxes or config.email.sort.mailboxes:
        out += [(mbx, f) for f in cfg.folders]
        if mbx.split("@")[0].lower() in cfg.inbox_of and "inbox" not in {f.lower() for f in cfg.folders}:
            out.append((mbx, "Inbox"))
    return out


def fetch(config: Config, now: datetime, graph: Graph | None = None, *, days: int | None = None,
          top: int = 100) -> list[Message]:
    cfg = config.email.bills
    graph = graph or Graph(config.email)
    since = (now - timedelta(days=days or cfg.window_days)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    found: dict[str, dict] = {}
    msgs: dict[str, Message] = {}
    for mbx, folder in sources(config):
        if folder.lower() == "inbox":
            path = f"/users/{mbx}/mailFolders/inbox/messages"
        else:
            if mbx not in found:
                found[mbx] = folders(graph, mbx)
            f = found[mbx].get(folder.lower())
            if f is None:
                logger.info("bills: %s has no %s folder, skipping", mbx, folder)
                continue
            path = f"/users/{mbx}/mailFolders/{f['id']}/messages"
        for raw in graph.get(path, {"$filter": f"receivedDateTime ge {since}", "$select": _SELECT,
                                    "$orderby": "receivedDateTime desc", "$top": str(top)}):
            m = _parse(raw, config.tz, cfg.same_company, cfg.payee_domains)
            if m is not None:
                msgs.setdefault(m.id, m)
    return list(msgs.values())


def collect(config: Config, store: Store | None, now: datetime) -> dict:
    msgs = fetch(config, now)
    marks = store.bill_marks() if store is not None else {}
    found = summarize(msgs, marks, config.email.bills.payment_before_days) + [_skipped(msgs)]
    return {"found": found, "after_days": config.email.bills.ping_after_days,
            "holds": holds(store) if store is not None else {}}


def holds(store: Store) -> dict[str, str]:
    from . import schedules
    return {s.domain: (s.next_end + timedelta(days=schedules.GRACE_DAYS)).isoformat()
            for s in schedules.load(store) if not s.ended}


def _hold(c: Company, held: dict[str, str]) -> date | None:
    h = held.get(c.domain)
    return date.fromisoformat(h) if h and date.fromisoformat(h) >= c.bill.received else None


def _skipped(msgs: list[Message]) -> Company:
    c = Company(domain="", name="", mode="ignore")
    c.history = sorted((m for m in msgs if not m.kind), key=lambda m: m.received, reverse=True)[:5]
    return c


def companies(found: list[Company]) -> list[Company]:
    return [c for c in found if c.domain]


def todo_rows(found: list[Company], held: dict[str, str] | None = None) -> list[tuple]:
    rows = []
    for c in companies(found):
        if c.unpaid:
            h = _hold(c, held or {})
            rows.append((f"bill:{c.bill.id}", f"💵 {c.name}: bill {_short(c.bill.received)}",
                         h.isoformat() if h else None, c.bill.received.isoformat()))
    return rows


def _oldest_unpaid(found: list[Company]) -> list[Company]:
    return sorted((c for c in companies(found) if c.unpaid), key=lambda c: c.bill.received)


def brief_lines(found: list[Company], today: date, after_days: int, held: dict[str, str] | None = None,
                shown: set[str] = frozenset()) -> list[str]:
    out = []
    for c in _oldest_unpaid(found):
        if f"bill:{c.bill.id}" in shown:
            continue
        h = _hold(c, held or {})
        if h is not None and today <= h:
            continue
        if (age := (today - c.bill.received).days) >= after_days:
            usual = f" · usual payment was due by {_short(h)}" if h else ""
            out.append(f"- 💵 {c.name}: bill {_short(c.bill.received)} · no payment seen {age}d{usual}")
    return out


_LIST = re.compile(r"(?:show |list |check )?(?:my |the |our )?(?:unpaid |open )?bills(?: status)?"
                   r"|bill status|what bills are (?:due|unpaid|open)|any (?:unpaid |open )?bills|"
                   r"(?:which|what) bills (?:have|haven't) (?:been )?paid")
_SCHEDULES = re.compile(r"(?:show |list |check )?(?:my |the |our )?(?:payment schedules?|schedules|autopays?|"
                        r"auto-?pay schedules?|recurring payments|what(?:'s| is) on autopay)")
_PAID = re.compile(r"(?:i |we )?(?:paid|have paid|already paid|just paid) (?:the )?(.+?)(?: bill)?"
                   r"|(?:the )?(.+?)(?: bill)? (?:is|was|has been) paid")
_AUTOPAY = re.compile(r"(?:the )?(.+?)(?: bill)? (?:is|are) (?:on )?auto-?pay|(.+?) auto-?pays")
_IGNORE = re.compile(r"(?:ignore|stop tracking|don't track|do not track) (?:the )?(.+?) bills?")
_TRACK = re.compile(r"(?:track|start tracking) (?:the )?(.+?) bills?")


class Bills:
    def __init__(self, config: Config, store: Store, actor, graph: Graph | None = None):
        self.config = config
        self.cfg = config.email.bills
        self.store = store
        self.actor = actor
        self._graph = graph

    def _current(self, now: datetime) -> list[Company]:
        graph = self._graph or Graph(self.config.email)
        msgs = fetch(self.config, now, graph)
        return summarize(msgs, self.store.bill_marks(), self.cfg.payment_before_days) + [_skipped(msgs)]

    def handle_command(self, text: str, now: datetime) -> tuple[str, str] | None:
        t = re.sub(r"\s+", " ", re.sub(r"[.!?]+$", "", text.strip().lower()))
        if _SCHEDULES.fullmatch(t):
            return self.schedule_listing(now), "schedules"
        if _LIST.fullmatch(t):
            try:
                return self.listing(self._current(now), now.date()), "list"
            except Exception as exc:
                logger.warning("bills list failed: %s", exc)
                return f"I can't read the bills mail right now ({exc.__class__.__name__}). Try again in a bit.", "list"
        for pattern, action in ((_PAID, "paid"), (_AUTOPAY, "autopay"), (_IGNORE, "ignore"), (_TRACK, "track")):
            m = pattern.fullmatch(t)
            if not m:
                continue
            words = next(g for g in m.groups() if g)
            try:
                found = companies(self._current(now))
            except Exception as exc:
                logger.warning("bills %s failed: %s", action, exc)
                if action == "paid":
                    return None
                return f"I can't read the bills mail right now ({exc.__class__.__name__}). Try again in a bit.", action
            c = _match(words, found, unpaid_only=action == "paid")
            if c is None:
                if action == "paid":
                    return None
                names = ", ".join(c.name for c in found) or "none in the last 45 days"
                return f"I don't see bills from “{words}”. Companies with bills: {names}.", action
            return self._mark(action, c, now), action
        return None

    def _mark(self, action: str, c: Company, now: datetime) -> str:
        if action == "paid":
            self.actor.run(f"bill paid {c.domain} {c.bill.id}",
                           lambda: self.store.set_bill_mark(f"paid:{c.bill.id}", now.date().isoformat()))
            return f"Marked the {c.name} bill from {_short(c.bill.received)} as paid."
        if action == "track":
            self.actor.run(f"bill track {c.domain}", lambda: self.store.set_bill_mark(f"mode:{c.domain}", None))
            return f"Tracking {c.name} bills again ({c.domain})."
        self.actor.run(f"bill {action} {c.domain}", lambda: self.store.set_bill_mark(f"mode:{c.domain}", action))
        if action == "autopay":
            return (f"OK, {c.name} is on autopay: I'll list its bills but won't ping about them. "
                    f"“track {c.name.lower()} bills” undoes it.")
        return f"OK, ignoring bills from {c.name} ({c.domain}). “track {c.name.lower()} bills” undoes it."

    def schedule_listing(self, now: datetime) -> str:
        from . import schedules
        found = schedules.load(self.store)
        if not found and self.store.get_meta(schedules.META_DATE) is None:
            try:
                found = schedules.refresh(self.config, self.store, now, force=True) or []
            except Exception as exc:
                logger.warning("payment schedules failed: %s", exc)
                return f"I can't read the bills mail right now ({exc.__class__.__name__}). Try again in a bit."
        return schedules.listing(found, now.date(), schedules.load_misses(self.store))

    def listing(self, found: list[Company], today: date) -> str:
        cos = companies(found)
        unpaid = _oldest_unpaid(found)
        paid = [c for c in cos if c.bill and c.paid_on and c.mode != "ignore"]
        auto = [c for c in cos if c.mode == "autopay"]
        lines = ["**Bills** (last {} days, from email headers)".format(self.cfg.window_days)]
        if unpaid:
            lines.append("\nNo payment seen:")
            held = holds(self.store)
            for c in unpaid:
                h = _hold(c, held)
                wait = f" · paid on its schedule, expected by {_short(h)}" if h and today <= h else ""
                lines.append(f"- 💵 {c.name}: bill {_short(c.bill.received)} · {(today - c.bill.received).days}d"
                             f"{wait} · “{c.bill.subject}”")
        else:
            lines.append("\nNothing unpaid. ✅")
        if paid:
            lines.append("\nPaid:")
            lines += [f"- {c.name}: bill {_short(c.bill.received)} → paid {_short(c.paid_on)}"
                      + (" (you said)" if c.paid_by == "you said paid" else "") for c in paid]
        if auto:
            lines.append("\nAutopay (no pings): " + ", ".join(
                f"{c.name}" + (f" (last bill {_short(c.bill.received)})" if c.bill else "") for c in auto))
        skipped = next((c.history for c in found if not c.domain), [])
        if skipped:
            lines.append("\nNot sure (not counted as a bill or payment):")
            lines += [f"- {_short(m.received)} {m.sender}: “{m.subject}”" for m in skipped]
        from . import schedules
        regular = schedules.load(self.store)
        if regular:
            lines.append(f"\nPayment schedules: {len(regular)} found. Say “payment schedules” for the list.")
        lines.append("\nReply “paid <company>”, “<company> is on autopay”, or “ignore <company> bills”.")
        return "\n".join(lines)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _match(words: str, found: list[Company], *, unpaid_only: bool) -> Company | None:
    w = _norm(words)
    if len(w) < 3:
        return None
    pool = [c for c in found if c.unpaid] if unpaid_only else found
    for c in pool:
        if w in (_norm(c.name), _norm(c.domain), _norm(c.domain.split(".")[0])):
            return c
    hits = [c for c in pool if w in _norm(c.name) or w in _norm(c.domain)]
    return hits[0] if len(hits) == 1 else None
