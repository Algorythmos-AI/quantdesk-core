"""Pushover as the second paging channel, beside Telegram, for priorities 4 and 5 (decision D-031, 2026-12-18:
Pushover joins Telegram for URGENT and ALERT; it supersedes the 2026-12-05 "Telegram replaces ntfy, no fallback").

    POST https://api.pushover.net/1/messages.json        form: token, user, title, message, priority[, retry, expire]
    POST https://api.pushover.net/1/users/validate.json  form: token, user   (the quiet pager check only)

Two secret files under the same folder as Telegram's: `qd_pushover_app_token` (the application's API token) and
`qd_pushover_user_key` (the owner's user key), each 30 ASCII letters and digits. Pushover is optional: when either file
is missing, empty, the wrong shape, or holds exactly the marker `__qd_absent__` (optionally followed by one newline,
written by infra when the owner has not created the secret), the channel is off and pages go to Telegram only. Only
the file's name is ever reported, never its value.

Both values travel only in the form body. Every request is built with the placeholders `TOKEN_PLACEHOLDER` and
`USER_PLACEHOLDER`, and `_PushoverTransport` rebuilds the body with the real values on a copy of the request just
before the wire: it parses the form, swaps exactly the `token` and `user` fields, re-encodes it and lets httpx compute a
new `Content-Length`. It refuses any request that is not a POST to `https://api.pushover.net` on one of the two allowed
paths. A transport error is re-raised without the request that carried the values. `repr` of every class here leaves
both out.

Classification of an answer (`classify`): a 2xx whose JSON says `"status": 1` is sent; any 4xx except 429 is refused
(a wrong token or user key is permanent, and Pushover blocks an address that keeps sending requests it refused, so a
refused page is never spooled and never retried); a 429 (monthly quota), a 5xx, a 3xx, a 2xx without `"status": 1`, or
no answer at all is retried from the spool, no sooner than `RETRY_GAP_S` after the channel's previous request. A 401,
403 or 404, or an answer naming the token or user key as invalid, also puts the channel on hold for priorities 1-4
(`alerts.REFUSED_HOLD_S`); a priority-5 page always tries Pushover. An emergency page delivered from the spool more
than `STALE_EMERGENCY_S` after it was raised goes as priority 1, so a stale page does not ring for 50 minutes.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Final
from urllib.parse import parse_qsl, urlencode

import httpx
from pydantic import SecretStr

from quantdesk_core.config import ABSENT_MARKER, SECRETS_DIR  # the marker moved to config in 0.4.0 (D-032)

DEFAULT_BASE: Final = "https://api.pushover.net"
HOST: Final = "api.pushover.net"
MESSAGES_PATH: Final = "/1/messages.json"
VALIDATE_PATH: Final = "/1/users/validate.json"
ALLOWED_PATHS: Final = frozenset({MESSAGES_PATH, VALIDATE_PATH})
TOKEN_FILE: Final = "qd_pushover_app_token"  # noqa: S105 — a file name, not a value
USER_FILE: Final = "qd_pushover_user_key"
# Placeholders of a length other than 30, so a body whose Content-Length was not recomputed is visibly wrong.
TOKEN_PLACEHOLDER: Final = "__qd_pushover_token__"  # noqa: S105 — a placeholder, not a value
USER_PLACEHOLDER: Final = "__qd_pushover_user__"
VALUE_RE: Final = re.compile(r"[A-Za-z0-9]{30}", re.ASCII)
TITLE_MAX: Final = 250  # Pushover's limits, in characters
MESSAGE_MAX: Final = 1024
RETRY_GAP_S: Final = 5.0  # a retry on this channel waits at least this long after its previous request
STALE_EMERGENCY_S: Final = 600  # an emergency page delivered from the spool later than this goes as high (1), not 2

# Pushover's own limits for an emergency (priority 2) message: `retry` at least 30 s, `expire` at most 10800 s, and at
# most 50 repeats. `tests/unit/test_pushover.py` asserts the table below obeys them.
RETRY_MIN_S: Final = 30
EXPIRE_MAX_S: Final = 10800
REPEATS_MAX: Final = 50

# The one priority table (decision D-031): QuantDesk priority -> the channels it goes to, Pushover first (the sending
# order), each with its Pushover parameters (None for Telegram, which has no priority levels).
#   5 URGENT -> Pushover emergency (2, retry 60 s, expire 3000 s: 50 repeats) and Telegram
#   4 ALERT  -> Pushover high (1) and Telegram
#   3 and below -> Telegram only
EMERGENCY: Final = MappingProxyType({"priority": 2, "retry": 60, "expire": 3000})
HIGH: Final = MappingProxyType({"priority": 1})
QUIET: Final = MappingProxyType({"priority": -1})  # the pager check's test message only
PRIORITY_TABLE: Final = MappingProxyType(
    {
        5: (("pushover", EMERGENCY), ("telegram", None)),
        4: (("pushover", HIGH), ("telegram", None)),
        3: (("telegram", None),),
        2: (("telegram", None),),
        1: (("telegram", None),),
    }
)
LABELS: Final = {5: "URGENT", 4: "ALERT", 3: "NOTICE", 2: "INFO", 1: "INFO"}
EMPTY_MESSAGE: Final = "(no detail)"  # Pushover refuses an empty message with a 4xx; Telegram does not


@dataclass(frozen=True)
class PushoverTarget:
    """A checked application token and user key. `repr` shows neither."""

    token: SecretStr = field(repr=False)
    user: SecretStr = field(repr=False)


@dataclass(frozen=True)
class PushoverConfig:
    """What the two secret files held: `target` when both are usable, else None with `state` saying why
    (`absent` for the marker, `missing`, `empty` or `malformed`) and `file` naming the first file at fault."""

    target: PushoverTarget | None = field(repr=False)
    state: str
    file: str = ""

    @property
    def configured(self) -> bool:
        return self.target is not None


def _read(path: Path) -> tuple[str, str | None]:
    """(state, value) for one secret file: state is `ok`, `absent`, `missing`, `empty` or `malformed`."""
    try:
        if path.is_symlink() or not path.is_file():
            return "missing", None
        raw = path.read_bytes()
    except OSError:
        return "missing", None
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return "malformed", None
    if text in (ABSENT_MARKER, ABSENT_MARKER + "\n"):
        return "absent", None
    value = text.strip()
    if not value:
        return "empty", None
    if not VALUE_RE.fullmatch(value):
        return "malformed", None
    return "ok", value


def load(secrets_dir: Path = SECRETS_DIR) -> PushoverConfig:
    """The Pushover pair from `<secrets_dir>/qd_pushover_app_token` and `<secrets_dir>/qd_pushover_user_key`. Never
    raises: a pair that is not usable turns the channel off (Telegram keeps paging). Nothing is read from the
    environment."""
    values: list[str] = []
    for name in (TOKEN_FILE, USER_FILE):
        state, value = _read(secrets_dir / name)
        if value is None:
            return PushoverConfig(None, state, name)
        values.append(value)
    return PushoverConfig(PushoverTarget(SecretStr(values[0]), SecretStr(values[1])), "configured")


class _PushoverTransport(httpx.BaseTransport):
    """Rebuilds the form body of a copy of each request with the real token and user key, at the last moment before
    the wire."""

    def __init__(self, inner: httpx.BaseTransport, target: PushoverTarget) -> None:
        self._inner, self._target = inner, target

    def __repr__(self) -> str:
        return "_PushoverTransport()"

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if (
            request.method != "POST"
            or url.scheme != "https"
            or url.host != HOST
            or url.port is not None
            or url.path not in ALLOWED_PATHS
            or url.query
        ):
            raise httpx.UnsupportedProtocol("not a Pushover request this channel may send")
        try:
            fields = parse_qsl(request.content.decode("ascii"), keep_blank_values=True, strict_parsing=True)
        except (UnicodeDecodeError, ValueError):
            raise httpx.UnsupportedProtocol("a Pushover body that is not a form") from None
        names = [k for k, _ in fields]
        if names.count("token") != 1 or names.count("user") != 1:
            raise httpx.UnsupportedProtocol("a Pushover body without exactly one token and one user")
        if dict(fields)["token"] != TOKEN_PLACEHOLDER or dict(fields)["user"] != USER_PLACEHOLDER:
            raise httpx.UnsupportedProtocol("a Pushover body without the placeholders")
        real_values = {"token": self._target.token.get_secret_value(), "user": self._target.user.get_secret_value()}
        body = urlencode([(k, real_values.get(k, v)) for k, v in fields]).encode("ascii")
        headers = [(k, v) for k, v in request.headers.raw if k.lower() != b"content-length"]
        real = httpx.Request(
            request.method,
            url,
            headers=headers,
            content=body,  # httpx sets Content-Length from this body
            extensions=request.extensions,  # the client's timeout lives here: without it a send never times out
        )
        del body, real_values
        try:
            return self._inner.handle_request(real)
        except Exception:  # noqa: BLE001, S110 — never let an exception carry the request that holds the values
            pass
        del real  # nothing that holds the values stays in this frame or in the new exception's __context__
        raise httpx.TransportError("pushover send failed")

    def close(self) -> None:
        self._inner.close()


def transport(inner: httpx.BaseTransport, target: PushoverTarget) -> httpx.BaseTransport:
    return _PushoverTransport(inner, target)


def url_of(base: str, path: str) -> httpx.URL:
    if path not in ALLOWED_PATHS:
        raise ValueError("not an allowed Pushover path")
    return httpx.URL(base).copy_with(path=path)


def form_of(title: str, message: str, priority: int, params: Mapping[str, int]) -> bytes:
    """The message form with the placeholders, for a QuantDesk `priority` (the title's label) and the Pushover
    `params` from the table. Title and message are already sanitised by the caller; they are cut to Pushover's limits
    here, after any "(delayed: ...)" prefix the spool added."""
    head = f"QuantDesk {LABELS.get(priority, 'NOTICE')}" + (f": {title}" if title else "")
    fields: list[tuple[str, str]] = [
        ("token", TOKEN_PLACEHOLDER),
        ("user", USER_PLACEHOLDER),
        ("title", head[:TITLE_MAX]),
        ("message", (message or EMPTY_MESSAGE)[:MESSAGE_MAX]),
    ]
    fields += [(k, str(int(v))) for k, v in params.items()]
    return urlencode(fields).encode("ascii")


def validate_form() -> bytes:
    return urlencode([("token", TOKEN_PLACEHOLDER), ("user", USER_PLACEHOLDER)]).encode("ascii")


def accepted(r: httpx.Response) -> bool:
    """A 2xx answer whose JSON body says `"status": 1`."""
    if not 200 <= r.status_code < 300:
        return False
    try:
        data = r.json()
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("status") == 1


HOLD_STATUS: Final = frozenset({401, 403, 404})


def _bad_secret(r: httpx.Response) -> bool:
    """Pushover's answer names the application token or the user key as invalid."""
    try:
        data = r.json()
    except ValueError:
        return False
    return isinstance(data, dict) and (data.get("token") == "invalid" or data.get("user") == "invalid")


def classify(r: httpx.Response) -> str:
    """`sent`; `blocked` (a 4xx that says the token or user key is wrong: 401, 403, 404, or a body naming either as
    invalid; refused, and the channel holds); `refused` (any other 4xx except 429: never spooled, never retried); or
    `retry` (everything else)."""
    if accepted(r):
        return "sent"
    if 400 <= r.status_code < 500 and r.status_code != 429:
        return "blocked" if r.status_code in HOLD_STATUS or _bad_secret(r) else "refused"
    return "retry"
