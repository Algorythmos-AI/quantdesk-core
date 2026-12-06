# Ported from trading-lab-research@96b66c09 src/wt/ops/hc.py; changes: ping key from a secret file only, no shadow role, httpx without redirects, scrubbed bodies.
"""Dead-man's-switch pings to healthchecks.io: the off-host check that pages when a job goes silent (#636).

    https://hc-ping.com/<ping key>/<slug>          success
    https://hc-ping.com/<ping key>/<slug>/fail     failure or refusal (a refusal exits 0 but is not a success)
    https://hc-ping.com/<ping key>/<slug>/start    started

The ping key is a secret file (`qd_hc_ping_key`). healthchecks.io takes it only in the URL path, but the key never
enters a URL string that httpx or this module can log or show (review R6, re-review residual): every request is
built with the placeholder `KEY_PLACEHOLDER` in the path, and a wrapping transport (`_KeyTransport`) swaps the real
key in on a copy of the request just before it goes on the wire. httpx logs the request it was given, so even an
application that raises the httpx loggers to DEBUG prints only the placeholder. The loggers are also held at
WARNING whenever a client is built, and `repr` of both classes leaves the key out.

Pings never raise and never block longer than the timeout. Bodies go through the page scrubber and say which host
sent them.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Final

import httpx
from pydantic import SecretStr

from quantdesk_core.config import SECRETS_DIR, FileSecrets, http_client, http_transport, https_origin
from quantdesk_core.sanitise import scrub

DEFAULT_BASE: Final = "https://hc-ping.com"
SIGNALS: Final = frozenset({"", "fail", "start", "log"})
SLUG_RE: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
BODY_MAX: Final = 2000
KEY_PLACEHOLDER: Final = "__qd_ping_key__"


class _KeyTransport(httpx.BaseTransport):
    """Puts the ping key into the path of a copy of each request, at the last moment before the wire."""

    def __init__(self, inner: httpx.BaseTransport, key: SecretStr) -> None:
        self._inner, self._key = inner, key

    def __repr__(self) -> str:
        return "_KeyTransport()"

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if not path.startswith(f"/{KEY_PLACEHOLDER}/"):
            raise httpx.UnsupportedProtocol("a healthchecks request without the key placeholder")
        real = httpx.Request(
            request.method,
            request.url.copy_with(path=path.replace(KEY_PLACEHOLDER, self._key.get_secret_value(), 1)),
            headers=request.headers,
            content=request.content,
            extensions=request.extensions,  # the client's timeout lives here: without it a ping never times out
        )
        return self._inner.handle_request(real)

    def close(self) -> None:
        self._inner.close()


class HcSecrets(FileSecrets):
    qd_hc_ping_key: SecretStr


class HealthChecks:
    def __init__(
        self,
        ping_key: SecretStr,
        host_id: str,
        base: str = DEFAULT_BASE,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 5.0,
        proxy: str | None = None,
    ) -> None:
        """`transport` replaces the network transport (tests pass a mock); the key transport always wraps it."""
        if not SLUG_RE.fullmatch(host_id):
            raise ValueError("host_id must be a slug")
        self.host_id = host_id
        self.base = https_origin(base)
        self._client = http_client(timeout_s, transport=_KeyTransport(transport or http_transport(proxy), ping_key))

    def __repr__(self) -> str:
        return f"HealthChecks(host_id={self.host_id!r}, base={self.base!r})"

    def _url(self, slug: str, signal: str) -> httpx.URL:
        parts = [KEY_PLACEHOLDER, slug] + ([signal] if signal else [])
        return httpx.URL(self.base).copy_with(path="/" + "/".join(parts))

    @classmethod
    def from_secrets(cls, host_id: str, secrets_dir: Path = SECRETS_DIR, proxy: str | None = None) -> HealthChecks:
        return cls(HcSecrets.load(secrets_dir).qd_hc_ping_key, host_id, proxy=proxy)

    def heartbeat_slug(self) -> str:
        return f"qd-host-{self.host_id}"

    def ping(self, slug: str, signal: str = "", body: str = "") -> bool:
        """True when healthchecks.io accepted the ping. Never raises."""
        if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug) or signal not in SIGNALS:
            return False
        text = scrub(f"host {self.host_id} {body}".strip())[:BODY_MAX]
        try:
            r = self._client.post(self._url(slug, signal), content=text.encode("utf-8"))
        except Exception:  # noqa: BLE001 — a ping must never be what breaks a job
            return False
        return 200 <= r.status_code < 300

    def ping_async(self, slug: str, signal: str = "", body: str = "") -> threading.Thread:
        """Fire and forget, for the trading loop."""
        t = threading.Thread(target=self.ping, args=(slug, signal, body), name="hc-ping", daemon=True)
        t.start()
        return t

    def heartbeat(self, body: str = "") -> bool:
        return self.ping(self.heartbeat_slug(), "", body)
