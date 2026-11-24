"""Local Ollama client, with an optional bearer token for an auth proxy in front of it."""
from __future__ import annotations

import requests

from .config import OllamaConfig


def auth_headers(cfg: OllamaConfig) -> dict:
    return {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}


def generate(cfg: OllamaConfig, prompt: str) -> str:
    resp = requests.post(
        f"{cfg.url}/api/generate",
        json={"model": cfg.model, "prompt": prompt, "stream": False, "think": False},
        headers=auth_headers(cfg),
        timeout=cfg.timeout_seconds,
    )
    resp.raise_for_status()
    text = resp.json().get("response", "").strip()
    if not text:
        raise ValueError("Ollama returned an empty response")
    return text
