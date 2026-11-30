"""Telegram notifications through the Telegram Bot API. Outbound only.

Environment (see .env.example):
    TELEGRAM_BOT_TOKEN   token from @BotFather (treat it like a password; never logged)
    TELEGRAM_CHAT_ID     your chat id (or several, comma separated)

The lab only SENDS messages. It never reads messages from Telegram, so nobody can control the bot, change a
setting or place an order through Telegram. Delivery is best-effort: a failure is recorded and never interrupts
trading or research.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime

import httpx

API = "https://api.telegram.org"
MAX_LEN = 4000                       # Telegram's limit is 4096 characters per message


@dataclass
class TelegramNotifier:
    token: str = ""
    chat_ids: list[str] = field(default_factory=list)
    transport: httpx.BaseTransport | None = None
    log: list[dict] = field(default_factory=list)

    @staticmethod
    def from_env(env: dict | None = None) -> "TelegramNotifier":
        e = os.environ if env is None else env
        return TelegramNotifier(e.get("TELEGRAM_BOT_TOKEN", "").strip(),
                                [x.strip() for x in e.get("TELEGRAM_CHAT_ID", "").split(",") if x.strip()])

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_ids)

    def status(self) -> dict:
        return {"configured": self.configured, "recipients": len(self.chat_ids),
                "status": "configured" if self.configured else "not configured", "recent": self.log[-20:]}

    def _clean(self, s: str) -> str:
        """Error text never carries the token (it is part of the request URL)."""
        return s.replace(self.token, "<token>") if self.token else s

    def send(self, event: str, text: str) -> bool:
        """Returns True only if every chat accepted the message."""
        entry = {"ts": datetime.now().isoformat(timespec="seconds"), "event": event, "text": text[:200], "ok": False, "detail": ""}
        self.log.append(entry)
        del self.log[:-200]
        if not self.configured:
            entry["detail"] = "not configured"
            return False
        ok = True
        try:
            with httpx.Client(transport=self.transport, timeout=10.0) as c:
                for chat in self.chat_ids:
                    r = c.post(f"{API}/bot{self.token}/sendMessage",
                               json={"chat_id": chat, "text": text[:MAX_LEN], "disable_web_page_preview": True})
                    if r.status_code >= 300:
                        ok = False
                        entry["detail"] = self._clean(f"HTTP {r.status_code}: {r.text[:200]}")
        except httpx.HTTPError as e:
            ok = False
            entry["detail"] = type(e).__name__
        entry["ok"] = ok
        return ok

    def __call__(self, event: str, text: str) -> None:
        self.send(event, text)


@dataclass
class Notifiers:
    """Sends to every configured channel (WhatsApp, Telegram). Same interface as a single notifier."""
    channels: dict
    log: list[dict] = field(default_factory=list)

    @property
    def configured(self) -> bool:
        return any(c.configured for c in self.channels.values())

    def status(self) -> dict:
        per = {name: c.status() for name, c in self.channels.items()}
        return {"configured": self.configured, "status": "configured" if self.configured else "not configured",
                "channels": per, "recent": self.log[-20:]}

    def send(self, event: str, text: str) -> bool:
        used = {name: c.send(event, text) for name, c in self.channels.items() if c.configured}
        ok = bool(used) and all(used.values())
        self.log.append({"ts": datetime.now().isoformat(timespec="seconds"), "event": event, "text": text[:200], "ok": ok,
                         "detail": ", ".join(f"{k}: {'sent' if v else 'failed'}" for k, v in used.items()) or "not configured"})
        del self.log[:-200]
        return ok

    def __call__(self, event: str, text: str) -> None:
        self.send(event, text)
