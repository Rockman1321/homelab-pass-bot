'Chat control: one Matrix message in, one reply out. Confirm-first actions and "which one?" picks wait here for the next message.'
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from . import commands
from .collectors.ha import HomeAssistant
from .commands import Intent
from .config import Config
from .db import Store
from .home import Home
from .bills import Bills
from .mailsort import MailSort
from .models import Actor
from .music import Music, MusicAssistant
from .events import Events
from .todos import Todos

logger = logging.getLogger(__name__)

PENDING_FOR = timedelta(minutes=5)
_YES = {"yes", "y", "yep", "yeah", "ok", "okay", "do it", "confirm", "sure"}
_NO = {"no", "n", "nope", "cancel", "never mind", "nevermind", "stop"}

HELP = """**What I can do**
- Lights: "lights off", "office lights on", "living room 40%", "dim the office lights", "bedroom brighter", "too bright in here", "what's on?"
- Robots: "start the roomba", "send the roomba home", "clean the litter box"
- Feeders (I'll ask first): "feed the cat"
- Thermostat: "heat on", "AC off", "set the heat to 70", "warmer", "2 degrees cooler", "what's the thermostat at?"
- Music: "play Mr. Brightside", "add some Taylor Swift", "play X next", "skip", "pause", "what's playing", "queue", "remove the next song", "move X up", "volume 30", "louder", "radio on" / "radio off", "move the music to the living room"
- Speakers: "add the bedroom" or "play it in the bedroom too" (keeps playing where it is), "take the bedroom out of the group"

- Add a to-do: "add a reminder to clean the cat box today", "remind me to call the plumber tomorrow at 10", "add milk to my to-do list"
- Calendar: "set up an oil change at the garage Tuesday at 2", "we're going out to dinner Friday at 7", "put the dentist on my calendar for 11/12 at 9"; “move the oil change to 3”, “cancel the oil change”, “skip game night nov 26” (just that one)
- Out-of-town events: “staying over” / “day trip” / “not sure” (a to-do to decide); later “hotels for the concert” or “day trip for the concert”
- To-dos: "I finished my picks", "paid the sitter", "check off laundry"; "done" right after a ⏰ reminder; "undo"
- Contacts: "what's Sam's address?", "Chris's number", "mom's email", "when is Pat's birthday", "how old is Jamie", "look up the dentist"
- Timers: "remind me to move the laundry in an hour" pings on time; then "done", "again", "another 30 minutes", "snooze 10", "reset the laundry timer"; or all at once: "laundry's moved, remind me again in an hour"
- Mail: "sort my mail", then "file 1 3", "file 2 as orders", "keep 4", "unsubscribe 1"; "mail rules", "stop filing example.com"
- Mail by name: "file example.com to apartment", "route paypal.com "pay in 4" to bills in bills@", "stop routing paypal.com"
- Bills: "bills" (unpaid, paid, not sure), "paid the electric company", "the electric company is on autopay", "ignore Chase bills", "payment schedules" (regular payments and what's expected next)
- Questions: "what time is the game tonight?", "when's the next home game?", "what's on this weekend?", "is Jamie busy Friday night?"; then "where is it?", "and tomorrow?", "how long to get there?", "remind me an hour before"
- What needs you: "what needs me?" (one ranked list), then "done 3" for a line; "card for Jamie" / "gift for Mom" after a 🎁 heads-up, "got it"; "follow up with Chris" / "drop Chris" for mail waiting on a reply

Several at once: "pause the music and turn off the office lights", or one per line.
Add "in the office" or "in the living room" to pick a speaker; otherwise it's the office on weekdays 8-5 and the living room the rest of the time."""

def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[?!.]+$", "", text.strip().lower()))


FALLBACK = ("I can't understand that right now (the local model isn't answering). "
            "Plain commands still work: “lights off”, “office lights on”, “skip”, "
            "“pause”, “what's playing”, “play <song>”. Say “help” for more.")
UNKNOWN = "I didn't catch that. Say “help” for what I can do."


@dataclass
class Pending:
    kind: str
    expires: datetime
    run: Callable[[int], str]
    count: int = 0
    words: dict[str, int] = field(default_factory=dict)
    other: Callable[[str, datetime], str | None] | None = None


