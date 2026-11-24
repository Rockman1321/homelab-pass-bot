"""Messages that must survive a short Matrix outage: queued in SQLite and retried in order."""
from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone

from . import matrix
from .config import MatrixConfig
from .db import Store

logger = logging.getLogger(__name__)

RETRY_EVERY = 30
DEFAULT_TTL = timedelta(hours=6)


def deliver(cfg: MatrixConfig, store: Store, content: dict, *, room_id: str = "",
            ttl: timedelta = DEFAULT_TTL) -> bool:
    room_id = room_id or cfg.room_id
    txn = uuid.uuid4().hex
    if not store.outbox_pending():
        try:
            matrix.put(cfg, room_id, content, txn)
            return True
        except Exception as exc:
            logger.warning("Matrix send failed, queued for retry: %s", exc)
    store.outbox_add(room_id, txn, content, datetime.now(timezone.utc) + ttl)
    return False


def say(cfg: MatrixConfig, store: Store, text: str, *, notice: bool = False,
        ttl: timedelta = DEFAULT_TTL) -> bool:
    return deliver(cfg, store, matrix.message(text, notice=notice), ttl=ttl)


def flush(cfg: MatrixConfig, store: Store, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    sent = 0
    for row in store.outbox_pending():
        if datetime.fromisoformat(row["expires_at"]) < now:
            logger.warning("dropping a queued Matrix message from %s (expired after %d attempts): %.80s",
                           row["created_at"], row["attempts"], row["content"].get("body", ""))
            store.outbox_remove(row["id"])
            continue
        try:
            matrix.put(cfg, row["room_id"], row["content"], row["txn_id"])
        except Exception as exc:
            store.outbox_failed(row["id"], str(exc))
            break
        store.outbox_remove(row["id"])
        sent += 1
    if sent:
        logger.info("sent %d queued Matrix message(s)", sent)
    return sent


class Flusher(threading.Thread):
    def __init__(self, cfg: MatrixConfig, store: Store):
        super().__init__(name="matrix-outbox", daemon=True)
        self.cfg, self.store = cfg, store
        self._halt = threading.Event()

    def run(self) -> None:
        while not self._halt.wait(RETRY_EVERY):
            try:
                if self.store.outbox_pending():
                    flush(self.cfg, self.store)
            except Exception:
                logger.exception("outbox flush failed")

    def stop(self) -> None:
        self._halt.set()
