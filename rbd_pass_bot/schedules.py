"""Regular payment schedules worked out from past payment emails, and what's expected next."""
from __future__ import annotations

import calendar
import json
import logging
import re
import statistics
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta

from .bills import Message, _clean_name, fetch
from .config import Config
from .db import Store

logger = logging.getLogger(__name__)

HISTORY_DAYS = 400
SAME_PAYMENT_DAYS = 5
MIN_PAYMENTS = 3
GRACE_DAYS = 3
_ENDED = re.compile(r"\b(?:cancel+ed|cancellation|paid (?:in full|off)|account (?:is |has been )?closed|"
                    r"final (?:bill|payment|statement))\b", re.IGNORECASE)
META_KEY, META_DATE, META_MISSES = "payment_schedules", "payment_schedules_date", "payment_schedules_misses"
VERSION = "2026-11-15 ranges"


@dataclass
class Schedule:
    domain: str
    name: str
    cadence: str
    day: int | None
    day_to: int | None
    gap: int
    count: int
    first: date
    last: date
    next: date
    next_end: date
    ended: str = ""

    def status(self, today: date) -> tuple[str, int]:
        if self.ended:
            return "ended", 0
        late = (today - self.next_end).days
        if late <= GRACE_DAYS:
            return "upcoming", -late
        if late > self.gap + GRACE_DAYS:
            return "stopped", late
        return "missed", late

    def to_json(self) -> dict:
        return {k: (v.isoformat() if isinstance(v, date) else v) for k, v in asdict(self).items()}

    @classmethod
    def from_json(cls, d: dict) -> "Schedule":
        d = {k: (date.fromisoformat(v) if k in ("first", "last", "next", "next_end") else v) for k, v in d.items()}
        d.setdefault("day_to", d.get("day"))
        d.setdefault("next_end", d["next"])
        return cls(**d)


def cluster(days: list[date]) -> list[date]:
    out: list[date] = []
    for d in sorted(set(days)):
        if out and (d - out[-1]).days <= SAME_PAYMENT_DAYS:
            out[-1] = d
        else:
            out.append(d)
    return out


def _monthly_gaps(run: list[date]) -> bool:
    gaps = [(b - a).days for a, b in zip(run, run[1:])]
    return all(24 <= g <= 40 or 52 <= g <= 68 for g in gaps) and sum(g >= 52 for g in gaps) <= 1


def day_range(days: list[int]) -> tuple[int, int]:
    best = None
    for lo in set(days):
        width = max((x - lo) % 31 for x in days)
        if best is None or width < best[1]:
            best = (lo, width)
    return best


def _interval(run: list[date]) -> int | None:
    gaps = [(b - a).days for a, b in zip(run, run[1:])]
    med = statistics.median(gaps)
    if not (13 <= med <= 15 or 85 <= med <= 95):
        return None
    return round(med) if all(abs(g - med) <= 0.15 * med for g in gaps) else None


