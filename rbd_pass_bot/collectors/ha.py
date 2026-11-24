"""Home Assistant client and the bot's only path into HA. HA tokens can't be scoped, so this module's service allowlist is the enforcement point."""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

from ..config import HomeAssistantConfig
from ..models import Event, Task, Weather

logger = logging.getLogger(__name__)

_ALLOWED_SERVICES = {
    ("todo", "get_items"),
    ("weather", "get_forecasts"),
    ("waze_travel_time", "get_travel_times"),
}

_CONTROL_SERVICES = {
    "light": {"turn_on", "turn_off"},
    "switch": {"turn_on", "turn_off"},
    "vacuum": {"start", "stop", "pause", "return_to_base"},
    "button": {"press"},
    "climate": {"set_hvac_mode", "set_temperature"},
}
_SLOW_DOMAINS = {"climate": 45}


class HomeAssistant:
    def __init__(self, cfg: HomeAssistantConfig, tz: ZoneInfo, timeout: float = 20,
                 control_entities: frozenset[str] = frozenset(), todo_write: frozenset[str] = frozenset()):
        self.cfg = cfg
        self.tz = tz
        self.timeout = timeout
        self.control_entities = control_entities
        self.todo_write = todo_write
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {cfg.token}"})

    def _service(self, domain: str, service: str, data: dict, *, response: bool) -> dict:
        script_ok = (domain == "script" and f"script.{service}" == self.cfg.publish_script)
        refresh_ok = ((domain, service) == ("homeassistant", "update_entity")
                      and data.get("entity_id") in (*self.cfg.todo_lists, *self.cfg.calendars))
        if (domain, service) not in _ALLOWED_SERVICES and not (script_ok or refresh_ok):
            raise PermissionError(f"HA service {domain}.{service} is not on the bot's allowlist")
        url = f"{self.cfg.url}/api/services/{domain}/{service}"
        resp = self.session.post(url, json=data, params={"return_response": ""} if response else None,
                                 timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()


    def coords(self, entity_id: str) -> tuple[float, float] | None:
        if not entity_id.split(".", 1)[0] in ("zone", "person", "device_tracker"):
            raise ValueError(f"not a location entity: {entity_id}")
        resp = self.session.get(f"{self.cfg.url}/api/states/{entity_id}", timeout=self.timeout)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        a = resp.json().get("attributes", {})
        return (float(a["latitude"]), float(a["longitude"])) if "latitude" in a and "longitude" in a else None

    def travel_minutes(self, origin: str, destination: str) -> float | None:
        data = self._service("waze_travel_time", "get_travel_times",
                             {"origin": origin, "destination": destination, "region": "us", "realtime": True},
                             response=True)
        routes = (data.get("service_response") or {}).get("routes") or []
        return float(routes[0]["duration"]) if routes else None

    def calendar_events(self, entity_id: str, start: datetime, end: datetime) -> list[dict]:
        if not entity_id.startswith("calendar."):
            raise ValueError(f"not a calendar entity: {entity_id}")
        for attempt in (1, 2):
            resp = self.session.get(
                f"{self.cfg.url}/api/calendars/{entity_id}",
                params={"start": start.isoformat(), "end": end.isoformat()},
                timeout=self.timeout,
            )
            if resp.status_code >= 500 and attempt == 1:
                logger.info("HA calendar %s answered %s, retrying once", entity_id, resp.status_code)
                time.sleep(3)
                continue
            resp.raise_for_status()
            return resp.json()

    def events(self, start: datetime, end: datetime) -> list[tuple[str, dict]]:
        out = []
        for entity in self.cfg.calendars:
            out += [(entity, e) for e in self.calendar_events(entity, start, end)]
        return out

    def tasks(self) -> list[Task]:
        tasks = []
        for entity in self.cfg.todo_lists:
            try:
                self._service("homeassistant", "update_entity", {"entity_id": entity}, response=False)
            except Exception as exc:
                logger.warning("refresh of %s failed, using HA's cached list: %s", entity, exc)
            result = self._service("todo", "get_items",
                                   {"entity_id": entity, "status": ["needs_action"]}, response=True)
            items = result.get("service_response", {}).get(entity, {}).get("items", [])
            for item in items:
                due = item.get("due")
                due_at = datetime.fromisoformat(due).astimezone(self.tz) if due and len(due) > 10 else None
                tasks.append(Task(
                    uid=item.get("uid", item.get("summary", "")),
                    title=item.get("summary", ""),
                    source=entity,
                    due=due_at.date() if due_at else date.fromisoformat(due[:10]) if due else None,
                    due_at=due_at,
                ))
        return tasks

    def weather_today(self) -> Weather | None:
        if not self.cfg.weather_entity:
            return None
        result = self._service("weather", "get_forecasts",
                               {"entity_id": self.cfg.weather_entity, "type": "daily"}, response=True)
        forecast = result.get("service_response", {}).get(self.cfg.weather_entity, {}).get("forecast", [])
        if not forecast:
            return None
        today = forecast[0]
        return Weather(condition=today.get("condition", ""),
                       high=today.get("temperature"), low=today.get("templow"))

    def states(self) -> dict[str, dict]:
        resp = self.session.get(f"{self.cfg.url}/api/states", timeout=self.timeout)
        resp.raise_for_status()
        return {e["entity_id"]: e for e in resp.json()}

    def state(self, entity_id: str) -> dict | None:
        resp = self.session.get(f"{self.cfg.url}/api/states/{entity_id}", timeout=self.timeout)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()


    def control(self, entity_id: str, service: str, data: dict | None = None) -> None:
        domain = entity_id.split(".", 1)[0]
        if entity_id not in self.control_entities or service not in _CONTROL_SERVICES.get(domain, ()):
            raise PermissionError(f"{domain}.{service} on {entity_id} is not on the bot's control allowlist")
        timeout = max(self.timeout, _SLOW_DOMAINS.get(domain, 0))
        resp = self.session.post(f"{self.cfg.url}/api/services/{domain}/{service}",
                                 json={"entity_id": entity_id, **(data or {})}, timeout=timeout)
        resp.raise_for_status()

    def add_todo(self, entity_id: str, item: str, due: datetime | date | None = None) -> None:
        if entity_id not in self.todo_write:
            raise PermissionError(f"todo.add_item on {entity_id} is not on the bot's allowlist")
        data = {"entity_id": entity_id, "item": item}
        if isinstance(due, datetime):
            data["due_datetime"] = due.astimezone(self.tz).strftime("%Y-%m-%d %H:%M:%S")
        elif due is not None:
            data["due_date"] = due.isoformat()
        resp = self.session.post(f"{self.cfg.url}/api/services/todo/add_item", json=data, timeout=self.timeout)
        resp.raise_for_status()

    def set_todo_status(self, entity_id: str, uid: str, status: str = "completed") -> None:
        if entity_id not in self.todo_write or status not in ("completed", "needs_action"):
            raise PermissionError(f"todo.update_item on {entity_id} is not on the bot's allowlist")
        resp = self.session.post(f"{self.cfg.url}/api/services/todo/update_item",
                                 json={"entity_id": entity_id, "item": uid, "status": status}, timeout=self.timeout)
        resp.raise_for_status()

    def set_todo_due(self, entity_id: str, uid: str, due: datetime) -> None:
        if entity_id not in self.todo_write:
            raise PermissionError(f"todo.update_item on {entity_id} is not on the bot's allowlist")
        resp = self.session.post(f"{self.cfg.url}/api/services/todo/update_item",
                                 json={"entity_id": entity_id, "item": uid,
                                       "due_datetime": due.astimezone(self.tz).strftime("%Y-%m-%d %H:%M:%S")},
                                 timeout=self.timeout)
        resp.raise_for_status()

    def publish_brief(self, status: str, summary: str, degraded: list[str]) -> None:
        domain, service = self.cfg.publish_script.split(".", 1)
        self._service(domain, service, {"status": status, "summary": summary, "degraded": degraded},
                      response=False)


def parse_ha_event(raw: dict, tz: ZoneInfo) -> tuple[datetime, datetime | None, bool]:
    def one(v: dict | None) -> tuple[datetime | None, bool]:
        if not v:
            return None, False
        if "dateTime" in v:
            dt = datetime.fromisoformat(v["dateTime"])
            return (dt if dt.tzinfo else dt.replace(tzinfo=tz)).astimezone(tz), False
        d = date.fromisoformat(v["date"])
        return datetime(d.year, d.month, d.day, tzinfo=tz), True

    start, all_day = one(raw.get("start"))
    end, _ = one(raw.get("end"))
    if start is None:
        raise ValueError(f"event without start: {raw.get('summary')!r}")
    if all_day and end is not None and end <= start:
        end = start + timedelta(days=1)
    return start, end, all_day
