# Ported from trading-lab-research@96b66c09 src/wt/ops/publish.py (sign, send); changes: quantdesk-api target, qd headers, key from secret files, redirects refused, verify for the receiver.
"""Signed POSTs to quantdesk-api, and the check the api runs on them.

The signature is HMAC-SHA256 over `<unix seconds>.<body bytes>`, sent as `sha256=<hex>` with the time and the key id:

    x-qd-timestamp: 1764421800
    x-qd-key-id:    gateway-1
    x-qd-signature: sha256=…

The receiver (`verify`) recomputes it with a constant-time compare and refuses a time more than `max_skew_s` from its
own clock (a replay window, #723). The header forms are canonical and ASCII only (reviews R4, R5): the timestamp is
exactly ten digits (`[0-9]{10}`, so no leading zero, sign, space or non-ASCII digit), the signature is exactly
`sha256=` and 64 lower-case hex digits, and the key id is `[a-z][a-z0-9-]{1,39}`. Anything else is a refusal ("")
and never an exception, so one signed request has exactly one spelling and a replay cache keyed on
`(key id, int(timestamp), signature)` sees every replay. Send results carry a fixed code (`http_503`, `network_ConnectTimeout`), never the
response text. Sends retry transient failures with backoff; a 4xx other than 408/429 is final. A 409 (the api already
holds a newer document) counts as delivered.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx
from pydantic import SecretStr

from quantdesk_core.config import SECRETS_DIR, FileSecrets, http_client, https_url, quiet_http_logs

TS_HEADER: Final = "x-qd-timestamp"
SIG_HEADER: Final = "x-qd-signature"
KEY_HEADER: Final = "x-qd-key-id"
KEY_ID_RE: Final = re.compile(r"[a-z][a-z0-9-]{1,39}", re.ASCII)
TS_RE: Final = re.compile(r"[0-9]{10}", re.ASCII)
SIG_RE: Final = re.compile(r"sha256=[0-9a-f]{64}", re.ASCII)
MAX_BODY: Final = 4_000_000
FINAL_STATUSES: Final = frozenset({400, 401, 403, 404, 409, 413, 415, 422})


class PublishSecrets(FileSecrets):
    qd_publish_key: SecretStr


def sign(body: bytes, secret: SecretStr, ts: int) -> str:
    key = secret.get_secret_value().encode("utf-8")
    return "sha256=" + hmac.new(key, f"{ts}.".encode() + body, hashlib.sha256).hexdigest()


def signed_headers(body: bytes, key_id: str, key: SecretStr, ts: int) -> dict[str, str]:
    """The headers of one signed POST of `body` at unix second `ts`. Every retry must use a later `ts`: the api
    treats an identical POST in the same second as a replay."""
    if not KEY_ID_RE.fullmatch(key_id):
        raise ValueError("bad key id")
    if not TS_RE.fullmatch(str(ts)):
        raise ValueError("a timestamp is ten digits")
    return {"content-type": "application/json", TS_HEADER: str(ts), KEY_HEADER: key_id, SIG_HEADER: sign(body, key, ts)}


def verify(
    body: bytes, headers: Mapping[str, str], secrets: Mapping[str, SecretStr], now: float, max_skew_s: int = 300
) -> str:
    """The key id when `headers` carry a valid signature for `body` from a known key within the time window;
    "" otherwise. `secrets` maps key id to key. Header names are matched case-insensitively."""
    try:
        h = {str(k).lower(): v for k, v in headers.items()}
        kid, ts_raw, sig = h.get(KEY_HEADER), h.get(TS_HEADER), h.get(SIG_HEADER)
        if not (isinstance(kid, str) and isinstance(ts_raw, str) and isinstance(sig, str)):
            return ""
        if not (KEY_ID_RE.fullmatch(kid) and TS_RE.fullmatch(ts_raw) and SIG_RE.fullmatch(sig)) or kid not in secrets:
            return ""
        ts = int(ts_raw)
        if abs(now - ts) > max_skew_s:
            return ""
        return kid if hmac.compare_digest(sign(body, secrets[kid], ts).encode("ascii"), sig.encode("ascii")) else ""
    except Exception:  # noqa: BLE001 — a malformed request is a refusal, never an error (review R5)
        return ""


@dataclass(frozen=True)
class SendResult:
    ok: bool
    code: str  # "http_200", "http_409", "http_503", "network_ReadTimeout", "body_too_large"


class Publisher:
    """Signed POSTs to one quantdesk-api URL."""

    def __init__(
        self,
        url: str,
        key_id: str,
        key: SecretStr,
        *,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        timeout_s: float = 20.0,
        proxy: str | None = None,
    ) -> None:
        if not KEY_ID_RE.fullmatch(key_id):
            raise ValueError("bad key id")
        self.url = https_url(url)
        self.key_id = key_id
        self._key = key
        quiet_http_logs()  # also for an injected client
        self._client = client or http_client(timeout_s, proxy)
        self._clock, self._sleep = clock, sleep
        self._last: tuple[str, int] = ("", 0)  # (sha256 of the body last signed, the second it was signed at)

    @classmethod
    def from_secrets(
        cls, url: str, key_id: str, secrets_dir: Path = SECRETS_DIR, proxy: str | None = None
    ) -> Publisher:
        return cls(url, key_id, PublishSecrets.load(secrets_dir).qd_publish_key, proxy=proxy)

    def headers(self, body: bytes) -> dict[str, str]:
        """Signed at the clock's second. Only a re-send of the SAME body is moved on, to `max(now, last + 1)`,
        because the api treats an identical POST in the same second as a replay; a different body is always signed
        at the clock's own second, so the timestamp never runs ahead of the clock (re-review N2)."""
        digest = hashlib.sha256(body).hexdigest()
        now = int(self._clock())
        last_digest, last_ts = self._last
        ts = max(now, last_ts + 1) if digest == last_digest else now
        self._last = (digest, ts)
        return signed_headers(body, self.key_id, self._key, ts)

    def send(self, body: bytes, tries: int = 3, deadline: float | None = None) -> SendResult:
        """POST `body`, re-signed on every try. `deadline` (on `clock`): never start a wait that ends after it."""
        if len(body) > MAX_BODY:
            return SendResult(False, "body_too_large")
        code = "unknown"
        for i in range(max(1, tries)):
            try:
                r = self._client.post(self.url, content=body, headers=self.headers(body))
                code = f"http_{r.status_code}"
                if 200 <= r.status_code < 300:
                    return SendResult(True, code)
                if 300 <= r.status_code < 400 or r.status_code in FINAL_STATUSES:
                    return SendResult(r.status_code == 409, code)  # a redirect is refused, not followed
            except httpx.HTTPError as e:
                code = "network_" + re.sub(r"[^A-Za-z0-9]", "", e.__class__.__name__)[:40]
            wait = float(2 ** (i + 1))
            if i == tries - 1 or (deadline is not None and self._clock() + wait > deadline):
                break
            self._sleep(wait)
        return SendResult(False, code)
