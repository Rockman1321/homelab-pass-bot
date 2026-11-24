"""Turns a chat message into an Intent: a fixed grammar first, then the local model, which only fills in Intent fields as JSON."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass

import requests

from .config import OllamaConfig
from .ollama import auth_headers

logger = logging.getLogger(__name__)

HOME_ACTIONS = ("on", "off", "brightness", "dimmer", "brighter", "start", "dock", "stop", "feed", "status", "temperature", "warmer", "cooler")
MUSIC_ACTIONS = ("play", "next", "add", "skip", "previous", "pause", "resume", "now", "queue", "remove",
                 "shuffle_on", "shuffle_off", "clear",
                 "move_up", "volume", "louder", "quieter", "radio_on", "radio_off", "transfer",
                 "join", "unjoin")
_LLM_MUSIC_ACTIONS = tuple(a for a in MUSIC_ACTIONS if a != "clear")
MEDIA_TYPES = ("", "track", "artist", "album", "playlist")


@dataclass
class Intent:
    kind: str
    action: str = ""
    target: str = ""
    media_type: str = ""
    player: str = ""
    value: int | None = None
    source: str = "grammar"
    shuffle: bool = False

    def as_dict(self) -> dict:
        return asdict(self)


def _base(text: str) -> str:
    t = text.strip().replace("’", "'").lower()
    t = re.sub(r"^(?:hey |ok |okay )?pass-?bot[,:]?\s+", "", t)
    t = re.sub(r"\b(?:please|pls|can you|could you|would you|for me)\b", " ", t)
    t = re.sub(r"[\s?!.,]+$", "", t)
    return re.sub(r"\s+", " ", t).strip()


_LEAD_IN = r"^(?:(?:also|and|then|oh|ok|okay|alright|so)[,]? )+"


def normalize(text: str) -> str:
    return re.sub(_LEAD_IN, "", _base(text))


def _says_also(text: str) -> bool:
    m = re.match(_LEAD_IN, _base(text))
    return bool(m) and "also" in m[0].split()


_SPLITS = (re.compile(r"\s*(?:\n|;|,? and then |,? then |,? and also |,? also )\s*", re.I),
           re.compile(r"\s*(?:\n|;|,? and then |,? then |,? and also |,? also |,? and |, )\s*", re.I))


def parse_many(text: str, music_rooms: list[str]) -> list[Intent] | None:
    multi = _multi_room(text, music_rooms)
    if multi is not None:
        return multi
    for split in _SPLITS:
        parts = [p for p in split.split(text.strip()) if p.strip()]
        if len(parts) < 2:
            continue
        intents = [parse_grammar(p, music_rooms) for p in parts]
        if all(i is not None and i.kind in ("home", "music") for i in intents):
            return _carry_room(intents)
    return None


_FOLLOWS_ROOM = {"resume", "pause", "skip", "previous", "volume", "louder", "quieter", "now", "queue",
                 "shuffle_on", "shuffle_off", "remove", "move_up", "next", "add", "clear"}


def _carry_room(intents: list[Intent]) -> list[Intent]:
    room = ""
    for i in intents:
        if i.kind != "music":
            continue
        if i.player and i.action != "join":
            room = i.player
        elif not i.player and room and i.action in _FOLLOWS_ROOM:
            i.player = room
    return intents


def _multi_room(text: str, rooms: list[str]) -> list[Intent] | None:
    if not rooms:
        return None
    alt = "|".join(re.escape(r) for r in sorted(rooms, key=len, reverse=True))
    m = re.fullmatch(rf"(?P<body>.+?) (?:in|on) (?:the )?(?P<first>{alt})"
                     rf"(?P<rest>(?:(?:,|,? and) (?:the )?(?:{alt}))+)(?: speakers?| rooms?)?", normalize(text))
    if not m:
        return None
    first = parse_grammar(f"{m['body']} in the {m['first']}", rooms)
    if first is None or first.kind != "music" or first.action not in ("play", "resume"):
        return None
    others = [r for r in re.findall(rf"\b(?:{alt})\b", m["rest"]) if r != m["first"]]
    return [first, *(Intent("music", "join", m["first"], "", r) for r in dict.fromkeys(others))]


def _room_suffix(text: str, rooms: list[str]) -> tuple[str, str]:
    if rooms:
        alt = "|".join(re.escape(r) for r in sorted(rooms, key=len, reverse=True))
        m = re.match(rf"^(?P<body>.+?) (?:in|on|to) (?:the )?(?P<room>{alt})$", text)
        if m:
            return m["body"], m["room"]
    return text, ""


def _media_hint(query: str) -> tuple[str, str]:
    m = re.match(r"^(?:the )?(song|track|album|artist|playlist) (.+)$", query)
    if m:
        return m[2], "track" if m[1] == "song" else m[1]
    m = re.match(r"^(?:my |the |our )?(.+?) (playlist|album)$", query)
    if m:
        return m[1], m[2]
    return re.sub(r"^some ", "", query), ""


def _group(text: str, rooms: list[str], also: bool) -> Intent | None:
    if not rooms:
        return None
    alt = "|".join(re.escape(r) for r in sorted(rooms, key=len, reverse=True))
    room = rf"(?:the )?(?P<room>{alt})(?: speakers?)?"
    src = rf"(?:the )?(?P<src>{alt})(?: speakers?)?"
    too = r"(?: too| as well| also)"
    music = r"(?: (?:it|this|this song|the music|music|my music|the song|playback))?"
    joins = [
        rf"(?:extend|expand|spread|stretch){music}(?: out)? (?:to|into|in|over to) {room}{too}?",
        rf"(?:add|include|join|group|sync|connect|bring in) {room}"
        rf"(?: (?:to|in|into|with) (?:(?:the |this )?(?:music|group|playback|party)|{src}))?{too}?",
        rf"(?:play|put){music} (?:in|on) {room}{too}",
        rf"(?:have|let|make) {room} (?:play|join)(?: in| along)?{too}?",
        rf"{room}{too}",
    ]
    if also:
        joins += [rf"(?:play|put){music} (?:in|on) {room}", room]
    for pat in joins:
        m = re.fullmatch(pat, text)
        if m:
            return Intent("music", "join", (m.groupdict().get("src") or ""), "", m["room"])
    m = re.fullmatch(rf"(?:remove|drop|take|kick|unjoin|ungroup|unsync|disconnect)(?: out)? {room}(?: out)?"
                     rf"(?: (?:from|of) (?:the )?(?:group|music|party|playback))?", text)
    if m:
        return Intent("music", "unjoin", "", "", m["room"])
    return None


_VOL = r"(?:the )?(?:volume|vol|music|sound|speakers?|it)"
_LOUDER = r"louder|turn (?:it|this) up|too quiet|(?:volume|vol) up|(?:turn|crank|bump|raise) up " + _VOL + \
          r"|(?:turn|crank|bump|raise) " + _VOL + r" up|raise " + _VOL + r"|make it louder|i can'?t hear (?:it|the music)"
_QUIETER = r"quieter|softer|turn (?:it|this) down|too loud|(?:volume|vol) down|(?:turn|bring) down " + _VOL + \
           r"|(?:turn|bring) " + _VOL + r" down|lower " + _VOL + r"|make it (?:quieter|softer)"
_NUM = r"(\d{1,3})(?: ?%| percent)?"


def _volume(body: str, rooms: list[str]) -> tuple[str, int | None, str] | None:
    room = ""
    if rooms:
        alt = "|".join(re.escape(r) for r in sorted(rooms, key=len, reverse=True))
        m = re.fullmatch(rf"(?P<verb>(?:set|turn|put|change|bring|make) )?(?:the )?(?P<room>{alt})(?:'s)?"
                         rf" (?P<rest>(?:(?:volume|vol|music|sound|speakers?) ?)?.*)", body)
        if m and re.search(r"\b(?:volume|vol|louder|quieter|softer|music|sound|speakers?)\b", m["rest"]):
            room, body = m["room"], (m["verb"] or "") + m["rest"]
    body = re.sub(r"^(?:the )?(?:music|sound|speakers?) (?=louder|quieter|softer)", "", body)
    adjust = r"(?: a (?:little|bit|touch|notch|tad)(?: more)?| a little bit| some| slightly)?"
    if re.fullmatch(rf"(?:a (?:little|bit) )?(?:{_LOUDER}){adjust}", body):
        return "louder", None, room
    if re.fullmatch(rf"(?:a (?:little|bit) )?(?:{_QUIETER}){adjust}", body):
        return "quieter", None, room
    if re.fullmatch(r"(?:what'?s|what is) (?:the )?(?:volume|vol)(?: at| set to| on)?"
                    r"|how loud is (?:it|the music)|volume|vol", body):
        return "volume", None, room
    m = re.fullmatch(rf"(?:(?:set|put|change|turn|bring|make|adjust|crank|drop|lower|raise) )?{_VOL}"
                     rf"(?: (?:up|down))?(?: (?:to|at))? {_NUM}", body) \
        or re.fullmatch(rf"(?:(?:set|put|change|turn|bring|lower|raise) )?(?:volume|vol)(?: (?:up|down))? (?:to|at) {_NUM}", body) \
        or re.fullmatch(rf"{_NUM} volume|volume (?:at|to) {_NUM}", body)
    if m:
        n = next(g for g in m.groups() if g)
        return "volume", min(100, int(n)), room
    return None


def _music(text: str, rooms: list[str], also: bool = False) -> Intent | None:
    grouped = _group(text, rooms, also)
    if grouped is not None:
        return grouped
    body, room = _room_suffix(text, rooms)

    def mk(action: str, target: str = "", media_type: str = "", value: int | None = None) -> Intent:
        return Intent("music", action, target, media_type, room, value)

    if re.fullmatch(r"(?:radio|background radio|background music) on|(?:start|play) (?:the )?(?:background )?radio", body):
        return mk("radio_on")
    if re.fullmatch(r"(?:radio|background radio|background music) off|stop (?:the )?(?:background )?radio", body):
        return mk("radio_off")
    if re.fullmatch(r"(?:previous|prev|go back|back|last)(?: (?:song|track|one))?"
                    r"|play (?:the )?(?:previous|last) (?:song|track|one)(?: again)?", body):
        return mk("previous")
    m = re.fullmatch(r"(?:turn |switch )?shuffle (on|off)|(?:turn|switch) (on|off) shuffle|(un)shuffle", body)
    if m:
        return mk("shuffle_off" if (m[1] or m[2]) == "off" or m[3] else "shuffle_on")
    if re.fullmatch(r"(?:clear|empty|wipe) (?:the |out the )?queue|clear it out", body):
        return mk("clear")
    alt = "|".join(re.escape(r) for r in sorted(rooms, key=len, reverse=True)) or "(?!)"
    m = re.fullmatch(rf"(?:transfer|move|send|switch|shift)(?: (?:the |my )?(?:music|queue|playback|song|songs|it))?"
                     rf"(?: over)?(?: from (?:the )?(?P<src>{alt}))?(?: over)?", body)
    if m and room:
        return mk("transfer", target=m["src"] or "")
    if body == "mute":
        return mk("volume", value=0)
    if re.fullmatch(r"(?:skip|next)(?: (?:this|the))?(?: song| track)?", body):
        return mk("skip")
    if re.fullmatch(r"(?:pause|stop)(?: (?:the )?music)?", body):
        return mk("pause")
    if re.fullmatch(r"(?:resume|unpause|play|continue)(?: (?:the )?(?:music|playback|music playback))?"
                    r"|(?:resume|unpause|continue) (?:it|that)|start it (?:back up|up again|again)"
                    r"|(?:resume|continue) playing(?: (?:the )?music)?", body):
        return mk("resume")
    if re.fullmatch(r"(?:what'?s|what is) (?:playing|this(?: song)?(?: called)?)|what song is (?:this|playing)"
                    r"|who sings this(?: song)?|now playing|np", body):
        return mk("now")
    if re.fullmatch(r"(?:what'?s |show )?(?:in |on )?(?:the )?queue(?:d)?|what'?s (?:up )?next|up next|what'?s queued", body):
        return mk("queue")
    vol = _volume(body, rooms)
    if vol is not None:
        action, value, vroom = vol
        intent = mk(action, value=value)
        intent.player = vroom or room
        return intent
    m = re.fullmatch(r"(?:remove|delete|drop|cut) (?:the )?next(?: song| track)?", body)
    if m:
        return mk("remove")
    m = re.fullmatch(r"(?:move|bump) (.+?) up(?: (?:in )?(?:the )?queue)?", body)
    if m:
        return mk("move_up", m[1])
    m = re.fullmatch(r"(?:remove|delete|drop|cut) (.+?)(?: from (?:the )?queue)?", body)
    if m:
        return mk("remove", m[1])
    m = re.fullmatch(r"(play|put on|shuffle|queue(?: up)?|add|enqueue) (.+)", body)
    if m:
        verb, query = m[1], m[2]
        action = "play" if verb in ("play", "put on", "shuffle") else "add"
        nxt = r"(?: to (?:play|go|be played))? (?:next|after this(?: one| song)?)$"
        if re.search(nxt, query):
            query, action = re.sub(nxt, "", query), "next"
        query = re.sub(r" to (?:the )?(?:queue|end(?: of the queue)?)$", "", query)
        query, hint = _media_hint(query)
        intent = mk(action, query, hint)
        intent.shuffle = verb == "shuffle"
        return intent
    return None


_HEAT = r"heat|heater|heating|furnace"
_COOL = r"ac|a/c|air|air conditioning|air conditioner|cooling"
_CLIMATE = rf"thermostat|temperature|temp|hvac|{_HEAT}|{_COOL}"
_DEG = r"(?: ?degrees| ?°f?| ?f)"


def _climate(text: str) -> Intent | None:
    def mk(action: str, target: str = "thermostat", value: int | None = None) -> Intent:
        return Intent("home", action, target, value=value)

    m = re.fullmatch(rf"(?:set |turn |put |change |bump |crank )?(?:the )?(?P<t>{_CLIMATE})(?: up| down)?"
                     rf" (?:to|at) (?P<v>\d{{2}}){_DEG}?", text)
    if m:
        return mk("temperature", m["t"], int(m["v"]))
    m = (re.fullmatch(rf"(?:make it|set it to|set it at|put it at|keep it at|set it|make it) (?P<v>\d{{2}}){_DEG}"
                      rf"(?: in here| inside)?", text)
         or re.fullmatch(rf"(?P<v>\d{{2}}){_DEG}", text))
    if m:
        return mk("temperature", value=int(m["v"]))
    m = re.fullmatch(r"(?:make it |a (?:little|bit|tad|touch) |slightly |(?P<n>\d) degrees? )?"
                     r"(?P<dir>warmer|hotter|cooler|colder)(?: in here| inside)?(?: please)?", text)
    if m:
        return mk("warmer" if m["dir"] in ("warmer", "hotter") else "cooler", value=int(m["n"] or 1))
    m = (re.fullmatch(rf"(?:turn|bump|crank|kick|put) (?P<dir>up|down) (?:the )?(?P<t>{_CLIMATE})(?: (?P<n>\d) degrees?)?", text)
         or re.fullmatch(rf"(?:turn|bump|crank|kick|put) (?:the )?(?P<t>{_CLIMATE}) (?P<dir>up|down)(?: (?P<n>\d) degrees?)?", text))
    if m:
        up = m["dir"] == "up"
        if re.fullmatch(_COOL, m["t"]):
            up = not up
        return mk("warmer" if up else "cooler", m["t"], int(m["n"] or 1))
    if re.fullmatch(rf"(?:what'?s|what is) (?:the )?(?:{_CLIMATE})(?: set)?(?: at| to| set to| on)?(?: in here| inside)?"
                    r"|how (?:warm|cold|hot) is it(?: in here| inside)?|(?:what'?s|what is) it (?:at|set to) in here", text):
        return mk("status")
    return None


_LIGHT_WORD = r"\b(?:lights?|lamps?|strip|brightness|dim|dimmer|brighter|brighten|darker)\b"
_BRIGHTNESS_OF = r"(?:the )?brightness(?: (?:of|in|for|on))?"
_STEP = r"(?: by (?P<by>\d{1,2})(?: ?%| percent)?)?"
_ADJUST = r"(?: a (?:little|bit|touch|notch|tad)(?: more)?| a little bit| some| slightly| more| further)?"


def _light(text: str) -> Intent | None:
    def mk(action: str, target: str, value: int | None = None) -> Intent:
        target = re.sub(rf"^{_BRIGHTNESS_OF} |(?:'s)? brightness$", "", target.strip()).strip()
        return Intent("home", action, "" if target in ("it", "the", "brightness", "the brightness") else target,
                      value=value)

    m = re.fullmatch(r"(?:(?:set|turn|put|dim|bring|change|make|adjust|raise|lower) )?(?P<t>.+?)"
                     r"(?: (?:up|down))?(?: (?:to|at))? (?P<n>\d{1,3}|half|full)(?P<pct> ?%| percent)?"
                     r"(?: brightness)?", text)
    if (m and (m["pct"] or re.search(_LIGHT_WORD, text)) and not re.search(r"\bby$", m["t"])
            and not re.match(r"(?:on|off)\b", m["t"]) and len(m["t"].split()) <= 8):
        n = {"half": 50, "full": 100}.get(m["n"]) or min(100, int(m["n"]))
        return mk("brightness", m["t"], n)

    if not re.search(_LIGHT_WORD, text) and not re.search(r"\btoo (?:bright|dark)\b", text):
        return None
    down, up = r"(?:down|lower)", r"(?:up|higher)"
    for action, verb, dir_, adj in (("dimmer", r"(?:turn|bring|put|knock)", down, r"(?:dimmer|darker|less bright)"),
                                    ("brighter", r"(?:turn|bring|put|crank)", up, r"(?:brighter|lighter)")):
        lower = "lower" if action == "dimmer" else "raise"
        word = "dim" if action == "dimmer" else r"brighten(?: up)?"
        pats = [
            rf"{word} (?P<t>.+?)(?: (?:down|up))?{_STEP}{_ADJUST}",
            rf"{verb} (?P<t>.+?) {dir_}{_STEP}{_ADJUST}",
            rf"{verb} {dir_} (?P<t>.+?){_STEP}{_ADJUST}",
            rf"{lower} (?P<t>.+?){_STEP}{_ADJUST}",
            rf"(?:make )?(?P<t>.+?) (?:a (?:little|bit) )?{adj}{_STEP}{_ADJUST}",
            rf"(?:make (?:it|things) )?(?:a (?:little|bit) )?{adj}(?: in (?P<t>.+?))?{_STEP}{_ADJUST}",
            rf"(?P<t>.+?) brightness {dir_}{_STEP}{_ADJUST}",
            rf"brightness {dir_}(?: (?:in|on|for) (?P<t>.+?))?{_STEP}{_ADJUST}",
        ]
        if action == "dimmer":
            pats.append(r"(?:it'?s |its )?(?:a (?:little|bit) )?too bright(?: in (?P<t>.+?))?(?: in here)?")
        else:
            pats.append(r"(?:it'?s |its )?(?:a (?:little|bit) )?too dark(?: in (?P<t>.+?))?(?: in here)?")
        for pat in pats:
            m = re.fullmatch(pat, text)
            if m:
                t = m.groupdict().get("t") or ""
                if t in ("here", "in here"):
                    t = ""
                by = m.groupdict().get("by")
                return mk(action, t, int(by) if by else None)
    return None


def _home(text: str) -> Intent | None:
    def mk(action: str, target: str = "", value: int | None = None) -> Intent:
        return Intent("home", action, target.strip(), value=value)

    climate = _climate(text)
    if climate is not None:
        return climate

    if re.fullmatch(r"(?:what'?s|what is|which lights are|are any lights|anything) on", text):
        return mk("status")
    m = (re.fullmatch(r"(?:did|have) (?:i|we|you|someone|anyone|somebody) (?:leave|left) (.+?) on", text)
         or re.fullmatch(r"(?:is|are) (.+?) (?:still )?(?:on|off|running)", text))
    if m:
        return mk("status", m[1])
    light = _light(text)
    if light is not None:
        return light
    m = (re.fullmatch(r"(?:turn|switch|shut) (on|off) (.+)", text)
         or re.fullmatch(r"(?:turn|switch|shut) (.+?) (on|off)", text))
    if m:
        state, target = (m[1], m[2]) if m[1] in ("on", "off") else (m[2], m[1])
        return mk(state, target)
    m = re.fullmatch(r"(.+?) (on|off)", text)
    if m and len(m[1].split()) <= 4 and not re.search(r"\b(?:i|we|you|it|left|forgot|still)\b", m[1]):
        return mk(m[2], m[1])
    m = re.fullmatch(r"feed (.+)", text)
    if m:
        return mk("feed", m[1])
    m = re.fullmatch(r"dock (.+)|send (.+?) (?:home|back|to (?:the )?(?:dock|base))", text)
    if m:
        return mk("dock", m[1] or m[2])
    m = re.fullmatch(r"(?:start|run|clean with) (.+)|(?:clean|cycle) (?:the )?(litter.*)", text)
    if m:
        return mk("start", m[1] or m[2])
    m = re.fullmatch(r"stop (.+)", text)
    if m:
        return mk("stop", m[1])
    return None


def parse_grammar(text: str, music_rooms: list[str]) -> Intent | None:
    t = normalize(text)
    if t in ("help", "commands", "?", "what can you do"):
        return Intent("help")
    return _music(t, music_rooms, _says_also(text)) or _home(t)


_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["home", "music", "unknown"]},
        "action": {"type": "string", "enum": [*HOME_ACTIONS, *_LLM_MUSIC_ACTIONS, ""]},
        "target": {"type": "string"},
        "media_type": {"type": "string", "enum": list(MEDIA_TYPES)},
        "player": {"type": "string"},
        "value": {"type": ["integer", "null"]},
    },
    "required": ["kind", "action", "target", "media_type", "player", "value"],
}

_SYSTEM = """You turn one chat message into a JSON command for a home assistant bot. Output only the JSON.