class Handler:
    def __init__(self, config: Config, store: Store, *, dry_run: bool = False):
        self.config = config
        self.store = store
        self.actor = Actor(dry_run)
        devices = config.control.devices
        self.ha = HomeAssistant(config.home_assistant, config.tz,
                                control_entities=frozenset(d.entity for d in devices),
                                todo_write=frozenset(config.home_assistant.todo_lists))
        self.home = Home(self.ha, devices, self.actor)
        self.music = (Music(config.music, MusicAssistant(config.music), self.ha, self.actor)
                      if config.music.enabled and config.music.token else None)
        self.pending: dict[str, Pending] = {}
        self.todos = Todos(config, store, self.ha, self.actor)
        self.events = Events(config, store, self.actor, pending=self.pending, todos=self.todos, pending_type=Pending,
                             pending_for=PENDING_FOR, ha=self.ha)
        self.mail = (MailSort(config, store, self.actor)
                     if config.email.enabled and config.email.sort.enabled else None)
        self.bills = Bills(config, store, self.actor) if self.mail is not None and config.email.bills.enabled else None
        from .heads import Nudges
        from .needs import NeedsChat
        self.nudges = Nudges(config, store, self.todos, self.actor)
        from .contacts import ContactChat, addressbook_enabled
        self.contacts = (ContactChat(config) if getattr(getattr(config, "contacts", None), "enabled", False)
                         and addressbook_enabled(config) else None)
        from .ask import AskChat
        self.ask = AskChat(config, store, ha=self.ha) if getattr(getattr(config, "ask", None), "enabled", False) \
            else None
        self.needs = NeedsChat(config, store, self.todos, self.bills, self.actor, self.pending)

    def handle(self, text: str, sender: str, now: datetime) -> str:
        intent: Intent | None = None
        try:
            reply, intent = self._reply(text, sender, now)
            ok = True
        except LookupError as exc:
            reply, ok = str(exc), False
        except Exception as exc:
            logger.exception("handling %r failed", text)
            reply, ok = f"Something went wrong: {exc.__class__.__name__}. It's in the bot's log.", False
        if not self.actor.dry_run:
            self.store.log_action(sender=sender, message=text, intent=intent.as_dict() if intent else {},
                                  reply=reply, ok=ok)
        return reply

    def handle_image(self, image: bytes, sender: str, now: datetime) -> str:
        try:
            reply, ok = self.events.screenshot(image, sender, now), True
        except Exception as exc:
            logger.exception("handling a screenshot failed")
            reply, ok = f"Something went wrong reading that: {exc.__class__.__name__}.", False
        if not self.actor.dry_run:
            self.store.log_action(sender=sender, message="[screenshot]", intent={"kind": "calendar",
                                  "action": "screenshot"}, reply=reply, ok=ok)
        return reply

    def _reply(self, text: str, sender: str, now: datetime) -> tuple[str, Intent | None]:
        held = self.pending.get(sender)
        reply, intent = self._reply_inner(text, sender, now)
        if (reply in (UNKNOWN, FALLBACK) and held is not None and held.other is not None
                and now <= held.expires and sender not in self.pending):
            self.pending[sender] = held
            reply = ("I didn't understand that as a change, so the event is still waiting. Reply yes or no, "
                     "or a change like “make it 2:30”, “for 2 hours”, “for both of us”.")
        elif reply == UNKNOWN and self.ask is not None:
            from .ask import QUESTION_MISS, looks_like_question
            if looks_like_question(text):
                reply = QUESTION_MISS
        return reply, intent

    def _reply_inner(self, text: str, sender: str, now: datetime) -> tuple[str, Intent | None]:
        answer = self._answer_pending(text, sender, now)
        if answer is not None:
            return answer, None

        if self.ask is not None:
            follow = self.ask.follow_up(text, sender, now)
            if follow is not None:
                if follow[0] == "rewrite":
                    logger.info("ask follow-up rewritten to a command")
                    reply, intent = self._reply_inner(follow[1], sender, now)
                    return reply, intent
                if follow[0] == "choose":
                    self._ask_choose(sender, follow[2], now)
                return follow[1], Intent("ask", "follow_up", source="grammar")

        if self.mail is not None:
            mail = self.mail.handle_command(text, now)
            if mail is not None:
                return mail[0], Intent("mail", mail[1], source="grammar")
        if self.bills is not None:
            bill = self.bills.handle_command(text, now)
            if bill is not None:
                return bill[0], Intent("bills", bill[1], source="grammar")

        need = self.needs.handle(text, sender, now)
        if need is not None:
            return need[0], Intent("needs", need[1], source="grammar")
        nudge = self.nudges.handle(text, now)
        if nudge is not None:
            return nudge[0], Intent("nudge", nudge[1], source="grammar")

        if self.contacts is not None:
            got = self.contacts.handle(text, now)
            if got is not None:
                reply, action, cards, kind = got
                if cards:
                    from .contacts import answer
                    self.pending[sender] = Pending("choose", now + PENDING_FOR, count=len(cards),
                                                   run=lambda i: answer(cards[i - 1], kind, now.date()))
                return reply, Intent("contacts", action, source="grammar")

        timer = self.todos.timers.handle(text, now)
        if timer is not None:
            reply, action, rows = timer
            if rows:
                self.pending[sender] = Pending("choose", now + PENDING_FOR, count=len(rows),
                                               run=lambda i: self.todos.timers.reset(
                                                   rows[i - 1], rows[i - 1]["interval_min"], datetime.now(now.tzinfo)))
            return reply, Intent("todo", action, source="grammar")

        if self.ask is not None:
            got = self.ask.handle(text, sender, now)
            if got is not None:
                reply, action, choices = got
                if choices:
                    self._ask_choose(sender, choices, now)
                return reply, Intent("ask", action, source="grammar")

        event = self.events.handle(text, sender, now)
        if event is not None:
            return event[0], Intent("calendar", event[1], source="grammar")

        todo = self.todos.handle(text, now)
        if todo is not None:
            reply, choices = todo
            if choices:
                self.pending[sender] = Pending("choose", now + PENDING_FOR, count=len(choices),
                                               run=lambda i: self.todos.complete(choices[i - 1], datetime.now(now.tzinfo)))
            return reply, Intent("todo", "add" if reply.lstrip("[dry run] ").startswith("📝") else "done",
                                 source="grammar")

        rooms = self.music.rooms() if self.music else list(self.config.music.players)
        many = commands.parse_many(text, rooms)
        if many is not None:
            replies = []
            for one in many:
                logger.info("intent: %s", one.as_dict())
                try:
                    replies.append(self._run(one, sender, now))
                except LookupError as exc:
                    replies.append(str(exc))
            return "\n".join(replies), Intent("multi", target=" | ".join(f"{i.kind}:{i.action}" for i in many))
        intent = commands.parse_grammar(text, rooms)
        if intent is None:
            try:
                intent = commands.parse_llm(self.config.ollama, self.config.control.model, text,
                                            self.home.device_names(), rooms)
            except Exception as exc:
                logger.warning("model parse failed: %s", exc)
                return FALLBACK, None
        logger.info("intent: %s", intent.as_dict())
        return self._run(intent, sender, now), intent

    def _ask_choose(self, sender: str, events: list, now: datetime) -> None:
        self.pending[sender] = Pending("choose", now + PENDING_FOR, count=len(events),
                                       run=lambda i: self.ask.picked(sender, events[i - 1], datetime.now(now.tzinfo)))

    def _run(self, intent: Intent, sender: str, now: datetime) -> str:
        reply, _ = self._run_intent(intent, sender, now)
        return reply

    def _run_intent(self, intent: Intent, sender: str, now: datetime) -> tuple[str, Intent]:
        if intent.kind == "help":
            return HELP, intent
        if intent.kind == "home":
            plan, reply = self.home.plan(intent)
            if intent.action == "status":
                return self._offer_off(intent, reply, sender, now), intent
            if plan is None:
                return reply, intent
            if self.home.needs_confirm(plan):
                self.pending[sender] = Pending("confirm", now + PENDING_FOR, lambda _: self.home.execute(plan))
                return f"Should I {self.home.describe(plan)}? Reply yes to confirm.", intent
            return self.home.execute(plan), intent
        if intent.kind == "music":
            if self.music is None:
                return "Music isn't set up yet (needs MASS_TOKEN in .env and music.enabled).", intent
            if intent.action == "clear":
                reply, run = self.music.clear_prompt(intent, now)
                if run is not None:
                    self.pending[sender] = Pending("confirm", now + PENDING_FOR, lambda _: run())
                return reply, intent
            reply, choices = self.music.handle(intent, now)
            if choices:
                room = intent.player or self.music.resolve_room(intent, now)
                self.pending[sender] = Pending(
                    "choose", now + PENDING_FOR, count=len(choices),
                    run=lambda i: self.music.enqueue(choices[i - 1], intent.action, room, datetime.now(now.tzinfo),
                                                     shuffle=intent.shuffle))
            return reply, intent
        return UNKNOWN, intent

    def _offer_off(self, intent: Intent, reply: str, sender: str, now: datetime) -> str:
        off, _ = self.home.plan(Intent("home", "off", intent.target))
        if off is None or not off.steps or any(d.domain not in ("light", "switch") for d, _, _ in off.steps):
            return reply
        off.lead, off.notes = "", []
        self.pending[sender] = Pending("confirm", now + PENDING_FOR, lambda _: self.home.execute(off))
        single = len(off.steps) == 1 and not off.steps[0][0].name.endswith("s")
        return f"{reply} Want me to turn {'it' if single else 'them'} off? Reply yes."

    def _answer_pending(self, text: str, sender: str, now: datetime) -> str | None:
        p = self.pending.pop(sender, None)
        if p is None or now > p.expires:
            return None
        t = commands.normalize(text)
        if t in _NO:
            return "OK, cancelled."
        if p.kind == "confirm" and t in _YES:
            return p.run(0)
        if p.kind == "choose" and re.fullmatch(r"\d", t) and 1 <= int(t) <= p.count:
            return p.run(int(t))
        if p.kind == "choose" and t in p.words:
            return p.run(p.words[t])
        if p.other is not None:
            return p.other(text, now)
        return None
