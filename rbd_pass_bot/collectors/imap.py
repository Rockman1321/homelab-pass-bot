"""Read-only IMAP headers. IMAP has no read-only credential, so a guard here only lets read-only commands through."""
from __future__ import annotations

import imaplib
import logging
import re
from datetime import date, datetime, timezone
from email.header import decode_header, make_header
from email import message_from_bytes, policy
from email.parser import BytesHeaderParser
from html import unescape
from email.utils import parseaddr, parsedate_to_datetime

from ..config import ImapAccount

logger = logging.getLogger(__name__)

HEADER_FIELDS = ("FROM", "SUBJECT", "DATE", "MESSAGE-ID", "LIST-UNSUBSCRIBE", "LIST-UNSUBSCRIBE-POST",
                 "AUTHENTICATION-RESULTS")
_FETCH = f"(BODY.PEEK[HEADER.FIELDS ({' '.join(HEADER_FIELDS)})])"
_FETCH_FULL = "(BODY.PEEK[])"
_FETCH_FLAGS = f"(FLAGS BODY.PEEK[HEADER.FIELDS ({' '.join(HEADER_FIELDS)})])"
_CHUNK = 200
_BODY_CHUNK = 20


def _same(a: str, b: str) -> bool:
    a, b = a.strip('"'), b.strip('"')
    return a == b or a.upper() == b.upper() == "INBOX"


class _Guard:
    _UID_OK = {"SEARCH", "FETCH"}

    def __init__(self, conn, cleanup_folder: str | None = None):
        self._conn = conn
        self._cleanup = cleanup_folder
        self._selected: str | None = None
        self._writable = False

    def create(self, folder: str):
        if not self._cleanup or not _same(folder, self._cleanup):
            raise PermissionError(f"IMAP CREATE {folder} is not allowed")
        return self._conn.create(_quote(self._cleanup))

    def select_rw(self, folder: str):
        if not self._cleanup or not (_same(folder, "INBOX") or _same(folder, self._cleanup)):
            raise PermissionError(f"IMAP SELECT {folder} (read-write) is not allowed")
        typ, data = self._conn.select(_quote(folder.strip('"')), readonly=False)
        self._selected, self._writable = folder.strip('"'), typ == "OK"
        return typ, data

    def _move_ok(self, dest: str) -> bool:
        if not (self._cleanup and self._writable and self._selected):
            return False
        caps = {str(c).upper() for c in getattr(self._conn, "capabilities", ())}
        if "MOVE" not in caps:
            return False
        return ((_same(self._selected, "INBOX") and _same(dest, self._cleanup))
                or (_same(self._selected, self._cleanup) and _same(dest, "INBOX")))

    def login(self, user, password):
        return self._conn.login(user, password)

    def list(self):
        return self._conn.list()

    def examine(self, folder: str):
        self._selected, self._writable = folder.strip('"'), False
        return self._conn.select(folder, readonly=True)

    def uid(self, command: str, *args):
        cmd = command.upper()
        if cmd == "MOVE":
            if len(args) != 2 or not self._move_ok(str(args[1])):
                raise PermissionError(f"IMAP UID MOVE to {args[-1] if args else '?'} is not allowed here")
            return self._conn.uid("MOVE", args[0], _quote(str(args[1]).strip('"')))
        if cmd not in self._UID_OK:
            raise PermissionError(f"IMAP UID {command} is not allowed (read-only)")
        if cmd == "FETCH" and str(args[-1]) not in (_FETCH, _FETCH_FULL, _FETCH_FLAGS):
            raise PermissionError("only the BODY.PEEK header fetch and BODY.PEEK[] are allowed")
        return self._conn.uid(command, *args)

    def logout(self):
        try:
            return self._conn.logout()
        except Exception:
            return None

    def __getattr__(self, name):
        raise PermissionError(f"IMAP {name} is not allowed (read-only)")