kind "home" controls devices. Actions:
- on, off: lights or plugs ("I forgot the lights" means off)
- brightness: set a light to value percent, only when the message gives a level ("40%", "half")
- dimmer, brighter: change a light's brightness from where it is now ("turn the brightness down" = dimmer); value = the step in percent if one is given, else null
- start, dock, stop: robot vacuum or litter box (dock = send the vacuum home)
- feed: a pet feeder
- status: what is on, a device's state, or "did I leave X on?" (a question, not a command); also "how warm is it in here"
- temperature: set the thermostat to value degrees (target "heat" or "ac" if the message says which, else "thermostat")
- warmer, cooler: change the thermostat by value degrees (default 1); "I'm cold" = warmer, "it's hot in here" = cooler; target "thermostat"
For the heat or AC, on/off use target "heat" or "ac"; "turn off the thermostat" is off with target "thermostat".
target is the device or room words copied from the message (like "roomba" or "bedroom"), or "" only for all lights.

kind "music" controls Music Assistant. Actions:
- play: play now ("shuffle X" is play too)
- next: play right after the current song ("after this", "up next")
- add: add to the end of the queue
- skip (also: disliking the current song), previous (go back a song), pause, resume
- shuffle_on, shuffle_off: the queue's shuffle setting
- now: what's playing, or what the current song is called
- queue: show the queue
- remove: remove a queued song (target = its title; "" = the next song)
- move_up: play a queued song next
- volume: set to value (0-100); value null for a question about the volume ("what is the volume?"); louder, quieter ("too loud" = quieter)
- radio_on, radio_off: background radio
- transfer: move what's playing (and its queue) to another room, so it stops where it was; player = the room it moves TO, target = the room it moves from if named, else ""
- join: also play what's playing in another room, keeping it playing where it is ("extend it to", "add the bedroom", "in the kitchen too", "group"); player = the room to add, target = the room already playing if named, else ""
- unjoin: take one room's speaker out of the group; player = that room
target is the song, artist, album or playlist to search for, copied from the message with words like "some" or "the song" removed. Put "title by artist" when both are given. media_type is the kind of thing named, or "" if unclear. player is the room named for music, or "".

