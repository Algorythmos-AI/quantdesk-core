"""The owner's Telegram chat as a paging channel: one bot, one chat, the Bot API's `sendMessage`. Telegram replaced
ntfy on 2026-12-05; since decision D-031 (2026-12-18) Pushover joins it for priorities 4 and 5 (`pushover.py`), and
Telegram still takes every priority.

    POST https://api.telegram.org/bot<bot token>/sendMessage    {"chat_id": <chat id>, "text": "...", ...}

Two secret files: `qd_telegram_bot_token` (from @BotFather) and `qd_telegram_chat_id` (the owner's chat with the bot).
The Bot API takes the token only in the URL path. As for the healthchecks ping key (`hc.py`, review R6), the token
never enters a URL string that httpx or this module can log or show: every request is built with the placeholder
`TOKEN_PLACEHOLDER` in the path, and `_TokenTransport` swaps the real token in on a copy of the request just before it
goes on the wire. A transport error is re-raised without the request that carried the token. The chat id goes in the
JSON body. `repr` of every class here leaves both out.

The text is plain (no `parse_mode`), so nothing in a page is read as markup. Telegram has no priority levels: the
priority becomes a fixed word at the start of the first line, and pages of priority 1-2 are sent silently
(`disable_notification`). A send counts as delivered only on a 2xx answer whose JSON says `"ok": true`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Final

import httpx
from pydantic import SecretStr

from quantdesk_core.config import ConfigError, FileSecrets

DEFAULT_BASE: Final = "https://api.telegram.org"
TOKEN_PLACEHOLDER: Final = "__qd_telegram_token__"  # noqa: S105 — a placeholder, not a value
SEND_PATH: Final = f"/bot{TOKEN_PLACEHOLDER}/sendMessage"
TEXT_MAX: Final = 4096  # the Bot API's limit for one message
# Bot API token: "<bot id>:<secret>"; chat id: an integer (negative for a group). Loose shape checks only.
TOKEN_RE: Final = re.compile(r"[0-9]{3,20}:[A-Za-z0-9_-]{20,128}")  # 3+ digits: what the scrubber strips
CHAT_ID_RE: Final = re.compile(r"-?[0-9]{1,20}")
LABELS: Final = {5: "URGENT", 4: "ALERT", 3: "NOTICE", 2: "INFO", 1: "INFO"}
SILENT_AT_OR_BELOW: Final = 2


class TelegramSecrets(FileSecrets):
    qd_telegram_bot_token: SecretStr
    qd_telegram_chat_id: SecretStr


@dataclass(frozen=True)
class TelegramTarget:
    """A checked bot token and chat id. `repr` shows neither."""

    token: SecretStr = field(repr=False)
    chat_id: int = field(repr=False)

    @classmethod
    def of(cls, token: SecretStr, chat_id: str | int) -> TelegramTarget:
        """ConfigError (`TELEGRAM_SECRET_BAD`, naming the file, never the value) when either has the wrong shape."""
        if not TOKEN_RE.fullmatch(token.get_secret_value()):
            raise ConfigError("TELEGRAM_SECRET_BAD", "qd_telegram_bot_token")
        raw = str(chat_id).strip()
        if not CHAT_ID_RE.fullmatch(raw) or int(raw) == 0:
            raise ConfigError("TELEGRAM_SECRET_BAD", "qd_telegram_chat_id")
        return cls(token, int(raw))

    @classmethod
    def from_secrets(cls, secrets: TelegramSecrets) -> TelegramTarget:
        return cls.of(secrets.qd_telegram_bot_token, secrets.qd_telegram_chat_id.get_secret_value())


class _TokenTransport(httpx.BaseTransport):
    """Puts the bot token into the path of a copy of each request, at the last moment before the wire."""

    def __init__(self, inner: httpx.BaseTransport, token: SecretStr) -> None:
        self._inner, self._token = inner, token

    def __repr__(self) -> str:
        return "_TokenTransport()"

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != SEND_PATH:
            raise httpx.UnsupportedProtocol("a Telegram request without the token placeholder")
        real = httpx.Request(
            request.method,
            request.url.copy_with(path=SEND_PATH.replace(TOKEN_PLACEHOLDER, self._token.get_secret_value(), 1)),
            headers=request.headers,
            content=request.content,
            extensions=request.extensions,  # the client's timeout lives here: without it a send never times out
        )
        try:
            return self._inner.handle_request(real)
        except Exception:  # noqa: BLE001, S110 — never let an exception carry the request that holds the token
            pass
        del real  # nothing that holds the token stays in this frame or in the new exception's __context__
        raise httpx.TransportError("telegram send failed")

    def close(self) -> None:
        self._inner.close()


def token_transport(inner: httpx.BaseTransport, target: TelegramTarget) -> httpx.BaseTransport:
    return _TokenTransport(inner, target.token)


def send_url(base: str) -> httpx.URL:
    return httpx.URL(base).copy_with(path=SEND_PATH)


def text_of(title: str, message: str, priority: int) -> str:
    """The message text: `QuantDesk <LABEL>: <title>` then the message on the next line. Title and message are
    already sanitised by the caller."""
    head = f"QuantDesk {LABELS.get(priority, 'NOTICE')}" + (f": {title}" if title else "")
    return f"{head}\n{message}"[:TEXT_MAX] if message else head[:TEXT_MAX]


def body_of(target: TelegramTarget, title: str, message: str, priority: int) -> bytes:
    payload: dict[str, Any] = {
        "chat_id": target.chat_id,
        "text": text_of(title, message, priority),
        "disable_notification": priority <= SILENT_AT_OR_BELOW,
        "link_preview_options": {"is_disabled": True},
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


REFUSED_STATUS: Final = frozenset({400, 401, 403, 404})


def refused(r: httpx.Response) -> bool:
    """A permanent refusal: 400 (wrong chat id), 401 or 404 (revoked or wrong token), 403 (the owner blocked the bot
    or never pressed Start). A 429 or a 5xx is not: those are retried from the spool."""
    return r.status_code in REFUSED_STATUS


def accepted(r: httpx.Response) -> bool:
    """A 2xx answer whose JSON body says `"ok": true` (the Bot API's success flag)."""
    if not 200 <= r.status_code < 300:
        return False
    try:
        data = r.json()
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("ok") is True
