"""Environment, hosts and secrets: the one place each is defined.

  * `Environment` has exactly one value, `live`. There is no paper profile, no simulator and no dry-run switch in
    anything that ships (brief rule 1); paper work happens in trading-lab-research, never here.
  * Every broker host lives in `HOSTS` and nowhere else (audit M1). `base_url_for(env)` is how code finds one.
  * Secrets are read only from files under `/run/secrets/` (compose file secrets). Environment variables and dotenv
    files are never read for them, whatever their names: `FileSecrets` lists no source but the secret files.

No function here prints, logs or returns a secret except as a `SecretStr`.

HTTP clients: every client core builds comes from `http_client`, with `trust_env=False` (no proxy, CA bundle or
netrc from the environment), `follow_redirects=False`, and the httpx/httpcore loggers held at WARNING so a URL that
carries a key (a healthchecks ping) never reaches a log. The egress proxy is the one network input, and the caller
passes it explicitly (`proxy=`), validated by `internal_proxy_url`.
"""

from __future__ import annotations

import enum
import logging
import re
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Self
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict
from pydantic_settings.exceptions import SettingsError

from quantdesk_core.errors import FailClosedError

SECRETS_DIR: Final = Path("/run/secrets")
_SECRET_NAME: Final = re.compile(r"qd_[a-z0-9_]{1,60}")


class ConfigError(FailClosedError):
    """Configuration that cannot be trusted: an unknown environment, a missing or unreadable secret."""


class Environment(enum.StrEnum):
    LIVE = "live"


def parse_environment(value: object) -> Environment:
    """`live`, exactly. Anything else (`paper`, `Live`, blank) raises: there is no other environment."""
    if value != Environment.LIVE.value:
        raise ConfigError("ENV_UNKNOWN")
    return Environment.LIVE


@enum.unique
class Host(enum.StrEnum):
    TRADING = "trading"
    TRADING_STREAM = "trading_stream"
    DATA = "data"
    DATA_STREAM_SIP = "data_stream_sip"
    DATA_STREAM_OPRA = "data_stream_opra"


# The broker's live endpoints (Alpaca). The only place a broker host appears in this library.
# Read-only at both levels, so no importer can retarget a live host at runtime (review R17).
HOSTS: Final = MappingProxyType(
    {
        Environment.LIVE: MappingProxyType(
            {
                Host.TRADING: "https://api.alpaca.markets",
                Host.TRADING_STREAM: "wss://api.alpaca.markets/stream",
                Host.DATA: "https://data.alpaca.markets",
                Host.DATA_STREAM_SIP: "wss://stream.data.alpaca.markets/v2/sip",
                Host.DATA_STREAM_OPRA: "wss://stream.data.alpaca.markets/v1beta1/opra",
            }
        ),
    }
)
_LABEL: Final = re.compile(r"[a-z][a-z0-9-]{0,62}", re.ASCII)
_RESERVED_LABELS: Final = frozenset({"localhost", "metadata", "host-gateway", "ip6-localhost", "ip6-loopback"})


def https_url(url: str) -> str:
    """`url` when it is plain https with a host (a path is allowed; no user part, query or fragment)."""
    p = urlsplit(url) if isinstance(url, str) else None
    if p is None or p.scheme != "https" or not p.hostname or p.username or p.password or p.query or p.fragment:
        raise ValueError("not a plain https URL")
    return url.rstrip("/")


def https_origin(url: str) -> str:
    """`url` when it is an https origin: scheme, host and optional port, nothing else (review R18)."""
    u = https_url(url)
    if urlsplit(u).path not in ("", "/"):
        raise ValueError("an origin has no path")
    return u


def internal_label(host: object) -> str:
    """`host` when it is one DNS label naming a service on the internal network: starts with a letter (so never a
    numeric or hex IP), lower case, and not a name the container's resolver maps to the host or loopback
    (`localhost`, `metadata`, `host-gateway`, `ip6-localhost`, `ip6-loopback`; reviews R12). ValueError otherwise."""
    if not isinstance(host, str) or not _LABEL.fullmatch(host) or host in _RESERVED_LABELS:
        raise ValueError("not an internal service name")
    return host


