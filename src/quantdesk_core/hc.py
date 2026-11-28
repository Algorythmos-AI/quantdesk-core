# Ported from trading-lab-research@96b66c09 src/wt/ops/hc.py; changes: ping key from a secret file only, no shadow role, httpx without redirects, scrubbed bodies.
"""Dead-man's-switch pings to healthchecks.io: the off-host check that pages when a job goes silent (#636).

    https://hc-ping.com/<ping key>/<slug>          success
    https://hc-ping.com/<ping key>/<slug>/fail     failure or refusal (a refusal exits 0 but is not a success)
    https://hc-ping.com/<ping key>/<slug>/start    started

The ping key is a secret file (`qd_hc_ping_key`). healthchecks.io takes it only in the URL path, so the URL is built
as an `httpx.URL` at the moment of sending and is never put in a string this module logs or raises; the client comes
from `config.http_client`, which holds the httpx loggers (which print request URLs) at WARNING (review R6). Pings never raise and never block longer than the timeout. Bodies
go through the page scrubber and say which host sent them.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Final

import httpx
from pydantic import SecretStr

from quantdesk_core.config import SECRETS_DIR, FileSecrets, http_client, https_origin
from quantdesk_core.sanitise import scrub

DEFAULT_BASE: Final = "https://hc-ping.com"
SIGNALS: Final = frozenset({"", "fail", "start", "log"})
SLUG_RE: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
BODY_MAX: Final = 2000


class HcSecrets(FileSecrets):
    qd_hc_ping_key: SecretStr


class HealthChecks:
    def __init__(
        self,
        ping_key: SecretStr,
        host_id: str,
        base: str = DEFAULT_BASE,
        *,
        client: httpx.Client | None = None,
        timeout_s: float = 5.0,
        proxy: str | None = None,
    ) -> None:
        if not SLUG_RE.fullmatch(host_id):
            raise ValueError("host_id must be a slug")
        self._key = ping_key
        self.host_id = host_id
        self.base = https_origin(base)
        self._client = client or http_client(timeout_s, proxy)

    def __repr__(self) -> str:
        return f"HealthChecks(host_id={self.host_id!r}, base={self.base!r})"

    def _url(self, slug: str, signal: str) -> httpx.URL:
        parts = [self._key.get_secret_value(), slug] + ([signal] if signal else [])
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
