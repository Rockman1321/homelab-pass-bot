"""Music Assistant over its HTTP API with a non-admin token: search, play, queue, volume and speaker groups from chat."""
from __future__ import annotations

import logging
import random
import re
from datetime import datetime
from typing import Callable

import requests

from .collectors.ha import HomeAssistant
from .commands import Intent
from .config import MusicConfig
from .models import Actor

logger = logging.getLogger(__name__)

_SEARCH_TYPES = ["track", "artist", "album", "playlist"]
_OPTION = {"play": "play", "next": "next", "add": "add"}


class MusicAssistant:
    def __init__(self, cfg: MusicConfig, timeout: float = 20):
        self.cfg = cfg
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {cfg.token}"})

    def call(self, command: str, **args):
        resp = self.session.post(f"{self.cfg.url}/api", json={"command": command, "args": args},
                                 timeout=self.timeout)
        resp.raise_for_status()
        return resp.json() if resp.content else None


def default_room(cfg: MusicConfig, now: datetime, tv_on: bool) -> str:
    start, end = cfg.work_hours
    if now.weekday() < 5 and start <= now.time() < end:
        return cfg.work_room
    return cfg.tv_room if tv_on and cfg.tv_room else cfg.other_room


def _n(s: str) -> str:
    s = re.sub(r"\s*[(\[].*?[)\]]", "", s.lower().replace("’", "'"))
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s']", " ", s)).strip()


def label(item: dict) -> str:
    artists = [a.get("name", "") for a in item.get("artists") or [] if a.get("name")]
    kind = item.get("media_type", "")
    base = f"*{item.get('name', '?')}*"
    if artists and kind in ("track", "album"):
        base += f" ({', '.join(artists[:2])})"
    return base if kind in ("track", "") else f"{base} [{kind}]"


def pick(query: str, media_type: str, results: dict) -> tuple[dict | None, list[dict]]:
    title, _, artist = query.partition(" by ")
    t, a = _n(title), _n(artist)
    order = [f"{media_type}s"] if media_type else []
    order += [k for k in ("tracks", "artists", "albums", "playlists") if k not in order]
    scored = []
    for key in order:
        for it in results.get(key) or []:
            name = _n(it.get("name", ""))
            score = 3 if name == t else 1 if t and t in name else 0
            artists = [_n(x.get("name", "")) for x in it.get("artists") or []]
            if a:
                score += 2 if any(a in x or x in a for x in artists if x) else -1
            if media_type and it.get("media_type") == media_type:
                score += 1
            elif not media_type and it.get("media_type") == "artist" and name == t:
                score += 1
            if str(it.get("uri", "")).startswith("library://"):
                score += 1
            if it.get("version"):
                score -= 0.5
            if score > 0:
                scored.append((score, it))
    scored.sort(key=lambda p: -p[0])
    seen, cands = set(), []
    for score, it in scored:
        key = (it.get("media_type"), _n(it.get("name", "")),
               _n((it.get("artists") or [{}])[0].get("name", "")) if it.get("artists") else "")
        if key not in seen:
            seen.add(key)
            cands.append((score, it))
    if not cands:
        return None, []
    top, top_item = cands[0]
    if top >= 3:
        rest = [(sc, it) for sc, it in cands[1:] if top - sc < 0.5]
        if all(it.get("media_type") == top_item.get("media_type") for _, it in rest):
            return top_item, []
    return None, [it for _, it in cands[:3]]


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _playing(player: dict) -> bool:
    return (player.get("playback_state") or player.get("state")) == "playing"


def _queue_label(qi: dict) -> str:
    media = qi.get("media_item") or {}
    return label(media) if media.get("name") else f"*{qi.get('name', '?')}*"