def internal_proxy_url(url: str) -> str:
    """The egress proxy: `http://<service label>:<port>` and nothing else."""
    p = urlsplit(url) if isinstance(url, str) else None
    if p is None or p.scheme != "http" or p.username or p.password or p.query or p.fragment or p.path not in ("", "/"):
        raise ValueError("not an internal proxy URL")
    internal_label(p.hostname)
    if p.port is None:
        raise ValueError("a proxy needs a port")
    return url.rstrip("/")


def quiet_http_logs() -> None:
    """Hold httpx and httpcore at WARNING: their INFO and DEBUG lines print request URLs, and a healthchecks URL
    holds its ping key (review R6)."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def http_transport(proxy: str | None = None) -> httpx.HTTPTransport:
    """The network transport core uses: no environment, and the egress proxy only when it is passed explicitly."""
    return httpx.HTTPTransport(trust_env=False, proxy=internal_proxy_url(proxy) if proxy is not None else None)


def http_client(
    timeout_s: float, proxy: str | None = None, transport: httpx.BaseTransport | None = None
) -> httpx.Client:
    """The one way core builds an HTTP client: no environment, no redirects, quiet logs (reviews R6, R7).
    `transport` replaces the network transport (a wrapper of `http_transport`, or a test's mock)."""
    quiet_http_logs()
    return httpx.Client(
        timeout=timeout_s,
        follow_redirects=False,
        trust_env=False,
        transport=transport or http_transport(proxy),
    )


def base_url_for(env: Environment, host: Host = Host.TRADING) -> str:
    """The URL for `host` in `env`. Raises ConfigError for anything that is not an Environment."""
    if not isinstance(env, Environment):
        raise ConfigError("ENV_UNKNOWN")
    return HOSTS[env][host]


class FileSecrets(BaseSettings):
    """Base for a service's secrets. Each field is one file, `<secrets_dir>/<field name>`; names start `qd_`.

    Load with `Subclass.load()` (or `load(secrets_dir=...)` in a test with a temporary folder). Only the files are a
    source: an environment variable or a `.env` file with the same name is ignored."""

    model_config = SettingsConfigDict(secrets_dir=str(SECRETS_DIR), extra="forbid", case_sensitive=True, frozen=True)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (file_secret_settings,)

    @classmethod
    def load(cls, secrets_dir: Path = SECRETS_DIR) -> Self:
        for name in cls.model_fields:
            if not _SECRET_NAME.fullmatch(name):
                raise ConfigError("SECRET_BAD_NAME", name)
        if not secrets_dir.is_dir():
            raise ConfigError("SECRET_DIR_MISSING")
        try:
            kwargs: dict[str, Any] = {"_secrets_dir": str(secrets_dir)}
            out = cls(**kwargs)
        except ValidationError as e:
            fields = sorted({str(err["loc"][0]) for err in e.errors() if err.get("loc")})
            raise ConfigError("SECRET_MISSING", ",".join(fields)) from None
        except (SettingsError, ValueError, OSError) as e:  # a secret file that is not UTF-8 (review R16)
            raise ConfigError("SECRET_UNREADABLE", e.__class__.__name__) from None
        empty = [n for n in cls.model_fields if _is_empty(getattr(out, n))]
        if empty:
            raise ConfigError("SECRET_EMPTY", ",".join(empty))
        return out


def _is_empty(v: object) -> bool:
    if isinstance(v, SecretStr):
        return not v.get_secret_value().strip()
    return isinstance(v, str) and not v.strip()


def read_secret(name: str, secrets_dir: Path = SECRETS_DIR) -> SecretStr:
    """One secret file, stripped of surrounding whitespace. Raises ConfigError when it is missing, empty, not a
    regular file, or the name is not a `qd_` secret name."""
    if not isinstance(name, str) or not _SECRET_NAME.fullmatch(name):
        raise ConfigError("SECRET_BAD_NAME")
    p = secrets_dir / name
    try:
        if p.is_symlink() or not p.is_file():
            raise ConfigError("SECRET_MISSING", name)
        value = p.read_text(encoding="utf-8").strip()
    except (OSError, ValueError) as e:  # UnicodeDecodeError is a ValueError
        raise ConfigError("SECRET_UNREADABLE", name) from e
    if not value:
        raise ConfigError("SECRET_EMPTY", name)
    return SecretStr(value)
