"""Environment, hosts and secrets: the one place each is defined.

  * `Environment` has exactly one value, `live`. There is no paper profile, no simulator and no dry-run switch in
    anything that ships (brief rule 1); paper work happens in trading-lab-research, never here.
  * Every broker host lives in `HOSTS` and nowhere else (audit M1). `base_url_for(env)` is how code finds one.
  * Secrets are read only from files under `/run/secrets/` (compose file secrets). Environment variables and dotenv
    files are never read for them, whatever their names: `FileSecrets` lists no source but the secret files.

No function here prints, logs or returns a secret except as a `SecretStr`.
"""

from __future__ import annotations

import enum
import re
from pathlib import Path
from typing import Any, Final, Self
from urllib.parse import urlsplit

from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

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
HOSTS: Final[dict[Environment, dict[Host, str]]] = {
    Environment.LIVE: {
        Host.TRADING: "https://api.alpaca.markets",
        Host.TRADING_STREAM: "wss://api.alpaca.markets/stream",
        Host.DATA: "https://data.alpaca.markets",
        Host.DATA_STREAM_SIP: "wss://stream.data.alpaca.markets/v2/sip",
        Host.DATA_STREAM_OPRA: "wss://stream.data.alpaca.markets/v1beta1/opra",
    },
}


def https_origin(url: str) -> str:
    """`url` when it is a plain https origin (no user part, query or fragment); ValueError otherwise."""
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname or p.username or p.password or p.query or p.fragment:
        raise ValueError("not a plain https URL")
    return url.rstrip("/")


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
    except OSError as e:
        raise ConfigError("SECRET_UNREADABLE", name) from e
    if not value:
        raise ConfigError("SECRET_EMPTY", name)
    return SecretStr(value)