def _on_day(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def _next_monthly(last: date, day: int) -> date:
    target = last + timedelta(days=30)
    cands = []
    for k in (-1, 0, 1):
        y, m = divmod(target.month - 1 + k, 12)
        cands.append(_on_day(target.year + y, m + 1, day))
    return min(cands, key=lambda c: abs((c - target).days))


RANGE_DAYS = 7
RECENT = 6
GAP_WINDOW = 5


def detect(payments: list[date]) -> dict | None:
    ev = cluster(payments)
    for start in range(0, len(ev) - MIN_PAYMENTS + 1):
        run = ev[start:]
        last = run[-1]
        if _monthly_gaps(run):
            gaps = [(b - a).days for a, b in zip(run, run[1:]) if (b - a).days <= 40]
            gap = round(statistics.median(gaps or [30]))
            lo, width = day_range([d.day for d in run[-RECENT:]])
            if width <= RANGE_DAYS:
                nxt = _next_monthly(last, lo)
                return {"cadence": "monthly", "day": lo, "day_to": (lo + width - 1) % 31 + 1, "gap": gap,
                        "run": run, "next": nxt, "next_end": nxt + timedelta(days=width)}
            nxt = last + timedelta(days=gap)
            return {"cadence": "monthly", "day": None, "day_to": None, "gap": gap, "run": run,
                    "next": nxt - timedelta(days=GAP_WINDOW), "next_end": nxt + timedelta(days=GAP_WINDOW)}
        gap = _interval(run)
        if gap is not None:
            nxt = last + timedelta(days=gap)
            return {"cadence": f"every {gap} days", "day": None, "day_to": None, "gap": gap, "run": run,
                    "next": nxt, "next_end": nxt}
    return None


def find(messages: list[Message]) -> list[Schedule]:
    by: dict[str, list[Message]] = {}
    for m in messages:
        by.setdefault(m.domain, []).append(m)
    out = []
    for alex, ms in by.items():
        f = detect([m.received for m in ms if m.kind == "payment"])
        if f is None:
            continue
        run, last = f["run"], f["run"][-1]
        names: dict[str, int] = {}
        for m in ms:
            names[m.sender] = names.get(m.sender, 0) + 1
        ended = next((m.subject for m in sorted(ms, key=lambda m: m.received, reverse=True)
                      if m.received >= last and _ENDED.search(m.subject)), "")
        out.append(Schedule(domain=alex, name=_clean_name(max(names, key=names.get), alex), cadence=f["cadence"],
                            day=f["day"], day_to=f["day_to"], gap=f["gap"], count=len(run), first=run[0],
                            last=last, next=f["next"], next_end=f["next_end"], ended=ended))
    return sorted(out, key=lambda s: s.name.lower())


def misses(messages: list[Message], found: list[Schedule]) -> list[dict]:
    have = {s.domain for s in found}
    by: dict[str, list[Message]] = {}
    for m in messages:
        if m.kind == "payment" and m.domain not in have:
            by.setdefault(m.domain, []).append(m)
    out = []
    for alex, ms in by.items():
        days = cluster([m.received for m in ms])
        if len(days) >= MIN_PAYMENTS:
            out.append({"domain": alex, "name": _clean_name(ms[0].sender, alex),
                        "dates": [d.isoformat() for d in days]})
    return sorted(out, key=lambda x: -len(x["dates"]))


def refresh(config: Config, store: Store, now: datetime, *, force: bool = False) -> list[Schedule] | None:
    if not (config.email.enabled and config.email.sort.enabled and config.email.bills.enabled):
        return None
    today = now.date().isoformat()
    if not force and store.get_meta(META_DATE) == f"{today} {VERSION}":
        return load(store)
    msgs = fetch(config, now, days=HISTORY_DAYS, top=999)
    found = find(msgs)
    store.set_meta(META_KEY, json.dumps([s.to_json() for s in found]))
    store.set_meta(META_MISSES, json.dumps(misses(msgs, found)))
    store.set_meta(META_DATE, f"{today} {VERSION}")
    logger.info("payment schedules: %d found in %d bill emails", len(found), len(msgs))
    return found


def load(store: Store) -> list[Schedule]:
    try:
        return [Schedule.from_json(d) for d in json.loads(store.get_meta(META_KEY) or "[]")]
    except (ValueError, TypeError, KeyError):
        return []


def _short(d: date) -> str:
    return d.strftime("%b %-d")


def _ord(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _when(s: Schedule) -> str:
    if s.day is None:
        return s.cadence if s.cadence != "monthly" else f"monthly, every ~{s.gap} days"
    if s.day == s.day_to or (s.day_to - s.day) % 31 <= 1:
        return f"~{_ord(s.day)} monthly"
    return f"{_ord(s.day)}–{_ord(s.day_to)} monthly"


def _window(s: Schedule) -> str:
    if s.next == s.next_end:
        return f"~{_short(s.next)}"
    if s.next.month == s.next_end.month:
        return f"{_short(s.next)}–{s.next_end.day}"
    return f"{_short(s.next)}–{_short(s.next_end)}"


def describe(s: Schedule, today: date) -> str:
    base = f"{s.name}: {_when(s)} ({s.count} payments since {_short(s.first)})"
    state, n = s.status(today)
    if state == "ended":
        return f"{base} · ended: “{s.ended}”"
    if state == "upcoming":
        return f"{base} · next {_window(s)}"
    if state == "stopped":
        return f"{base} · last {_short(s.last)}, nothing since (stopped?)"
    return f"{base} · ⚠️ expected {_window(s)}, nothing seen ({n}d late)"


def load_misses(store: Store) -> list[dict]:
    try:
        return json.loads(store.get_meta(META_MISSES) or "[]")
    except ValueError:
        return []


def listing(found: list[Schedule], today: date, not_regular: list[dict] = ()) -> str:
    lines = ["**Payment schedules** (from payment emails, last 13 months; dry run, no pings yet)"]
    lines += [f"- {describe(s, today)}" for s in found] or ["- none found"]
    if not_regular:
        lines.append("\nPayments that don't look regular (3+ payments, newest last):")
        for x in not_regular[:15]:
            days = [date.fromisoformat(d) for d in x["dates"]]
            shown = ", ".join(_short(d) for d in days[-8:])
            lines.append(f"- {x['name']} ({len(days)}): {'…, ' if len(days) > 8 else ''}{shown}")
    return "\n".join(lines)