def _text(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:
        return value.strip()


def _quote(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


class Imap:
    def __init__(self, account: ImapAccount, *, conn=None, timeout: float = 30, cleanup_folder: str | None = None):
        self.account = account
        raw = conn or imaplib.IMAP4_SSL(account.host, account.port, timeout=timeout)
        self.conn = _Guard(raw, cleanup_folder)
        self.cleanup_folder = cleanup_folder
        self.conn.login(account.username, account.password)

    def close(self) -> None:
        self.conn.logout()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def folders(self) -> list[str]:
        typ, data = self.conn.list()
        names = []
        for line in data or []:
            line = line.decode(errors="replace") if isinstance(line, bytes) else str(line)
            m = re.match(r'^\(.*?\) (?:"[^"]*"|NIL) (?:"((?:[^"\\]|\\.)*)"|(\S+))$', line)
            if m:
                names.append((m[1] if m[1] is not None else m[2]).replace('\\"', '"'))
        want = [f.lower() for f in self.account.folders]
        out = [n for n in names if n.lower() in want or (n.upper() == "INBOX" and "inbox" in want)]
        if self.account.include_bulk:
            out += [n for n in names if n.lower() in ("bulk", "bulk mail", "spam", "junk") and n not in out]
        return out

    def messages(self, since: date, *, limit: int = 3000) -> list[dict]:
        out = []
        for folder in self.folders():
            typ, _ = self.conn.examine(_quote(folder))
            if typ != "OK":
                logger.warning("imap %s: couldn't open %s", self.account.name, folder)
                continue
            typ, data = self.conn.uid("SEARCH", None, f"SINCE {since:%d-%b-%Y}")
            uids = (data[0] or b"").split() if data else []
            uids = uids[-limit:]
            for i in range(0, len(uids), _CHUNK):
                chunk = b",".join(uids[i:i + _CHUNK]).decode()
                typ, data = self.conn.uid("FETCH", chunk, _FETCH)
                out += [m for m in (self._parse(folder, part) for part in data or [] if isinstance(part, tuple)) if m]
        return out

    def bodies(self, since: date, senders: list[str], *, limit: int = 300) -> list[dict]:
        out = []
        for folder in self.folders():
            typ, _ = self.conn.examine(_quote(folder))
            if typ != "OK":
                continue
            uids: list[bytes] = []
            for s in senders:
                typ, data = self.conn.uid("SEARCH", None, f'SINCE {since:%d-%b-%Y} FROM {_quote(s)}')
                uids += [u for u in ((data[0] or b"").split() if data else []) if u not in uids]
            uids = sorted(uids, key=int)[-limit:]
            for i in range(0, len(uids), _BODY_CHUNK):
                typ, data = self.conn.uid("FETCH", b",".join(uids[i:i + _BODY_CHUNK]).decode(), _FETCH_FULL)
                for part in data or []:
                    if not isinstance(part, tuple):
                        continue
                    m = self._parse(folder, part)
                    if m:
                        try:
                            m["text"] = body_text(part[1])
                        except Exception:
                            m["text"] = ""
                        out.append(m)
        return out


    def ensure_folder(self) -> bool:
        typ, data = self.conn.list()
        names = []
        for line in data or []:
            line = line.decode(errors="replace") if isinstance(line, bytes) else str(line)
            m = re.match(r'^\(.*?\) (?:"[^"]*"|NIL) (?:"((?:[^"\\]|\\.)*)"|(\S+))$', line)
            if m:
                names.append((m[1] if m[1] is not None else m[2]).replace('\\"', '"'))
        if any(_same(n, self.cleanup_folder) for n in names):
            return False
        typ, _ = self.conn.create(self.cleanup_folder)
        if typ != "OK":
            raise RuntimeError(f"couldn't create {self.cleanup_folder!r}")
        return True

    def headers_rw(self, folder: str, *, since: date | None = None, sender: str = "",
                   limit: int = 5000) -> list[dict]:
        typ, _ = self.conn.select_rw(folder)
        if typ != "OK":
            raise RuntimeError(f"couldn't open {folder!r}")
        crit = []
        if since:
            crit.append(f"SINCE {since:%d-%b-%Y}")
        if sender:
            crit.append(f"FROM {_quote(sender)}")
        typ, data = self.conn.uid("SEARCH", None, " ".join(crit) or "ALL")
        uids = ((data[0] or b"").split() if data else [])[-limit:]
        out = []
        for i in range(0, len(uids), _CHUNK):
            typ, data = self.conn.uid("FETCH", b",".join(uids[i:i + _CHUNK]).decode(), _FETCH_FLAGS)
            out += [m for m in (self._parse(folder, part) for part in data or [] if isinstance(part, tuple)) if m]
        return out

    def move(self, uids: list[str], dest: str) -> int:
        done = 0
        for i in range(0, len(uids), _CHUNK):
            chunk = uids[i:i + _CHUNK]
            typ, _ = self.conn.uid("MOVE", ",".join(chunk), dest)
            if typ != "OK":
                raise RuntimeError(f"MOVE to {dest!r} failed after {done}")
            done += len(chunk)
        return done

    def _parse(self, folder: str, part: tuple) -> dict | None:
        meta, raw = part
        uid = re.search(rb"UID (\d+)", meta)
        h = BytesHeaderParser().parsebytes(raw)
        name, addr = parseaddr(_text(h.get("From")))
        try:
            received = parsedate_to_datetime(h.get("Date")).astimezone(timezone.utc)
        except Exception:
            return None
        headers = {k.lower(): _text(v) for k, v in h.items()}
        mid = headers.get("message-id", "")
        return {
            "uid": uid[1].decode() if uid else "",
            "flagged": rb"\Flagged" in meta,
            "id": mid or f"{self.account.name}:{folder}:{uid[1].decode() if uid else '?'}",
            "from": {"emailAddress": {"address": addr.lower(), "name": name}},
            "subject": _text(h.get("Subject")),
            "receivedDateTime": received.isoformat().replace("+00:00", "Z"),
            "folder": folder,
            "headers": headers,
        }


def html_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d|table|td)>", "\n", html)
    html = re.sub(r'(?is)<a\b[^>]*?href\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a>', r"\2 (\1)", html)
    text = unescape(re.sub(r"<[^>]+>", " ", html)).replace("\xa0", " ")
    lines = (re.sub(r"[ \t\u200c\u200b\u034f]+", " ", l).strip() for l in text.split("\n"))
    return "\n".join(l for l in lines if l)


def body_text(raw: bytes) -> str:
    msg = message_from_bytes(raw, policy=policy.default)
    part = msg.get_body(preferencelist=("plain",))
    if part is not None:
        text = part.get_content()
        if text.strip():
            return text
    part = msg.get_body(preferencelist=("html",))
    return html_text(part.get_content()) if part is not None else ""


def fetch(account: ImapAccount, since: date, *, limit: int = 3000) -> list[dict]:
    with Imap(account) as imap:
        return imap.messages(since, limit=limit)


def received(m: dict) -> datetime:
    return datetime.fromisoformat(m["receivedDateTime"].replace("Z", "+00:00"))
