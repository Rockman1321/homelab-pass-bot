"""Config loading: config.yaml for everything that isn't a secret, .env for secrets only."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, time
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv

load_dotenv()


@dataclass
class HomeAssistantConfig:
    url: str
    token: str
    calendars: list[str]
    todo_lists: list[str] = field(default_factory=list)
    weather_entity: str | None = None
    publish_script: str = "script.pass_bot_publish_brief"


@dataclass
class ICloudConfig:
    enabled: bool
    calendar_name: str = ""
    username: str = ""
    app_password: str = ""
    url: str = "https://caldav.icloud.com/"


@dataclass
class OllamaConfig:
    url: str
    model: str = "qwen3.5:4b"
    timeout_seconds: float = 180
    headline: bool = False
    api_key: str = ""


@dataclass
class MatrixConfig:
    enabled: bool
    homeserver: str = ""
    access_token: str = ""
    room_id: str = ""


@dataclass
class RemindersConfig:
    enabled: bool = True
    stale_after_days: int = 3
    ping_at: time = time(10, 0)
    backoff_days: list[int] = field(default_factory=lambda: [3, 7, 14])
    skip_people: list[str] = field(default_factory=lambda: ["Sam"])
    due_soon_hours: float = 2
    evening_ping_at: time = time(20, 0)
    timers: "TimersConfig" = field(default_factory=lambda: TimersConfig())


@dataclass
class TimersConfig:
    enabled: bool = True
    late_grace_minutes: int = 120
    renag_minutes: int = 30


@dataclass
class EmailConfig:
    enabled: bool = False
    tenant_id: str = ""
    client_id: str = ""
    cert_path: str = "graph/rbd-pass-bot.crt"
    key_path: str = "graph/rbd-pass-bot.key"
    mailbox: str = ""
    reply_window_days: int = 14
    automated_senders: list[str] = field(default_factory=list)
    ignore_forwards: bool = True
    sort: "MailSortConfig" = field(default_factory=lambda: MailSortConfig())
    triggers: list["MailTrigger"] = field(default_factory=list)
    imap: list["ImapAccount"] = field(default_factory=list)
    bills: "BillsConfig" = field(default_factory=lambda: BillsConfig())
    waiting: "WaitingConfig" = field(default_factory=lambda: WaitingConfig())


@dataclass
class WaitingConfig:
    enabled: bool = True
    waiting_days: int = 3
    window_days: int = 30
    own_addresses: list[str] = field(default_factory=list)


@dataclass
class BillsConfig:
    enabled: bool = True
    mailboxes: list[str] = field(default_factory=list)
    folders: list[str] = field(default_factory=lambda: ["Bills"])
    inbox_of: list[str] = field(default_factory=lambda: ["bills"])
    window_days: int = 45
    ping_after_days: int = 5
    payment_before_days: int = 2
    same_company: dict[str, str] = field(default_factory=dict)
    payee_domains: list[str] = field(default_factory=lambda: ["paypal.com"])


@dataclass
class PlacesConfig:
    enabled: bool = True
    radius_km: float = 60
    google_api_key: str = ""
    ticketmaster_api_key: str = ""


@dataclass
class LodgingConfig:
    enabled: bool = True
    out_of_town_minutes: float = 75
    out_of_town_km: float = 80
    programs: list[str] = field(default_factory=lambda: [
        "Marriott Bonvoy", "Hilton Honors", "Wyndham Rewards", "Choice Privileges"])
    favorite_brands: list[str] = field(default_factory=lambda: ["SpringHill Suites"])
    walk_km: float = 2.0
    show: int = 4
    check_in: str = "15:00"
    check_out: str = "11:00"
    decide_days_before: list[int] = field(default_factory=lambda: [7, 3, 1])


@dataclass
class TravelConfig:
    enabled: bool = False
    person: str = "person.owner"
    lead_minutes: int = 15
    buffer_min: int = 5
    buffer_max: int = 15
    lookahead_hours: float = 4


@dataclass
class GamesConfig:
    key: str = "team"
    team: str = ""
    short: str = ""
    emoji: str = "🏒"
    feed_url: str = ""
    going: list[date] = field(default_factory=list)
    arrive_minutes: int = 30
    length_minutes: int = 150


@dataclass
class HouseholdConfig:
    enabled: bool = False
    nextcloud_calendar: str = ""
    ha_entity: str = ""


@dataclass
class HeadsUpRule:
    match: str
    days: int
    skip: str = ""


@dataclass
class HeadsUpConfig:
    enabled: bool = True
    birthday_days: int = 7
    remind_before_days: int = 2
    rules: list[HeadsUpRule] = field(default_factory=lambda: [
        HeadsUpRule(r"\b(wedding|shower)\b", 14, r"\b(tour|tasting|fitting|venue|appointment|meeting|call|planning)\b"),
    ])
    family_words: list[str] = field(default_factory=lambda: [
        "mom", "dad", "mother", "father", "grandma", "grandpa", "nana", "papa", "granny", "aunt", "auntie",
        "uncle", "cousin", "sister", "brother", "sis", "bro"])
    skip_names: list[str] = field(default_factory=list)


@dataclass
class ContactsConfig:
    enabled: bool = True
    aliases: dict[str, str] = field(default_factory=dict)

@dataclass
class AskConfig:
    enabled: bool = True
    aliases: dict[str, str] = field(default_factory=dict)


@dataclass
class HolidaysConfig:
    enabled: bool = True
    gift_days: int = 14
    clash_days: int = 7
    skip: list[str] = field(default_factory=list)
    extra: list[dict] = field(default_factory=list)


@dataclass
class ContactsSyncConfig:
    enabled: bool = False
    addressbook: str = "contacts"


@dataclass
class CalendarSyncConfig:
    enabled: bool = False
    url: str = ""
    username: str = ""
    password: str = ""
    calendar: str = "pass-bot"
    display_name: str = "Pass-bot"
    create: bool = True
    games: list[GamesConfig] = field(default_factory=list)
    chat_person: str = "Alex"
    household: HouseholdConfig = field(default_factory=HouseholdConfig)


@dataclass
class ImapAccount:
    name: str
    host: str
    port: int = 993
    username: str = ""
    password: str = ""
    folders: list[str] = field(default_factory=lambda: ["INBOX"])
    include_bulk: bool = True
    audit_days: int = 90


@dataclass
class MailTrigger:
    name: str
    sender: str
    subject: str
    mailbox: str = ""
    todo: str = ""
    todo_list: str = ""
    due: str = ""
    ping: str = ""
    max_age_hours: float = 36


@dataclass
class MailSortConfig:
    enabled: bool = False
    mailboxes: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=lambda: [
        "Bills", "Orders", "Alerts", "Jobs", "Travel", "Newsletters", "Promotions"])
    suggest_at: time = time(9, 0)
    min_messages: int = 3
    max_suggestions: int = 10
    keep_subjects: list[str] = field(default_factory=lambda: [
        "your tickets", "your order", "order confirm", "receipt", "has shipped", "delivered",
        "itinerary", "reservation confirm", "booking confirm", "boarding pass", "transfer",
        "password", "verification code", "security alert", "sign-in", "statement is ready",
        "payment due", "payment received"])
    auth_subjects: list[str] = field(default_factory=lambda: [
        "login", "log in", "log-in", "sign in", "sign-in",
        "new sign", "secure link", "magic link", "verification code", "verify your", "verification",
        "one-time", "passcode", "authentication code", "access code", "security code", "your code",
        "otp verification", "your otp", "two-factor", "2-step", "2fa", "new device", "password",
        "confirm your email", "security alert"])
    never_domains: list[str] = field(default_factory=lambda: [
        "gmail.com", "icloud.com", "me.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com",
        "aol.com", "protonmail.com", "proton.me"])


@dataclass
class Device:
    entity: str
    name: str
    aliases: list[str] = field(default_factory=list)
    room: str = ""
    sweep: bool = False
    confirm: bool = False
    comfort: tuple[float, float] = (62, 78)

    @property
    def domain(self) -> str:
        return self.entity.split(".", 1)[0]


@dataclass
class ControlConfig:
    enabled: bool = False
    allowed_senders: list[str] = field(default_factory=list)
    model: str = "qwen3.5:4b"
    devices: list[Device] = field(default_factory=list)


@dataclass
class MusicConfig:
    enabled: bool = False
    url: str = ""
    token: str = ""
    players: dict[str, str] = field(default_factory=dict)
    work_room: str = "office"
    work_hours: tuple[time, time] = (time(8, 0), time(17, 0))
    other_room: str = "living room"
    tv_room: str = ""
    tv_entity: str = ""
    radio_room: str = "office"
    radio_volume: int = 15
    radio_seeds: list[str] = field(default_factory=list)


@dataclass
class Config:
    tz: ZoneInfo
    db_path: str
    morning_brief_at: time
    poll_minutes: float
    lookahead_days: int
    person_prefixes: dict[str, str]
    home_assistant: HomeAssistantConfig
    icloud: ICloudConfig
    ollama: OllamaConfig
    matrix: MatrixConfig
    reminders: RemindersConfig
    control: ControlConfig = field(default_factory=ControlConfig)
    email: EmailConfig = field(default_factory=EmailConfig)
    music: MusicConfig = field(default_factory=MusicConfig)
    calendar_sync: CalendarSyncConfig = field(default_factory=CalendarSyncConfig)
    contacts_sync: ContactsSyncConfig = field(default_factory=ContactsSyncConfig)
    contacts: ContactsConfig = field(default_factory=ContactsConfig)
    ask: AskConfig = field(default_factory=AskConfig)
    heads_up: HeadsUpConfig = field(default_factory=HeadsUpConfig)
    holidays: HolidaysConfig = field(default_factory=HolidaysConfig)
    places: PlacesConfig = field(default_factory=PlacesConfig)
    travel: TravelConfig = field(default_factory=TravelConfig)
    lodging: LodgingConfig = field(default_factory=LodgingConfig)


def _hhmm(value: str) -> time:
    hour, minute = (int(p) for p in str(value).split(":"))
    return time(hour, minute)


def _env(name: str) -> str:
    return os.environ.get(name, "")


def _lodging(raw: dict) -> LodgingConfig:
    d = LodgingConfig()
    return LodgingConfig(enabled=bool(raw.get("enabled", d.enabled)),
                         out_of_town_minutes=float(raw.get("out_of_town_minutes", d.out_of_town_minutes)),
                         out_of_town_km=float(raw.get("out_of_town_km", d.out_of_town_km)),
                         programs=list(raw.get("programs") or d.programs),
                         favorite_brands=list(raw.get("favorite_brands") or d.favorite_brands),
                         walk_km=float(raw.get("walk_km", d.walk_km)), show=int(raw.get("show", d.show)),
                         check_in=str(raw.get("check_in", d.check_in)), check_out=str(raw.get("check_out", d.check_out)),
                         decide_days_before=[int(x) for x in raw.get("decide_days_before") or d.decide_days_before])


def load_config(config_path: str = "config.yaml") -> Config:
    with open(config_path) as f:
        raw = yaml.safe_load(f)

    schedule = raw.get("schedule", {})

    ha = raw["home_assistant"]
    icloud = raw.get("icloud", {})
    ollama = raw["ollama"]
    matrix = raw.get("matrix", {})
    reminders = raw.get("reminders", {})
    control = raw.get("control", {})
    email = raw.get("email", {})
    music = raw.get("music", {})
    work_hours = str(music.get("work_hours", "08:00-17:00")).split("-")

    return Config(
        tz=ZoneInfo(raw.get("timezone", "America/Chicago")),
        db_path=raw.get("db_path", "state.db"),
        morning_brief_at=_hhmm(schedule.get("morning_brief", "05:30")),
        poll_minutes=float(schedule.get("poll_minutes", 15)),
        lookahead_days=int(schedule.get("lookahead_days", 7)),
        person_prefixes=raw.get("person_prefixes", {"sam": "Sam", "alex": "Alex"}),
        home_assistant=HomeAssistantConfig(
            url=ha["url"].rstrip("/"),
            token=_env("HA_TOKEN"),
            calendars=ha.get("calendars", []),
            todo_lists=ha.get("todo_lists", []),
            weather_entity=ha.get("weather_entity"),
            publish_script=ha.get("publish_script", "script.pass_bot_publish_brief"),
        ),
        icloud=ICloudConfig(
            enabled=bool(icloud.get("enabled", False)),
            calendar_name=icloud.get("calendar_name", ""),
            username=_env("ICLOUD_USERNAME"),
            app_password=_env("ICLOUD_APP_PASSWORD"),
            url=icloud.get("url", "https://caldav.icloud.com/"),
        ),
        ollama=OllamaConfig(
            url=ollama["url"].rstrip("/"),
            model=ollama.get("model", "qwen3.5:4b"),
            timeout_seconds=float(ollama.get("timeout_seconds", 180)),
            headline=bool(ollama.get("headline", False)),
            api_key=_env("OLLAMA_API_KEY"),
        ),
        matrix=MatrixConfig(
            enabled=bool(matrix.get("enabled", False)),
            homeserver=matrix.get("homeserver", "").rstrip("/"),
            access_token=_env("MATRIX_ACCESS_TOKEN"),
            room_id=matrix.get("room_id", ""),
        ),
        reminders=RemindersConfig(
            enabled=bool(reminders.get("enabled", True)),
            stale_after_days=int(reminders.get("stale_after_days", 3)),
            ping_at=_hhmm(reminders.get("ping_at", "10:00")),
            backoff_days=[int(d) for d in reminders.get("backoff_days", [3, 7, 14])],
            skip_people=list(reminders.get("skip_people", ["Sam"])),
            due_soon_hours=float(reminders.get("due_soon_hours", 2)),
            evening_ping_at=_hhmm(reminders.get("evening_ping_at", "20:00")),
            timers=TimersConfig(
                enabled=bool(reminders.get("timers", {}).get("enabled", True)),
                late_grace_minutes=int(reminders.get("timers", {}).get("late_grace_minutes", 120)),
                renag_minutes=int(reminders.get("timers", {}).get("renag_minutes", 30)),
            ),
        ),
        control=ControlConfig(
            enabled=bool(control.get("enabled", False)),
            allowed_senders=list(control.get("allowed_senders", [])),
            model=control.get("model", "qwen3.5:4b"),
            devices=[Device(entity=d["entity"], name=d["name"], aliases=list(d.get("aliases", [])),
                            room=d.get("room", ""),
                            sweep=bool(d.get("sweep", d["entity"].startswith("light."))) and not
                            d["entity"].startswith("climate."),
                            confirm=bool(d.get("confirm", False)),
                            comfort=tuple(float(x) for x in d.get("comfort", (62, 78))))
                     for d in control.get("devices", [])],
        ),
        calendar_sync=_calendar_sync(raw.get("calendar_sync") or {}),
        contacts_sync=_contacts_sync(raw.get("contacts_sync") or {}),
        contacts=ContactsConfig(enabled=bool((raw.get("contacts") or {}).get("enabled", True)),
                                aliases={str(k).lower(): str(v) for k, v in
                                         ((raw.get("contacts") or {}).get("aliases") or {}).items()}),
        ask=AskConfig(enabled=bool((raw.get("ask") or {}).get("enabled", True)),
                      aliases={str(k).lower(): str(v) for k, v in
                               ((raw.get("ask") or {}).get("aliases") or {}).items()}),
        heads_up=_heads_up(raw.get("heads_up") or {}),
        holidays=HolidaysConfig(enabled=bool((raw.get("holidays") or {}).get("enabled", True)),
                                gift_days=int((raw.get("holidays") or {}).get("gift_days", 14)),
                                clash_days=int((raw.get("holidays") or {}).get("clash_days", 7)),
                                skip=[str(x) for x in (raw.get("holidays") or {}).get("skip") or []],
                                extra=[dict(x) for x in (raw.get("holidays") or {}).get("extra") or []]),
        places=PlacesConfig(enabled=bool((raw.get("places") or {}).get("enabled", True)),
                            radius_km=float((raw.get("places") or {}).get("radius_km", 60)),
                            google_api_key=_env("GOOGLE_PLACES_API_KEY"),
                            ticketmaster_api_key=_env("TICKETMASTER_API_KEY")),
        travel=TravelConfig(enabled=bool((raw.get("travel") or {}).get("enabled", False)),
                            person=(raw.get("travel") or {}).get("person", "person.owner"),
                            lead_minutes=int((raw.get("travel") or {}).get("lead_minutes", 15)),
                            buffer_min=int((raw.get("travel") or {}).get("buffer_min", 5)),
                            buffer_max=int((raw.get("travel") or {}).get("buffer_max", 15)),
                            lookahead_hours=float((raw.get("travel") or {}).get("lookahead_hours", 4))),
        lodging=_lodging(raw.get("lodging") or {}),
        email=EmailConfig(
            enabled=bool(email.get("enabled", False)),
            tenant_id=email.get("tenant_id", ""),
            client_id=email.get("client_id", ""),
            cert_path=email.get("cert_path", "graph/rbd-pass-bot.crt"),
            key_path=email.get("key_path", "graph/rbd-pass-bot.key"),
            mailbox=email.get("mailbox", ""),
            reply_window_days=int(email.get("reply_window_days", 14)),
            automated_senders=list(email.get("automated_senders", [])),
            ignore_forwards=bool(email.get("ignore_forwards", True)),
            sort=_mail_sort(email.get("sort") or {}),
            triggers=[MailTrigger(name=t["name"], sender=t["sender"].lower(), subject=t["subject"],
                                  mailbox=t.get("mailbox", ""), todo=t.get("todo", ""),
                                  todo_list=t.get("todo_list", ""), due=t.get("due", ""), ping=t.get("ping", ""),
                                  max_age_hours=float(t.get("max_age_hours", 36)))
                      for t in email.get("triggers", [])],
            imap=[ImapAccount(name=a["name"], host=a["host"], port=int(a.get("port", 993)),
                              username=_env(a.get("username_env", "")), password=_env(a.get("password_env", "")),
                              folders=list(a.get("folders", ["INBOX"])),
                              include_bulk=bool(a.get("include_bulk", True)),
                              audit_days=int(a.get("audit_days", 90)))
                  for a in email.get("imap", [])],
            bills=_bills(email.get("bills") or {}),
            waiting=_waiting(email.get("waiting") or {}),
        ),
        music=MusicConfig(
            enabled=bool(music.get("enabled", False)),
            url=music.get("url", "").rstrip("/"),
            token=_env("MASS_TOKEN"),
            players=dict(music.get("players", {})),
            work_room=music.get("work_room", "office"),
            work_hours=(_hhmm(work_hours[0]), _hhmm(work_hours[1])),
            other_room=music.get("other_room", "living room"),
            tv_room=music.get("tv_room", ""),
            tv_entity=music.get("tv_entity", ""),
            radio_room=music.get("radio_room", "office"),
            radio_volume=int(music.get("radio_volume", 15)),
            radio_seeds=list(music.get("radio_seeds", [])),
        ),
    )


def _calendar_sync(raw: dict) -> CalendarSyncConfig:
    return CalendarSyncConfig(
        enabled=bool(raw.get("enabled", False)),
        url=raw.get("url", "").rstrip("/"),
        username=_env(raw.get("username_env", "NEXTCLOUD_BOT_USER")),
        password=_env(raw.get("password_env", "NEXTCLOUD_BOT_APP_PASSWORD")),
        calendar=raw.get("calendar", "pass-bot"),
        display_name=raw.get("display_name", "Pass-bot"),
        create=bool(raw.get("create", True)),
        games=[GamesConfig(key=g.get("key", "team"), team=g.get("team", ""),
                           short=g.get("short", ""), emoji=g.get("emoji", "🏒"),
                           feed_url=g.get("feed_url", ""),
                           going=sorted(date.fromisoformat(str(d)) for d in g.get("going", [])),
                           arrive_minutes=int(g.get("arrive_minutes", 30)),
                           length_minutes=int(g.get("length_minutes", 150)))
               for g in raw.get("games", [])],
        chat_person=raw.get("chat_person", "Alex"),
        household=_household(raw.get("household") or {}),
    )


def _heads_up(raw: dict) -> HeadsUpConfig:
    d = HeadsUpConfig()
    return HeadsUpConfig(
        enabled=bool(raw.get("enabled", d.enabled)),
        birthday_days=int(raw.get("birthday_days", d.birthday_days)),
        remind_before_days=int(raw.get("remind_before_days", d.remind_before_days)),
        rules=[HeadsUpRule(r["match"], int(r["days"]), r.get("skip", "")) for r in raw["rules"]]
        if "rules" in raw else d.rules,
        family_words=[w.lower() for w in raw.get("family_words", d.family_words)],
        skip_names=[w.lower() for w in raw.get("skip_names", d.skip_names)],
    )


def _waiting(raw: dict) -> WaitingConfig:
    d = WaitingConfig()
    return WaitingConfig(enabled=bool(raw.get("enabled", d.enabled)),
                         waiting_days=int(raw.get("waiting_days", d.waiting_days)),
                         window_days=int(raw.get("window_days", d.window_days)),
                         own_addresses=[a.lower() for a in raw.get("own_addresses", [])])


def _contacts_sync(raw: dict) -> ContactsSyncConfig:
    d = ContactsSyncConfig()
    return ContactsSyncConfig(
        enabled=bool(raw.get("enabled", d.enabled)),
        addressbook=raw.get("addressbook", d.addressbook),
    )


def _household(raw: dict) -> HouseholdConfig:
    d = HouseholdConfig()
    return HouseholdConfig(
        enabled=bool(raw.get("enabled", d.enabled)),
        nextcloud_calendar=raw.get("nextcloud_calendar", d.nextcloud_calendar),
        ha_entity=raw.get("ha_entity", d.ha_entity),
    )


def _bills(raw: dict) -> BillsConfig:
    d = BillsConfig()
    return BillsConfig(
        enabled=bool(raw.get("enabled", d.enabled)),
        mailboxes=list(raw.get("mailboxes", [])),
        folders=list(raw.get("folders", d.folders)),
        inbox_of=[x.lower() for x in raw.get("inbox_of", d.inbox_of)],
        window_days=int(raw.get("window_days", d.window_days)),
        ping_after_days=int(raw.get("ping_after_days", d.ping_after_days)),
        payment_before_days=int(raw.get("payment_before_days", d.payment_before_days)),
        same_company={k.lower(): v.lower() for k, v in (raw.get("same_company") or {}).items()},
        payee_domains=[x.lower() for x in raw.get("payee_domains", d.payee_domains)],
    )


def _mail_sort(raw: dict) -> MailSortConfig:
    d = MailSortConfig()
    return MailSortConfig(
        enabled=bool(raw.get("enabled", False)),
        mailboxes=list(raw.get("mailboxes", [])),
        categories=list(raw.get("categories", d.categories)),
        suggest_at=_hhmm(raw.get("suggest_at", "09:00")),
        min_messages=int(raw.get("min_messages", d.min_messages)),
        max_suggestions=int(raw.get("max_suggestions", d.max_suggestions)),
        keep_subjects=[k.lower() for k in raw.get("keep_subjects", d.keep_subjects)],
        auth_subjects=[k.lower() for k in raw.get("auth_subjects", d.auth_subjects)],
        never_domains=[x.lower() for x in raw.get("never_domains", d.never_domains)],
    )
