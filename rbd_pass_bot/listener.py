"""Matrix listener thread: long-polls the bot's room and hands messages from allowed senders to the chat handler."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta

from . import matrix, outbox
from .config import Config
from .control import Handler
from .db import Store

logger = logging.getLogger(__name__)

MAX_AGE = timedelta(minutes=5)


def _command_text(event: dict) -> str | None:
    content = event.get("content") or {}
    if event.get("type") != "m.room.message" or content.get("msgtype") != "m.text":
        return None
    if (content.get("m.relates_to") or {}).get("rel_type") == "m.replace":
        return None
    lines = [ln for ln in str(content.get("body", "")).splitlines() if not ln.startswith(">")]
    return "\n".join(lines).strip() or None


def _image(event: dict) -> str | None:
    content = event.get("content") or {}
    if event.get("type") != "m.room.message" or content.get("msgtype") != "m.image":
        return None
    info = content.get("info") or {}
    if info.get("size", 0) > matrix.MAX_MEDIA or not str(info.get("mimetype", "image/")).startswith("image/"):
        return None
    url = content.get("url")
    return url if isinstance(url, str) else None


class Listener(threading.Thread):
    def __init__(self, config: Config, store: Store):
        super().__init__(name="matrix-listener", daemon=True)
        self.config = config
        self.store = store
        self.handler = Handler(config, store)
        self.allowed = set(config.control.allowed_senders)

    def run(self) -> None:
        cfg = self.config.matrix
        since = self.store.get_meta("matrix_since")
        backoff = 5
        logger.info("chat control listening in %s for %s", cfg.room_id, ", ".join(sorted(self.allowed)))
        while True:
            try:
                data = matrix.sync(cfg, since)
                backoff = 5
            except Exception as exc:
                logger.warning("Matrix sync failed: %s (retrying in %ds)", exc, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 300)
                continue
            if since is not None:
                events = data.get("rooms", {}).get("join", {}).get(cfg.room_id, {}).get("timeline", {}).get("events", [])
                for event in events:
                    try:
                        self._on_event(event)
                    except Exception:
                        logger.exception("chat event failed")
            since = data.get("next_batch", since)
            self.store.set_meta("matrix_since", since)

    def _on_event(self, event: dict) -> None:
        sender = event.get("sender", "")
        text = _command_text(event)
        image = _image(event) if text is None else None
        if (text is None and image is None) or sender not in self.allowed:
            return
        now = datetime.now(self.config.tz)
        sent = datetime.fromtimestamp(event.get("origin_server_ts", 0) / 1000, self.config.tz)
        if now - sent > MAX_AGE:
            logger.info("skipping a %s-old message from %s", now - sent, sender)
            return
        if image is not None:
            outbox.say(self.config.matrix, self.store, "📷 Reading that screenshot, give me a minute…",
                       notice=True, ttl=timedelta(minutes=5))
            try:
                data = matrix.download(self.config.matrix, image)
            except Exception as exc:
                logger.warning("screenshot download failed: %s", type(exc).__name__)
                reply = "I couldn't download that image from Matrix."
            else:
                reply = self.handler.handle_image(data, sender, now)
        else:
            reply = self.handler.handle(text, sender, now)
        outbox.say(self.config.matrix, self.store, reply, notice=True, ttl=timedelta(minutes=15))