class Music:
    def __init__(self, cfg: MusicConfig, ma: MusicAssistant, ha: HomeAssistant, actor: Actor):
        self.cfg = cfg
        self.ma = ma
        self.ha = ha
        self.actor = actor

    def rooms(self) -> list[str]:
        return list(self.cfg.players)


    def _players(self, everything: list[dict] | None = None) -> dict[str, dict]:
        by_name = {}
        for p in self.ma.call("players/all") if everything is None else everything:
            for name in (p.get("display_name"), p.get("name")):
                if name:
                    by_name[name.lower()] = p
        return {room: by_name[name.lower()] for room, name in self.cfg.players.items() if name.lower() in by_name}

    def _tv_on(self) -> bool:
        if not self.cfg.tv_entity:
            return False
        try:
            st = self.ha.state(self.cfg.tv_entity)
        except Exception as exc:
            logger.warning("TV state check failed: %s", exc)
            return False
        return bool(st) and st["state"] not in ("off", "unavailable", "unknown", "standby")

    def _player(self, intent: Intent, now: datetime, *, active_first: bool) -> tuple[str, dict]:
        players = self._players()
        if intent.player:
            if intent.player not in players:
                raise LookupError(f"Music Assistant doesn't have a player for “{intent.player}” right now.")
            return intent.player, players[intent.player]
        if active_first:
            playing = [(r, p) for r, p in players.items() if _playing(p) and not p.get("synced_to")]
            if len(playing) == 1:
                return playing[0]
        room = default_room(self.cfg, now, self._tv_on())
        if room not in players:
            raise LookupError(f"The default player ({room}) isn't available in Music Assistant.")
        return room, players[room]

    def resolve_room(self, intent: Intent, now: datetime) -> str:
        return self._player(intent, now, active_first=intent.action != "play")[0]

    def _queue(self, player: dict) -> dict:
        return self.ma.call("player_queues/get_active_queue", player_id=player["player_id"])

    def _upcoming(self, queue: dict, limit: int = 100) -> list[dict]:
        ci = queue.get("current_index")
        return self.ma.call("player_queues/items", queue_id=queue["queue_id"], limit=limit,
                            offset=0 if ci is None else ci + 1) or []

    def _do(self, desc: str, command: str, **args) -> None:
        self.actor.run(f"MA {command} {desc}", lambda: self.ma.call(command, **args))

    def _search(self, target: str) -> dict:
        def search(q: str) -> dict:
            return self.ma.call("music/search", search_query=q, media_types=_SEARCH_TYPES, limit=5) or {}
        results = search(target)
        title, sep, _ = target.partition(" by ")
        if not (sep and title.strip()):
            return results
        merged = {}
        for key, items in [*results.items(), *search(title.strip()).items()]:
            if not isinstance(items, list):
                continue
            have = merged.setdefault(key, [])
            uris = {it.get("uri") for it in have}
            have.extend(it for it in items if it.get("uri") not in uris)
        return merged

    def _room_name(self, room: str) -> str:
        return self.cfg.players.get(room, room.title())


    def handle(self, intent: Intent, now: datetime) -> tuple[str, list[dict]]:
        a = intent.action
        if a in ("play", "next", "add"):
            if not intent.target:
                return "Play what?", []
            room, _ = self._player(intent, now, active_first=a != "play")
            results = self._search(intent.target)
            best, cands = pick(intent.target, intent.media_type, results)
            logger.info("music search %r: %s", intent.target,
                        f"picked {best.get('uri')}" if best else f"{len(cands)} candidates")
            if best:
                return self.enqueue(best, a, room, now, shuffle=intent.shuffle), []
            if not cands:
                return f"Nothing in Music Assistant matches “{intent.target}”.", []
            lines = "\n".join(f"{i}. {label(c)}" for i, c in enumerate(cands, 1))
            return f"Which one?\n{lines}\nReply 1-{len(cands)}.", cands
        if a == "transfer":
            return self._transfer(intent), []
        if a == "join":
            return self._join(intent), []
        if a == "unjoin":
            return self._unjoin(intent), []
        if a == "radio_on":
            return self._radio_on(now), []
        if a == "radio_off":
            room = self.cfg.radio_room
            q = self._queue(self._players()[room])
            self._do(room, "player_queues/pause", queue_id=q["queue_id"])
            return self._out(f"Background radio off in the {self._room_name(room)}."), []

        room, player = self._player(intent, now, active_first=True)
        name = self._room_name(room)
        if a == "pause" and intent.player and player.get("synced_to"):
            return self._unjoin(intent), []
        if a in ("volume", "louder", "quieter"):
            if a == "volume" and intent.value is None:
                return f"{name} volume is {int(player.get('volume_level') or 0)}%.", []
            if a == "volume":
                level = max(0, min(100, intent.value))
            else:
                cur = int(player.get("volume_level") or 0)
                step = 3 if cur < 10 else 5 if cur < 30 else 10
                level = min(100, cur + step) if a == "louder" else max(1, cur - step)
            self._do(f"{room} {level}", "players/cmd/volume_set", player_id=player["player_id"], volume_level=level)
            return self._out(f"{name} volume {level}%."), []
        q = self._queue(player)
        if not q:
            return f"Nothing is queued on {name}.", []
        current = q.get("current_item")
        if not current and not q.get("items"):
            if a == "resume":
                return self._resume_elsewhere(room, q), []
            if a == "pause":
                return f"Nothing is playing on {name}.", []
        if a == "previous":
            self._do(room, "player_queues/previous", queue_id=q["queue_id"])
            return self._out(f"Went back a song on {name}."), []
        if a in ("shuffle_on", "shuffle_off"):
            on = a == "shuffle_on"
            self._do(f"{room} {on}", "player_queues/shuffle", queue_id=q["queue_id"], shuffle_enabled=on)
            return self._out(f"Shuffle {'on' if on else 'off'} for {name}."), []
        if a == "skip":
            self._do(room, "player_queues/next", queue_id=q["queue_id"])
            return self._out(f"Skipped{f' {_queue_label(current)}' if current else ''} on {name}."), []
        if a == "pause":
            self._do(room, "player_queues/pause", queue_id=q["queue_id"])
            return self._out(f"Paused {name}."), []
        if a == "resume":
            self._do(room, "player_queues/play", queue_id=q["queue_id"])
            return self._out(f"Resumed {name}."), []
        if a == "now":
            if not current:
                return f"Nothing is playing on {name}.", []
            verb = "Now playing" if q.get("state") == "playing" else "Paused"
            return f"{verb} on {name}: {_queue_label(current)}.", []
        upcoming = self._upcoming(q)
        if a == "queue":
            head = f"On {name}: {_queue_label(current)}" if current else f"{name} queue"
            if not upcoming:
                return f"{head}. Nothing queued after it.", []
            more = f"\n…and {len(upcoming) - 5} more" if len(upcoming) > 5 else ""
            return head + "\nUp next:\n" + "\n".join(
                f"{i}. {_queue_label(x)}" for i, x in enumerate(upcoming[:5], 1)) + more, []
        if a in ("remove", "move_up"):
            if not upcoming:
                return f"Nothing is queued after the current song on {name}.", []
            if intent.target:
                hits = [x for x in upcoming if _n(intent.target) in _n(_queue_label(x))]
                if not hits:
                    return f"“{intent.target}” isn't in the upcoming queue on {name}.", []
                item = hits[0]
            elif a == "remove":
                item = upcoming[0]
            else:
                return "Move which song up?", []
            if a == "remove":
                self._do(f"{room} {item['queue_item_id']}", "player_queues/delete_item",
                         queue_id=q["queue_id"], item_id_or_index=item["queue_item_id"])
                return self._out(f"Removed {_queue_label(item)} from {name}."), []
            self._do(f"{room} {item['queue_item_id']}", "player_queues/move_item",
                     queue_id=q["queue_id"], queue_item_id=item["queue_item_id"], pos_shift=0)
            return self._out(f"Moved {_queue_label(item)} to next up on {name}."), []
        return "I can't do that with music yet.", []

    def _transfer(self, intent: Intent) -> str:
        target = intent.player
        if not target:
            return "Move the music to which room?"
        players = self._players()
        if target not in players:
            raise LookupError(f"Music Assistant doesn't have a player for “{target}” right now.")
        if intent.target:
            if intent.target not in players:
                raise LookupError(f"Music Assistant doesn't have a player for “{intent.target}” right now.")
            source = intent.target
        else:
            pool = self._live_rooms(players, exclude=target)
            if not pool:
                tq = self._queue(players[target])
                if tq and tq.get("state") == "playing":
                    return f"It's already playing on {self._room_name(target)}."
                return "Nothing is playing to move."
            if len(pool) > 1:
                names = ", ".join(self._room_name(r) for r in pool)
                return (f"Music is on {names}. Which one? "
                        f"Say “move the music from the {pool[0]} to the {target}”.")
            source = pool[0]
        if source == target:
            return f"It's already on {self._room_name(target)}."
        sq, tq = self._queue(players[source]), self._queue(players[target])
        if not (sq and sq.get("current_item")):
            return f"Nothing is queued on {self._room_name(source)}."
        self._do(f"{source} -> {target}", "player_queues/transfer",
                 source_queue_id=sq["queue_id"], target_queue_id=tq["queue_id"])
        return self._out(f"Moved the music from {self._room_name(source)} to {self._room_name(target)}: "
                         f"{_queue_label(sq['current_item'])}.")

    def _resume_elsewhere(self, room: str, q: dict) -> str:
        name = self._room_name(room)
        players = self._players()
        pool = self._live_rooms(players, exclude=room)
        if not pool:
            return f"Nothing is queued on {name}."
        if len(pool) > 1:
            names = ", ".join(self._room_name(r) for r in pool)
            return (f"Nothing is queued on {name}; music is on {names}. "
                    f"Say “move the music from the {pool[0]} to the {room}”.")
        source = pool[0]
        sq = self._queue(players[source])
        self._do(f"{source} -> {room}", "player_queues/transfer",
                 source_queue_id=sq["queue_id"], target_queue_id=q["queue_id"], auto_play=True)
        return self._out(f"The music was on {self._room_name(source)}; moved it to {name} and resumed: "
                         f"{_queue_label(sq['current_item'])}.")

    def _live_rooms(self, players: dict[str, dict], exclude: str) -> list[str]:
        queues: dict[str, dict] = {}
        for r, p in players.items():
            if r == exclude or p.get("synced_to"):
                continue
            q = self._queue(p)
            if q and q.get("current_item") and all(q["queue_id"] != x["queue_id"] for x in queues.values()):
                queues[r] = q
        return [r for r, q in queues.items() if q.get("state") == "playing"] or list(queues)

    def _namer(self, everything: list[dict], players: dict[str, dict]) -> Callable[[str], str]:
        rooms_by_id = {pl["player_id"]: r for r, pl in players.items()}
        by_id = {pl["player_id"]: pl for pl in everything if pl.get("player_id")}

        def pname(pid: str) -> str:
            if pid in rooms_by_id:
                return self._room_name(rooms_by_id[pid])
            pl = by_id.get(pid) or {}
            return pl.get("display_name") or pl.get("name") or pid
        return pname

    def _join(self, intent: Intent) -> str:
        target = intent.player
        if not target:
            return "Add which room to the music?"
        everything = self.ma.call("players/all") or []
        players = self._players(everything)
        if target not in players:
            raise LookupError(f"Music Assistant doesn't have a player for “{target}” right now.")
        tp, tname = players[target], self._room_name(target)
        source = intent.target if intent.target in players else ""
        if source == target:
            return f"It's already on {tname}."
        if not source:
            pool = self._live_rooms(players, exclude=target)
            if not pool:
                if _playing(tp):
                    return f"Music is only playing on {tname}. Name the room to add, like “add the {target} too”."
                return f"Nothing is playing to add {tname} to. Say “play <something> in the {target}” to start it there."
            if len(pool) > 1:
                names = ", ".join(self._room_name(r) for r in pool)
                return f"Music is on {names}. Which one? Say “add the {target} to the {pool[0]}”."
            source = pool[0]

        pname = self._namer(everything, players)
        by_id = {pl["player_id"]: pl for pl in everything if pl.get("player_id")}

        sp = players[source]
        leader = by_id.get(sp.get("synced_to") or "") or sp
        lid, tid = leader["player_id"], tp["player_id"]
        members = [m for m in leader.get("group_members") or [] if m != lid]
        if tid == lid or tid in members:
            return f"{tname} is already playing with {pname(lid if tid != lid else members[0])}."
        move = f"Say “move the music to the {target}” to move it there instead."
        if "set_members" not in (leader.get("supported_features") or ["set_members"]):
            return f"{pname(lid)} can't be grouped with other speakers in Music Assistant. {move}"
        can = leader.get("can_group_with") or []
        if can and tid not in can and tp.get("provider") not in can:
            return (f"Music Assistant can't group {tname} with {pname(lid)} "
                    f"(they're different kinds of speakers). {move}")
        q = self._queue(leader)
        self._do(f"{target} -> group {pname(lid)}", "players/cmd/set_members",
                 target_player=lid, player_ids_to_add=[tid])
        now_on = " + ".join(pname(x) for x in [lid, *members, tid])
        song = f": {_queue_label(q['current_item'])}" if q and q.get("current_item") else ""
        return self._out(f"Added {tname} to the music on {pname(lid)}{song}. Playing on {now_on}.")

    def _unjoin(self, intent: Intent) -> str:
        room = intent.player
        if not room:
            return "Take which room out of the group?"
        everything = self.ma.call("players/all") or []
        players = self._players(everything)
        if room not in players:
            raise LookupError(f"Music Assistant doesn't have a player for “{room}” right now.")
        p, name = players[room], self._room_name(room)
        pname = self._namer(everything, players)
        rooms_by_id = {pl["player_id"]: r for r, pl in players.items()}

        if p.get("synced_to"):
            self._do(room, "players/cmd/ungroup", player_id=p["player_id"])
            return self._out(f"Took {name} out of the group. The music keeps playing on {pname(p['synced_to'])}.")
        others = [m for m in p.get("group_members") or [] if m != p["player_id"]]
        if others:
            first = rooms_by_id.get(others[0], "")
            hint = f" or “move the music to the {first}”" if first else ""
            return (f"{name} is leading the group ({', '.join(pname(m) for m in others)} play along), so taking it "
                    f"out would stop the music everywhere. Say “pause” to stop it all{hint}.")
        return f"{name} isn't grouped with another speaker."

    def clear_prompt(self, intent: Intent, now: datetime) -> tuple[str, Callable[[], str] | None]:
        room, player = self._player(intent, now, active_first=True)
        name = self._room_name(room)
        q = self._queue(player)
        n = (q or {}).get("items") or 0
        if not n:
            return f"The {name} queue is already empty.", None

        def run() -> str:
            self._do(room, "player_queues/clear", queue_id=q["queue_id"])
            return self._out(f"Cleared the {name} queue.")
        return f"Clear the {name} queue ({n} song{'s' if n != 1 else ''})? Reply yes.", run

    def enqueue(self, item: dict, action: str, room: str, now: datetime, *, shuffle: bool = False) -> str:
        players = self._players()
        if room not in players:
            return f"The {room} player isn't available in Music Assistant."
        q = self._queue(players[room])
        name = self._room_name(room)
        extra = {"shuffle": True} if shuffle and action == "play" else {}
        self._do(f"{room} {action} {item.get('uri')}{' shuffled' if extra else ''}", "player_queues/play_media",
                 queue_id=q["queue_id"], media=[item["uri"]], option=_OPTION[action], **extra)
        if action == "play":
            return self._out(f"{'Shuffling' if extra else 'Playing'} {label(item)} on {name}.")
        if action == "next":
            return self._out(f"{label(item)} plays next on {name}.")
        if self.actor.dry_run:
            return self._out(f"Added {label(item)} to the end of the {name} queue.")
        after = self._queue(players[room])
        ci = after.get("current_index")
        pos = (after.get("items") or 0) - (ci + 1 if ci is not None else 0)
        return f"Added {label(item)} to {name}, {_ordinal(pos)} up." if pos > 0 else f"Added {label(item)} to {name}."

    def _radio_on(self, now: datetime) -> str:
        room = self.cfg.radio_room
        if not self.cfg.radio_seeds:
            return "Background radio has no seed playlists configured (music.radio_seeds)."
        players = self._players()
        if room not in players:
            return f"The {room} player isn't available in Music Assistant."
        player = players[room]
        q = self._queue(player)
        seed = random.choice(self.cfg.radio_seeds)
        self._do(f"{room} {self.cfg.radio_volume}", "players/cmd/volume_set",
                 player_id=player["player_id"], volume_level=self.cfg.radio_volume)
        self._do(f"{room} radio {seed}", "player_queues/play_media", queue_id=q["queue_id"],
                 media=[seed], option="replace", radio_mode=True, shuffle=True)
        return self._out(f"Background radio on in the {self._room_name(room)} at {self.cfg.radio_volume}%. "
                         "Say “radio off” to stop.")

    def _out(self, text: str) -> str:
        return f"[dry run] {text}" if self.actor.dry_run else text
