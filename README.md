# pass-bot

This is the bot that helps out around the house. Every morning it puts
together a brief from our calendars, to-do lists, the weather and email,
and posts it to a Home Assistant dashboard card and a private Matrix room.
During the day I can talk to it in that room: turn lights off, start the
vacuum, play music, add a to-do or a calendar event, look up a contact,
sort mail, or ask what still needs me. Anything that needs a language model
goes to a local Ollama, so none of our personal data leaves the house.

The write-up of how it's built is on my wiki:

- [pass-bot overview](https://wiki.rockbed.xyz/automation/pass-bot/overview/)
- [pass-bot architecture](https://wiki.rockbed.xyz/automation/pass-bot/architecture/)
- [Design rules I'd reuse](https://wiki.rockbed.xyz/automation/patterns/)

## What this repo is

This is a trimmed-down copy of the bot I actually run, shared so people can
see how it's put together and borrow from it. It isn't a packaged product,
so expect to read code and change things to fit your own house.

A few things to know going in:

- **The personal integrations are taken out.** My copy also talks to our
  wedding planning app, to my update bot, to a couple of old email accounts
  I'm retiring, and it keeps an iCloud calendar and contacts in sync with
  Nextcloud. None of that is in here. What's left is the general part:
  calendars, to-dos, mail, chat, home control and music.
- **The comments are stripped out.** My private copy's comments are mostly
  notes about my own setup, so this copy is code only, with a one-line
  summary at the top of each file. The wiki pages above are the
  explanation.
- **The tests aren't included.** The bot has about 20 offline smoke tests,
  but they're built from real days in our life (names, places, bills), so
  they stay private. Every time I publish this copy, those tests run
  against exactly the code you see here and all of them have to pass.
- **Names are placeholders.** The two people in the code are "Alex" and
  "Sam", and addresses are `example.com`.

## How it's laid out

```text
rbd_pass_bot/
  main.py           entrypoint: the poll loop plus the chat, timer and leave-by threads
  service.py        one poll cycle: collect, build the brief, publish
  brief.py          renders the brief; the model only writes the optional headline
  collectors/       Home Assistant, an extra CalDAV calendar, IMAP, Microsoft 365
  control.py        chat: one message in, one reply out
  commands.py       grammar first, then the local model fills in an Intent as JSON
  home.py           lights, vacuum, feeders, thermostat, through HA's allowlist
  music.py          Music Assistant, called directly with a non-admin token
  events.py         calendar events from chat (with place lookup, doors, hotels, parking)
  todos.py, timers.py, reminders.py, needs.py, heads.py   to-dos, pings and "needs you"
  mailsort.py, bills.py, waiting.py, mailtriggers.py      the mail side
  config.py         config.yaml + .env
  db.py             SQLite state and the chat audit log
systemd/rbd-pass-bot.service
config.example.yaml, .env.example
```

## Running it

What you need:

- A small VM or LXC with Python 3.12.
- Home Assistant, with a dedicated **non-admin** user and a long-lived
  token for it. HA tokens can't be scoped, so the bot limits itself:
  `collectors/ha.py` only makes the calls on its allowlist, and chat can
  only touch the devices you list under `control.devices`.
- Ollama with a small model (I use `qwen3.5:4b` on CPU). The brief works
  without it; chat falls back to its fixed grammar when it's down.
- A Matrix account for the bot and a private, unencrypted room with you
  and the bot in it.
- Optional, per feature: Nextcloud (calendars and contacts), an IMAP
  mailbox, a Microsoft 365 tenant (mail through Graph with a certificate),
  Music Assistant, and HA's Waze travel time integration for leave-by
  pings.

Setup:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-lock.txt

cp config.example.yaml config.yaml    # your HA entities, rooms, devices, mailboxes
cp .env.example .env && chmod 600 .env
```

In Home Assistant, make a script (the default name is
`script.pass_bot_publish_brief`) that takes three fields, `status`,
`summary` and `degraded`, and stores them somewhere a dashboard card can
show them.

Then try it from the command line before turning anything on:

```bash
python -m rbd_pass_bot.cli check             # can it reach every source?
python -m rbd_pass_bot.cli preview --no-llm  # print the brief, publish nothing
python -m rbd_pass_bot.cli say "lights off"  # parse a chat command, change nothing
```

When that looks right, run `python -m rbd_pass_bot.main`, and once it
behaves, install the systemd unit (edit the paths and user first):

```bash
sudo cp systemd/rbd-pass-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rbd-pass-bot
```

Say `help` in the Matrix room for everything it understands.

## Where my setup differs

- My bot also talks to a second bot over a shared Matrix room, so the
  update bot can tell it when a service is down for maintenance and it can
  declare its own mail rule changes. That's left out here.
- The games calendar in the example is a placeholder. I point it at my
  local team's subscribed schedule and list the dates we have tickets.
- I run it on its own LXC on its own network segment, with firewall rules
  that only let it reach Home Assistant, Ollama, Matrix and Music
  Assistant.

## License

MIT, see `LICENSE`.
