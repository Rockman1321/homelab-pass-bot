"""Home control from chat: resolves target words to configured devices, checks live state in HA, acts through the allowlist and says what happened."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import requests

from .collectors.ha import HomeAssistant
from .commands import Intent
from .config import Device
from .models import Actor

logger = logging.getLogger(__name__)

_FILLER = re.compile(r"\b(?:the|my|in|on|of|all|both|every|any|lights?)\b")
_SWEEP = {"", "everything", "stuff"}
_OFF_STATES = {"off", "unavailable", "unknown"}

_SERVICES = {
    "light": {"on": "turn_on", "off": "turn_off", "brightness": "turn_on", "dimmer": "turn_on", "brighter": "turn_on"},
    "switch": {"on": "turn_on", "off": "turn_off"},
    "vacuum": {"start": "start", "on": "start", "dock": "return_to_base", "off": "return_to_base",
               "stop": "stop"},
    "button": {"feed": "press"},
    "climate": {"on": "set_hvac_mode", "off": "set_hvac_mode", "temperature": "set_temperature",
                "warmer": "set_temperature", "cooler": "set_temperature"},
}
_CLIMATE_WORDS = {"thermostat": "", "temperature": "", "temp": "", "hvac": "", "heat": "heat", "heater": "heat",
                  "heating": "heat", "furnace": "heat", "ac": "cool", "a/c": "cool", "air": "cool",
                  "air conditioning": "cool", "air conditioner": "cool", "cooling": "cool"}
_MODE_NAME = {"heat": "heat", "cool": "AC", "heat_cool": "auto", "auto": "auto", "off": "off",
              "fan_only": "fan only", "dry": "dry"}
_VACUUM_FEATURES = {"start": 8192, "stop": 8, "pause": 4, "return_to_base": 16}
_DONE = {"turn_on": "Turned on", "turn_off": "Turned off", "start": "Started", "stop": "Stopped",
         "return_to_base": "Sent home", "press": "Triggered"}
_DO = {"turn_on": "turn on", "turn_off": "turn off", "start": "start", "stop": "stop",
       "return_to_base": "send home", "press": "trigger"}
_SAY = "_say"
_LEVEL = ("brightness", "dimmer", "brighter")


def join(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", _FILLER.sub(" ", s.lower().replace("’", "'"))).strip()


def resolve(target: str, devices: list[Device]) -> tuple[list[Device], bool]:
    t = _norm(target)
    if t in _SWEEP:
        return [d for d in devices if d.sweep], False

    def names(d: Device) -> list[str]:
        extra = list(_CLIMATE_WORDS) if d.domain == "climate" else []
        return [n for n in (_norm(x) for x in [d.name, *d.aliases, *extra]) if n]

    exact = [d for d in devices if t in names(d)]
    if exact:
        return exact, False
    room = [d for d in devices if d.sweep and d.room and _norm(d.room) == t]
    if room:
        return room, False
    within = [(max(len(n) for n in names(d) if re.search(rf"\b{re.escape(n)}\b", t)), d)
              for d in devices if any(re.search(rf"\b{re.escape(n)}\b", t) for n in names(d))]
    if within:
        best = max(n for n, _ in within)
        return [d for n, d in within if n == best], False
    partial = [d for d in devices if any(re.search(rf"\b{re.escape(t)}\b", n) for n in names(d))]
    return partial, len(partial) > 1


@dataclass
class Plan:
    steps: list[tuple[Device, str, dict]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    lead: str = ""
    confirm: bool = False


class Home:
    def __init__(self, ha: HomeAssistant, devices: list[Device], actor: Actor):
        self.ha = ha
        self.devices = devices
        self.actor = actor

    def device_names(self) -> list[str]:
        return [d.name for d in self.devices]

    def plan(self, intent: Intent) -> tuple[Plan | None, str]:
        if not self.devices:
            return None, "No devices are set up for chat control yet."
        states = self.ha.states()
        if intent.action == "status":
            return None, self._status(intent.target, states)
        targets, ambiguous = resolve(intent.target, self.devices)
        if _norm(intent.target) in _SWEEP and intent.action not in ("on", "off", *_LEVEL):
            targets = [d for d in self.devices if intent.action in _SERVICES.get(d.domain, {})]
            if len(targets) != 1:
                return None, f"Which one: {join([d.name for d in targets])}?" if targets else "Which device?"
        if not targets:
            return None, f"I don't know a device called “{intent.target}”. Say “help” for the list."
        if ambiguous:
            return None, f"Which one: {join([d.name for d in targets])}?"

        sweep = _norm(intent.target) in _SWEEP
        plan = Plan()
        if sweep and intent.action == "off":
            targets = [d for d in targets if states.get(d.entity, {}).get("state") not in _OFF_STATES]
            if not targets:
                return None, "Nothing's on."
            plan.lead = f"{join([d.name for d in targets])} {'was' if len(targets) == 1 else 'were'} on."
        if sweep and intent.action in ("dimmer", "brighter"):
            targets = [d for d in targets if d.domain == "light"
                       and states.get(d.entity, {}).get("state") == "on"]
            if not targets:
                return None, "No lights are on."
        for d in targets:
            st = states.get(d.entity)
            service = _SERVICES.get(d.domain, {}).get(intent.action)
            if intent.action in ("dimmer", "brighter") and service and st is not None and st["state"] != "unavailable":
                self._step(plan, d, intent, st)
                continue
            if d.domain == "climate" and service and st is not None and st["state"] != "unavailable":
                self._climate(plan, d, intent, st)
                continue
            if service is None:
                plan.notes.append(f"{d.name} can't do “{intent.action}”.")
            elif st is None or st["state"] == "unavailable":
                plan.notes.append(f"{d.name} is unavailable in Home Assistant.")
            elif d.domain == "vacuum" and not int(st["attributes"].get("supported_features", 0)) & _VACUUM_FEATURES[service]:
                plan.notes.append(f"{d.name} doesn't support that.")
            elif d.domain in ("light", "switch") and intent.action in ("on", "off") and st["state"] == intent.action:
                plan.notes.append(f"{d.name} {'is' if not d.name.endswith('s') else 'are'} already {intent.action}.")
            else:
                data = {"brightness_pct": intent.value} if intent.action == "brightness" and intent.value is not None else {}
                plan.steps.append((d, service, data))
        if not plan.steps:
            return None, " ".join(plan.notes)
        return plan, ""

    def needs_confirm(self, plan: Plan) -> bool:
        return plan.confirm or any(d.confirm for d, _, _ in plan.steps)

    def describe(self, plan: Plan) -> str:
        return join([data[_SAY][1] if _SAY in data else f"{_DO[s]} {d.name}" for d, s, data in plan.steps])

    def _step(self, plan: Plan, d: Device, intent: Intent, st: dict) -> None:
        attrs, on = st.get("attributes") or {}, st["state"] == "on"
        are = "are" if d.name.endswith("s") else "is"
        modes = attrs.get("supported_color_modes") or []
        if modes and set(modes) <= {"onoff"}:
            plan.notes.append(f"{d.name} can't dim, only turn on and off.")
            return
        down = intent.action == "dimmer"
        if not on:
            if down:
                plan.notes.append(f"{d.name} {are} off.")
                return
            level = intent.value or 30
            plan.steps.append((d, "turn_on", {"brightness_pct": level,
                                              _SAY: (f"Turned on {d.name} at {level}%.", f"turn on {d.name} at {level}%")}))
            return
        b = attrs.get("brightness")
        cur = max(1, round(int(b) * 100 / 255)) if b is not None else 100
        low, mid = (cur <= 15, cur <= 30) if down else (cur < 15, cur < 30)
        step = intent.value or (5 if low else 10 if mid else 20)
        new = max(1, cur - step) if down else min(100, cur + step)
        if new == cur:
            plan.notes.append(f"{d.name} {are} already {'as dim as it goes' if down else 'at full brightness'} ({cur}%).")
            return
        verb = "Dimmed" if down else "Brightened"
        plan.steps.append((d, "turn_on", {"brightness_pct": new,
                                          _SAY: (f"{verb} {d.name} to {new}% (was {cur}%).",
                                                 f"{'dim' if down else 'brighten'} {d.name} to {new}%")}))

    def _climate(self, plan: Plan, d: Device, intent: Intent, st: dict) -> None:
        a, attrs, state = intent.action, st.get("attributes") or {}, st["state"]
        modes = attrs.get("hvac_modes") or []
        words = _norm(intent.target)
        want = next((m for w, m in sorted(_CLIMATE_WORDS.items(), key=lambda kv: -len(kv[0]))
                     if m and re.search(rf"\b{re.escape(w)}\b", words)), "")
        sp, cur = attrs.get("temperature"), attrs.get("current_temperature")
        now = f", {_deg(cur)} inside" if cur is not None else ""

        def step(service: str, data: dict, done: str, ask: str, confirm: bool = False) -> None:
            plan.steps.append((d, service, {**data, _SAY: (done, ask)}))
            plan.confirm = plan.confirm or confirm

        if a == "off":
            if state == "off":
                plan.notes.append(f"{d.name} is already off{now}.")
                return
            step("set_hvac_mode", {"hvac_mode": "off"}, f"Turned off {d.name} (was on {_MODE_NAME.get(state, state)}{now}).",
                 f"turn off {d.name} while it's on {_MODE_NAME.get(state, state)}{now}", confirm=state == "heat")
            return
        if a == "on":
            if not want:
                if state != "off":
                    plan.notes.append(f"{d.name} is already on {_MODE_NAME.get(state, state)}{_at(sp)}{now}.")
                else:
                    plan.notes.append(f"Heat or AC? Say “heat on” or “AC on”.")
                return
            if want not in modes:
                plan.notes.append(f"{d.name} can't do {_MODE_NAME[want]} (it offers {', '.join(_MODE_NAME.get(m, m) for m in modes)}).")
                return
            if state == want:
                plan.notes.append(f"The {_MODE_NAME[want]} is already on{_at(sp)}{now}.")
                return
            step("set_hvac_mode", {"hvac_mode": want}, f"Turned the {_MODE_NAME[want]} on{_at(sp)}{now}.",
                 f"turn the {_MODE_NAME[want]} on")
            return
        mode = want or (state if state in ("heat", "cool") else "")
        if not mode:
            how = "off" if state == "off" else f"on {_MODE_NAME.get(state, state)}"
            plan.notes.append(f"{d.name} is {how}, so say which: “heat to 70” or “AC to 74”.")
            return
        if mode not in modes:
            plan.notes.append(f"{d.name} can't do {_MODE_NAME[mode]}.")
            return
        if a == "temperature":
            if intent.value is None:
                plan.notes.append("To what temperature?")
                return
            target = float(intent.value)
        else:
            if sp is None or state != mode:
                plan.notes.append(f"{d.name} has no {_MODE_NAME[mode]} setpoint right now. Say “{'heat' if mode == 'heat' else 'AC'} to 70”.")
                return
            n = intent.value or 1
            target = float(sp) + (n if a == "warmer" else -n)
        lo, hi = attrs.get("min_temp"), attrs.get("max_temp")
        if (lo is not None and target < float(lo)) or (hi is not None and target > float(hi)):
            plan.notes.append(f"{d.name} only goes from {_deg(lo)} to {_deg(hi)}.")
            return
        if sp is not None and float(sp) == target and state == mode:
            plan.notes.append(f"{d.name} is already set to {_deg(target)}{now}.")
            return
        data = {"temperature": target}
        if state != mode:
            data["hvac_mode"] = mode
        lead = f"{_MODE_NAME[mode].capitalize()} on, set" if state != mode else "Set"
        step("set_temperature", data, f"{lead} {d.name} to {_deg(target)}{now}.",
             f"set {d.name} to {_deg(target)} ({_MODE_NAME[mode]})",
             confirm=not (d.comfort[0] <= target <= d.comfort[1]))

    def execute(self, plan: Plan) -> str:
        done, failed = [], []
        states = self.ha.states() if any(d.domain == "vacuum" for d, _, _ in plan.steps) else {}
        said = []
        for d, service, data in plan.steps:
            say = data.get(_SAY)
            data = {k: v for k, v in data.items() if k != _SAY}
            try:
                self.actor.run(f"HA {d.domain}.{service} {d.entity} {data or ''}".strip(),
                               lambda d=d, service=service, data=data: self.ha.control(d.entity, service, data))
                if say:
                    said.append(say[0])
                    continue
                label = f"{d.name} to {data['brightness_pct']}%" if "brightness_pct" in data else d.name
                if states.get(d.entity, {}).get("state") == "error":
                    label += " (it was reporting an error)"
                done.append((service, label))
            except requests.exceptions.ReadTimeout as exc:
                logger.warning("HA control %s.%s %s timed out, checking state: %s", d.domain, service, d.entity, exc)
                if self._landed(d, service, data):
                    if say:
                        said.append(say[0])
                    else:
                        done.append((service, d.name))
                else:
                    failed.append(f"Sent to {d.name}, but Home Assistant didn't confirm it in time. "
                                  f"Ask “is {d.name.lower()} on” in a minute to check.")
            except Exception as exc:
                logger.warning("HA control %s.%s %s failed: %s", d.domain, service, d.entity, exc)
                failed.append(f"Couldn't reach {d.name} ({exc.__class__.__name__}).")
        lines = []
        for service in dict.fromkeys(s for s, _ in done):
            verb = "Set" if service == "turn_on" and all("%" in l for s, l in done if s == service) else _DONE[service]
            lines.append(f"{verb} {join([l for s, l in done if s == service])}.")
        text = " ".join(filter(None, [plan.lead, *lines, *said, *plan.notes, *failed]))
        return f"[dry run] {text}" if self.actor.dry_run else text

    def _landed(self, d: Device, service: str, data: dict) -> bool:
        try:
            st = self.ha.state(d.entity)
        except Exception as exc:
            logger.warning("state check after timeout failed for %s: %s", d.entity, exc)
            return False
        if not st:
            return False
        attrs = st.get("attributes") or {}
        if service == "set_hvac_mode":
            return st["state"] == data.get("hvac_mode")
        if service == "set_temperature":
            ok = attrs.get("temperature") is not None and float(attrs["temperature"]) == float(data["temperature"])
            return ok and ("hvac_mode" not in data or st["state"] == data["hvac_mode"])
        if service in ("turn_on", "turn_off"):
            return st["state"] == ("on" if service == "turn_on" else "off")
        return False

    def _status(self, target: str, states: dict) -> str:
        if _norm(target) in _SWEEP:
            on = [d.name for d in self.devices if d.sweep and states.get(d.entity, {}).get("state") not in _OFF_STATES]
            return f"On now: {join(on)}." if on else "Nothing's on."
        targets, _ = resolve(target, self.devices)
        if not targets:
            return f"I don't know a device called “{target}”."
        return " ".join(_climate_status(d, states.get(d.entity)) if d.domain == "climate"
                        else f"{d.name}: {states.get(d.entity, {}).get('state', 'unknown')}." for d in targets)


def _deg(t) -> str:
    return f"{float(t):g}°" if t is not None else "?"


def _at(sp) -> str:
    return f" at {_deg(sp)}" if sp is not None else ""


def _climate_status(d: Device, st: dict | None) -> str:
    if not st or st["state"] in ("unavailable", "unknown"):
        return f"{d.name} is unavailable in Home Assistant."
    attrs = st.get("attributes") or {}
    mode, action = st["state"], attrs.get("hvac_action")
    cur = attrs.get("current_temperature")
    inside = f" ({_deg(cur)} inside)" if cur is not None else ""
    if mode == "off":
        return f"{d.name}: off{inside}."
    if attrs.get("temperature") is not None:
        target = f"set to {_deg(attrs['temperature'])}"
    elif attrs.get("target_temp_low") is not None:
        target = f"{_deg(attrs['target_temp_low'])}-{_deg(attrs['target_temp_high'])}"
    else:
        target = ""
    doing = {"heating": "heating now", "cooling": "cooling now", "idle": "idle", "fan": "fan only"}.get(action or "", "")
    return f"{d.name}: {_MODE_NAME.get(mode, mode)}{f', {target}' if target else ''}{f', {doing}' if doing else ''}{inside}."