Use kind "unknown" with action "" for anything else, including questions you can't map to these actions.
Known devices: {devices}
Known music rooms: {rooms}"""


def parse_llm(cfg: OllamaConfig, model: str, text: str, devices: list[str], rooms: list[str],
              timeout: float = 90) -> Intent:
    resp = requests.post(f"{cfg.url}/api/chat", timeout=timeout, headers=auth_headers(cfg), json={
        "model": model, "stream": False, "think": False, "format": _SCHEMA,
        "options": {"temperature": 0},
        "messages": [
            {"role": "system", "content": _SYSTEM.format(devices=", ".join(devices) or "none",
                                                          rooms=", ".join(rooms) or "none")},
            {"role": "user", "content": text.strip()},
        ],
    })
    resp.raise_for_status()
    raw = json.loads(resp.json()["message"]["content"])
    intent = Intent(kind=raw.get("kind", "unknown"), action=raw.get("action", ""),
                    target=str(raw.get("target") or "").strip().lower(),
                    media_type=raw.get("media_type", "") if raw.get("media_type") in MEDIA_TYPES else "",
                    player=str(raw.get("player") or "").strip().lower(),
                    value=raw.get("value") if isinstance(raw.get("value"), int) else None, source="llm")
    if intent.value == 0 and "0" not in text:
        intent.value = None
    if intent.kind == "music" and intent.action == "volume" and intent.value is None:
        nums = re.findall(r"\b(\d{1,3})\b", text)
        if len(nums) == 1:
            intent.value = min(100, int(nums[0]))
    valid = HOME_ACTIONS if intent.kind == "home" else _LLM_MUSIC_ACTIONS if intent.kind == "music" else ()
    if intent.action not in valid:
        logger.info("model returned an unusable intent: %s", raw)
        return Intent("unknown", source="llm")
    if intent.player and intent.player not in rooms:
        intent.player = ""
    return intent
