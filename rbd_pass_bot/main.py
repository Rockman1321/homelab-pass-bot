"""Entrypoint: the poll loop, plus the chat listener, timers and leave-by watcher threads."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from . import outbox
from .config import load_config
from .db import Store
from .listener import Listener
from .calsync import default_places, maybe_calsync
from . import needs
from .collectors.ha import HomeAssistant
from .tickets import Tickets
from .timers import TimerWatcher
from .travel import TravelWatcher
from . import schedules
from .mailsort import run_mail_sort
from .mailtriggers import run_mail_triggers
from .service import run_cycle

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


def seconds_until_next(config, now: datetime) -> float:
    waits = [timedelta(minutes=config.poll_minutes)]
    for at in (config.morning_brief_at, config.reminders.ping_at, config.email.sort.suggest_at):
        nxt = now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        waits.append(nxt - now)
    return max(5.0, min(waits).total_seconds())


def main() -> None:
    config = load_config()
    store = Store(config.db_path)
    logger.info("rbd-pass-bot starting (morning brief %s, reminder ping %s, poll every %.0f min)",
                config.morning_brief_at.strftime("%H:%M"), config.reminders.ping_at.strftime("%H:%M"),
                config.poll_minutes)
    if config.matrix.enabled:
        outbox.Flusher(config.matrix, store).start()
    if config.travel.enabled and config.matrix.enabled:
        tickets = Tickets(config.places.ticketmaster_api_key, store, config.tz) \
            if config.places.ticketmaster_api_key else None
        TravelWatcher(config, store, HomeAssistant(config.home_assistant, config.tz),
                      places=default_places(config, store), tickets=tickets).start()
    if config.reminders.timers.enabled and config.matrix.enabled:
        TimerWatcher(config, store, HomeAssistant(config.home_assistant, config.tz)).start()
    listener = None
    if config.control.enabled and config.matrix.enabled:
        listener = Listener(config, store)
        listener.start()
    while True:
        if listener is not None and not listener.is_alive():
            raise SystemExit("chat listener thread died; exiting so systemd restarts the bot")
        now = datetime.now(config.tz)
        try:
            run_mail_triggers(config, store, now)
        except Exception:
            logger.exception("mail triggers failed")
        try:
            run_cycle(config, store, now)
        except Exception:
            logger.exception("cycle failed")
        try:
            needs.run_daily(config, store, now)
        except Exception:
            logger.exception("needs-you ping failed")
        try:
            run_mail_sort(config, store, now)
        except Exception:
            logger.exception("mail sorting failed")
        try:
            schedules.refresh(config, store, now)
        except Exception:
            logger.exception("payment schedules failed")
        try:
            maybe_calsync(config, store, datetime.now(config.tz))
        except Exception as exc:
            logger.warning("calendar sync failed: %s", type(exc).__name__)
        time.sleep(seconds_until_next(config, datetime.now(config.tz)))


if __name__ == "__main__":
    main()
