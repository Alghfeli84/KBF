"""Minimal Telegram Bot API client: send messages, read the owner's messages. Free, no extra library."""
from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger("kbf.telegram")
MAX_LEN = 4000


class Telegram:
    def __init__(self, token: str, chat_id: int | None, prefix: str = ""):
        self.token = token
        self.chat_id = chat_id
        self.prefix = prefix
        self.offset = 0
        self.enabled = bool(token and chat_id)

    def _url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"

    def send(self, text: str) -> None:
        if not self.enabled:
            log.info("telegram disabled, message: %s", text)
            return
        text = f"{self.prefix}{text}" if self.prefix else text
        for i in range(0, len(text), MAX_LEN):
            chunk = text[i:i + MAX_LEN]
            for attempt in range(3):
                try:
                    r = requests.post(self._url("sendMessage"),
                                      json={"chat_id": self.chat_id, "text": chunk}, timeout=20)
                    if r.ok:
                        break
                    log.warning("telegram send failed: %s", r.text[:200])
                except requests.RequestException as e:
                    log.warning("telegram send error: %s", e)
                time.sleep(2 * (attempt + 1))

    def poll(self, timeout: int = 25) -> list[str]:
        """Return new text messages from the owner's chat only; everyone else is ignored."""
        if not self.enabled:
            time.sleep(timeout)
            return []
        try:
            r = requests.get(self._url("getUpdates"),
                             params={"offset": self.offset, "timeout": timeout}, timeout=timeout + 10)
            data = r.json()
        except (requests.RequestException, ValueError) as e:
            log.warning("telegram poll error: %s", e)
            time.sleep(5)
            return []
        texts = []
        for upd in data.get("result", []):
            self.offset = max(self.offset, upd["update_id"] + 1)
            msg = upd.get("message") or {}
            if msg.get("chat", {}).get("id") == self.chat_id and msg.get("text"):
                texts.append(msg["text"].strip())
        return texts
