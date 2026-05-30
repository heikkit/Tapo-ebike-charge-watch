#!/usr/bin/env python3
"""Shared utilities for the ebike charge scripts."""

import time
import urllib.request
import urllib.parse
from pathlib import Path


def load_config(path="config.txt") -> dict:
    cfg = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    return cfg


def ts() -> str:
    return time.strftime("%H:%M:%S")


def fmt_duration(secs) -> str:
    h, m = divmod(int(secs) // 60, 60)
    return f"{h}h {m:02d}m"


class Notifier:
    """Pushover notification helper. Silently no-ops if credentials are absent."""

    def __init__(self, user_key: str, app_token: str):
        self._user_key  = user_key
        self._app_token = app_token

    def send(self, title: str, message: str, priority: int = 0) -> None:
        if not self._user_key or not self._app_token:
            print(f"[{ts()}] (Pushover not configured — skipping notification)")
            return
        try:
            params: dict = {
                "token":    self._app_token,
                "user":     self._user_key,
                "title":    title,
                "message":  message,
                "priority": priority,
            }
            if priority == 2:
                params["retry"]  = 30
                params["expire"] = 300
            data = urllib.parse.urlencode(params).encode()
            urllib.request.urlopen(
                urllib.request.Request("https://api.pushover.net/1/messages.json", data=data),
                timeout=10,
            )
            print(f"[{ts()}] Pushover sent: {title}")
        except Exception as e:
            print(f"[{ts()}] Pushover error: {e}")
