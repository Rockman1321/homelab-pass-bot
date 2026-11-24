"""The shared Household calendar on Nextcloud, which the bot can edit from chat; asks HA to re-read it after each write."""
from __future__ import annotations

import logging
import threading
from dataclasses import replace

logger = logging.getLogger(__name__)


def enabled(config) -> bool:
    cs, h = config.calendar_sync, config.calendar_sync.household
    return bool(h.enabled and h.nextcloud_calendar and cs.url and cs.username and cs.password)


def household_calendar(config, session=None):
    from .calwriter import BotCalendar
    cs = config.calendar_sync
    return BotCalendar(replace(cs, calendar=cs.household.nextcloud_calendar, create=False), session=session)


def _refresh_ha(config) -> None:
    entity = config.calendar_sync.household.ha_entity
    if not entity:
        return
    try:
        from .collectors.ha import HomeAssistant
        HomeAssistant(config.home_assistant, config.tz)._service(
            "homeassistant", "update_entity", {"entity_id": entity}, response=False)
    except Exception as exc:
        logger.info("HA refresh of the Household calendar failed: %s", type(exc).__name__)


def after_write(config, store) -> None:
    if not enabled(config):
        return
    threading.Thread(target=_refresh_ha, args=(config,), name="household-refresh", daemon=True).start()
