"""The bot's private Matrix room over the plain client-server API: send() posts, sync() long-polls for new messages."""
from __future__ import annotations

import json
import uuid
from urllib.parse import quote

import markdown as md
import requests

from .config import MatrixConfig


def message(text: str, *, notice: bool = False) -> dict:
    return {
        "msgtype": "m.notice" if notice else "m.text",
        "body": text,
        "format": "org.matrix.custom.html",
        "formatted_body": md.markdown(text),
    }


def put(cfg: MatrixConfig, room_id: str, content: dict, txn: str, *, timeout: float = 20) -> None:
    url = (f"{cfg.homeserver}/_matrix/client/v3/rooms/{quote(room_id, safe='')}"
           f"/send/m.room.message/{txn}")
    resp = requests.put(url, json=content, headers={"Authorization": f"Bearer {cfg.access_token}"},
                        timeout=timeout)
    resp.raise_for_status()


def send(cfg: MatrixConfig, text: str, *, notice: bool = False, timeout: float = 20) -> None:
    put(cfg, cfg.room_id, message(text, notice=notice), uuid.uuid4().hex, timeout=timeout)


def sync(cfg: MatrixConfig, since: str | None, *, timeout_ms: int = 30000) -> dict:
    flt = {"room": {"rooms": [cfg.room_id], "timeline": {"types": ["m.room.message"], "limit": 20},
                    "state": {"types": []}, "ephemeral": {"types": []}, "account_data": {"types": []}},
           "presence": {"types": []}, "account_data": {"types": []}}
    params = {"filter": json.dumps(flt), "timeout": timeout_ms if since else 0}
    if since:
        params["since"] = since
    resp = requests.get(f"{cfg.homeserver}/_matrix/client/v3/sync", params=params,
                        headers={"Authorization": f"Bearer {cfg.access_token}"},
                        timeout=timeout_ms / 1000 + 30)
    resp.raise_for_status()
    return resp.json()


MAX_MEDIA = 10_000_000
_MXC = __import__("re").compile(r"^mxc://(?P<server>[A-Za-z0-9.:-]+)/(?P<media>[A-Za-z0-9_-]+)$")


def download(cfg: MatrixConfig, mxc: str, *, timeout: float = 30) -> bytes:
    m = _MXC.match(mxc or "")
    if not m:
        raise ValueError("not an mxc:// URL")
    path = f"{quote(m['server'])}/{quote(m['media'])}"
    headers = {"Authorization": f"Bearer {cfg.access_token}"}
    for url in (f"{cfg.homeserver}/_matrix/client/v1/media/download/{path}",
                f"{cfg.homeserver}/_matrix/media/v3/download/{path}"):
        resp = requests.get(url, headers=headers, timeout=timeout, stream=True)
        if resp.status_code in (404, 405) and "/client/v1/" in url:
            continue
        resp.raise_for_status()
        body = b""
        for chunk in resp.iter_content(65536):
            body += chunk
            if len(body) > MAX_MEDIA:
                raise ValueError("image too large")
        return body
    raise ValueError("media not found")
