"""Normalized shapes every collector returns, so the brief never sees a source-specific format."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable


@dataclass
class Event:
    title: str
    start: datetime
    end: datetime | None
    all_day: bool
    location: str = ""
    person: str | None = None
    birthday: bool = False
    sources: list[str] = field(default_factory=list)
    contact: str = ""

    def dedupe_title(self) -> str:
        return re.sub(r"[^a-z0-9]+", "", self.title.lower())

    def key(self) -> str:
        when = self.start.date().isoformat() if self.all_day else self.start.strftime("%Y-%m-%dT%H:%M")
        return f"{when}|{self.person or ''}|{self.dedupe_title()}"

    def label(self) -> str:
        who = f" ({self.person})" if self.person else ""
        return f"{self.title}{who}"


@dataclass
class Task:
    uid: str
    title: str
    source: str
    due: date | None = None
    first_seen: date | None = None
    due_at: datetime | None = None


@dataclass
class Weather:
    condition: str
    high: float | None
    low: float | None


@dataclass
class Collected:
    events: list[Event] = field(default_factory=list)
    tasks: list[Task] = field(default_factory=list)
    weather: Weather | None = None
    email: dict[str, Any] | None = None
    bills: dict[str, Any] | None = None
    failed: dict[str, str] = field(default_factory=dict)
    stale: dict[str, str] = field(default_factory=dict)
    needs: list[Any] | None = None
    holidays: list[Any] = field(default_factory=list)


class Actor:

    def __init__(self, dry_run: bool = False):
        self.dry_run = dry_run
        self.log: list[str] = []

    def run(self, description: str, fn: Callable[[], Any]) -> Any:
        self.log.append(description)
        return None if self.dry_run else fn()
