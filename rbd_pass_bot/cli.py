"""Manual commands for setup and testing: check sources, preview or publish the brief, dry-run a chat command, mail sorting, birthday report."""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime

from . import ollama
from .collectors import collect_all
from .config import load_config
from .db import Store
from .reminders import due_pings, format_pings
from .service import preview, run_cycle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rbd_pass_bot.cli")
    parser.add_argument("command", choices=["check", "preview", "publish", "last", "reminders", "say", "mail", "calsync", "birthdays"])
    parser.add_argument("text", nargs="?", default="", help="say: the chat message")
    parser.add_argument("--no-llm", action="store_true", help="preview without calling Ollama")
    parser.add_argument("--execute", action="store_true", help="say: really make the changes")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    config = load_config()
    store = Store(config.db_path)
    now = datetime.now(config.tz)

    if args.command == "check":
        collected = collect_all(config, now)
        print(f"events: {len(collected.events)}  to-dos: {len(collected.tasks)}  "
              f"weather: {'yes' if collected.weather else 'no'}")
        try:
            ollama.generate(config.ollama, "Reply with the single word: ok")
            print("ollama: ok")
        except Exception as exc:
            collected.failed["Ollama"] = str(exc)
        for name, err in sorted(collected.failed.items()):
            print(f"FAILED {name}: {err}")
        return 1 if collected.failed else 0

    if args.command == "preview":
        brief = preview(config, store, now, headline=not args.no_llm)
        print(f"[status] {brief.status}\n")
        print(brief.markdown)
        return 0

    if args.command == "publish":
        brief = run_cycle(config, store, now, force=True)
        row = store.latest_brief()
        print(f"brief #{row['id']} ({brief.status}): HA={'ok' if row['published_ha'] else 'FAILED'} "
              f"Matrix={'ok' if row['posted_matrix'] else 'not posted'}")
        return 0 if row["published_ha"] else 1

    if args.command == "reminders":
        rows = store.todos()
        print(f"to-do list last synced: {store.get_meta('todos_synced_date') or 'never'}; "
              f"last ping day: {store.get_meta('reminder_ping_date') or 'never'}")
        for r in rows:
            print(f"  {r['source']:7} {r['first_seen']}  due={r['due'] or '-':10}  pings={r['ping_count']} "
                  f"last={r['last_pinged'] or '-':10}  {r['title']}")
        pings = due_pings(rows, now.date(), config)
        print("\nwould ping now (ignoring time of day and today's ping):")
        print(format_pings(pings) if pings else "  nothing")
        return 0

    if args.command == "say":
        from .control import Handler
        handler = Handler(config, store, dry_run=not args.execute)
        reply = handler.handle(args.text, "cli", now)
        for line in handler.actor.log:
            print(f"  -> {line}")
        print(reply)
        while handler.pending.get("cli") and sys.stdin.isatty():
            follow = input("> ").strip()
            if not follow:
                break
            handler.actor.log.clear()
            reply = handler.handle(follow, "cli", datetime.now(config.tz))
            for line in handler.actor.log:
                print(f"  -> {line}")
            print(reply)
        return 0

    if args.command == "calsync":
        from .calsync import run_calsync
        cs = config.calendar_sync
        if not (cs.url and cs.username and cs.password):
            print("calendar_sync isn't set up: needs url in config and NEXTCLOUD_BOT_USER / "
                  "NEXTCLOUD_BOT_APP_PASSWORD in .env")
            return 1
        from .calsync import default_places
        changes, missing = run_calsync(config, now, store=store, dry_run=not args.execute,
                                       places=default_places(config, store))
        print(("would " if not args.execute else "") + "change:" if changes else "calendar already up to date")
        for c in changes:
            print(f"  {c}")
        for d in missing:
            print(f"  ! no game in the feed on {d:%a %b %-d %Y}")
        return 0

    if args.command == "birthdays":
        from datetime import timedelta
        from . import birthdays as bd
        from .collectors import to_event
        from .collectors.ha import HomeAssistant
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        seen: dict[str, bd.BirthdayEvent] = {}
        for entity, raw in HomeAssistant(config.home_assistant, config.tz).events(start, start + timedelta(days=366)):
            e = to_event(raw, entity, config)
            if e.birthday and not e.contact and e.dedupe_title() not in seen:
                seen[e.dedupe_title()] = bd.BirthdayEvent(e.title, e.start.date(), entity)
        shared = {config.calendar_sync.household.ha_entity} - {""}
        for line in bd.report(list(seen.values()), bd.fetch_contacts(config), shared):
            print(line)
        if not any(c.startswith("calendar.contact_birthdays") for c in config.home_assistant.calendars):
            print("\n(the brief doesn't read calendar.contact_birthdays yet: add it to home_assistant.calendars)")
        return 0

    if args.command == "mail":
        from .mailsort import MailSort
        from .models import Actor
        sorter = MailSort(config, store, Actor(dry_run=not args.execute))
        print(sorter.suggest(now, force=True) or "no suggestions")
        print("\nrules:", sorter.sync(set(config.email.sort.mailboxes)))
        for line in sorter.actor.log:
            print(f"  -> {line}")
        return 0

    row = store.latest_brief()
    if not row:
        print("no briefs yet")
        return 0
    print(f"#{row['id']} {row['kind']} {row['created_at']} ha={row['published_ha']} "
          f"matrix={row['posted_matrix']}\n[status] {row['status']}\n\n{row['markdown']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
