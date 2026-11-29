# Ported from trading-lab-research@96b66c09 src/wt/core/safety.py; changes: inverted for live: arming record checks, account allow/deny lists from config, fail-closed live flag (#715).
"""Arming and account checks for live trading. Every check fails closed.

Trading is off unless the owner arms it for one session (plan section 4). The gateway calls `assert_armed` before
every order; it raises `ArmingError` (codes only, never the account number) on any of:

  * no arming record, or one whose window has not started or has ended;
  * an environment that is not the record's (and the record's is always `live`);
  * an account that is denylisted, not allowlisted, not the one the record's `account_ref` names, or shaped like a
    broker paper account (production's paper accounts must never be traded from here).

The live flag (`parse_live_flag`, PR #715) can only ever say "off": unset, or exactly one of 0/false/no/off. Any other
value is an error, never "on". Arming, not a flag, is what lets trading start.

Account numbers come from a config file (`AccountPolicy.from_file`), never from code. Tests use made-up numbers.
"""

from __future__ import annotations

import datetime as dt
import enum
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final

from quantdesk_core import contracts
from quantdesk_core.clock import ET, parse_ts, require_aware
from quantdesk_core.config import Environment
from quantdesk_core.errors import FailClosedError

OFF_VALUES: Final = frozenset({"0", "false", "no", "off"})
# An arming covers one session: it ends on the New York day it was issued, by 16:30 ET (review R22). That is the
# outer bound core can check without a calendar. The calendar-aware cap (expires_at no later than that session's
# close, 13:00 on a half day, and no arming on a closed day) is enforced by quantdesk-execution's arming check,
# which holds the broker calendar.
ARM_LATEST_ET: Final = dt.time(16, 30)
PAPER_PREFIX: Final = "PA"  # the broker's paper account numbers start with this; never traded here
_ACCOUNT_NUMBER: Final = re.compile(r"[A-Z0-9]{6,20}")


class LiveFlagError(FailClosedError):
    """The live flag holds a value that is not plainly off."""


class ArmingError(FailClosedError):
    """Not armed, or armed for something else. No order may be sent."""


class AccountPolicyError(FailClosedError):
    """The account allow/deny configuration is missing, unreadable or contradictory."""


class DisarmReason(enum.StrEnum):
    """Why trading was disarmed. Each is also a `reason_code` in control.schema.json's disarm record."""

    LATCH = "LATCH"
    JOURNAL_FAILURE = "JOURNAL_FAILURE"
    RECONCILE_MISMATCH = "RECONCILE_MISMATCH"
    CLOCK_SKEW = "CLOCK_SKEW"
    ENTITLEMENT_LOST = "ENTITLEMENT_LOST"
    CONTRACT_MISMATCH = "CONTRACT_MISMATCH"
    OWNER = "OWNER"


class LiveFlag(enum.Enum):
    UNSET = "unset"
    OFF = "off"


def parse_live_flag(raw: str | None) -> LiveFlag:
    """UNSET (None or blank) or OFF (0, false, no, off, any case, surrounding spaces ignored). Any other value,
    "1", "true", "yes", "on" included, raises LiveFlagError: this flag never turns trading on (#715)."""
    if raw is None:
        return LiveFlag.UNSET
    if not isinstance(raw, str):
        raise LiveFlagError("LIVE_FLAG_INVALID")
    v = raw.strip().lower()
    if v == "":
        return LiveFlag.UNSET
    if v in OFF_VALUES:
        return LiveFlag.OFF
    raise LiveFlagError("LIVE_FLAG_INVALID", "only unset, 0, false, no or off are accepted")


def live_flag_from(environ: Mapping[str, str], name: str) -> LiveFlag:
    """`parse_live_flag` on `environ[name]`. The caller passes the mapping; this library never reads os.environ."""
    return parse_live_flag(environ.get(name))


def _normalise_account(number: object) -> str:
    if not isinstance(number, str):
        raise ArmingError("ACCOUNT_UNREADABLE")
    n = number.strip().upper()
    if not _ACCOUNT_NUMBER.fullmatch(n):
        raise ArmingError("ACCOUNT_UNREADABLE")
    return n


def mask_account(number: str) -> str:
    """For a log line only (never a page): the last three characters."""
    return f"acct…{number.strip()[-3:]}" if isinstance(number, str) and len(number.strip()) >= 3 else "acct…?"


@dataclass(frozen=True)
class AccountPolicy:
    """Which broker accounts may be traded. `allow` maps an account_ref to its account number; `deny` lists numbers
    that are never traded (production's paper accounts, for one). Both come from a file; nothing is hard-coded."""

    allow: Mapping[str, str]
    deny: frozenset[str]

    def __post_init__(self) -> None:
        try:
            allow = {str(k): _normalise_account(v) for k, v in self.allow.items()}
            deny = frozenset(_normalise_account(v) for v in self.deny)
        except ArmingError as e:
            raise AccountPolicyError("ACCOUNT_POLICY_INVALID", "an account number is malformed") from e
        if overlap := set(allow.values()) & deny:
            raise AccountPolicyError("ACCOUNT_POLICY_INVALID", f"{len(overlap)} account(s) both allowed and denied")
        if len(set(allow.values())) != len(allow):
            raise AccountPolicyError("ACCOUNT_POLICY_INVALID", "one account under two refs")
        object.__setattr__(self, "allow", allow)
        object.__setattr__(self, "deny", deny)

    @classmethod
    def from_file(cls, path: Path) -> AccountPolicy:
        """`{"allow": {"<account_ref>": "<number>", ...}, "deny": ["<number>", ...]}`. Missing or unreadable raises."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise AccountPolicyError("ACCOUNT_POLICY_UNREADABLE", e.__class__.__name__) from e
        if (
            not isinstance(data, dict)
            or set(data) != {"allow", "deny"}
            or not isinstance(data["allow"], dict)
            or not isinstance(data["deny"], list)
        ):
            raise AccountPolicyError("ACCOUNT_POLICY_INVALID", "expected exactly allow (object) and deny (list)")
        return cls(allow=data["allow"], deny=frozenset(data["deny"]))

    def violations(self, account_ref: str, account_number: object) -> list[str]:
        try:
            n = _normalise_account(account_number)
        except ArmingError:
            return ["ACCOUNT_UNREADABLE"]
        out = []
        if n in self.deny:
            out.append("ACCOUNT_DENYLISTED")
        if n.startswith(PAPER_PREFIX):
            out.append("ACCOUNT_IS_PAPER")
        expected = self.allow.get(account_ref)
        if expected is None:
            out.append("ACCOUNT_REF_NOT_ALLOWED")
        elif expected != n:
            out.append("ACCOUNT_MISMATCH")
        return out


def _usd(x: object) -> Decimal:
    if isinstance(x, bool) or not isinstance(x, int | float | str):
        raise ArmingError("ARM_INVALID", "an amount is not a number")
    try:
        d = Decimal(str(x))
    except InvalidOperation as e:
        raise ArmingError("ARM_INVALID", "an amount is not a number") from e
    if not d.is_finite() or d < 0:
        raise ArmingError("ARM_INVALID", "an amount is negative or not finite")
    return d


@dataclass(frozen=True)
class ArmingRecord:
    """The owner's arming for one session, as validated against control.schema.json (`type: arm`)."""

    account_ref: str
    env: Environment
    budgets_usd: Mapping[str, Decimal]
    per_trade_max_loss_usd: Decimal
    per_day_max_loss_usd: Decimal
    per_week_max_loss_usd: Decimal
    max_positions: int
    max_gross_usd: Decimal
    issued_at: dt.datetime
    expires_at: dt.datetime
    actor: str

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> ArmingRecord:
        """Validate `doc` against the control contract and build the record. Raises ArmingError on any problem."""
        if not isinstance(doc, Mapping) or doc.get("type") != "arm":
            raise ArmingError("ARM_INVALID", "not an arm record")
        problems = contracts.errors("control", dict(doc))
        if problems:
            raise ArmingError("ARM_INVALID", "; ".join(problems[:5]))
        engines = [b["engine"] for b in doc["budgets"]]
        if len(set(engines)) != len(engines):
            raise ArmingError("ARM_INVALID", "an engine has two budgets")
        try:
            issued, expires = parse_ts(doc["issued_at"]), parse_ts(doc["expires_at"])
        except FailClosedError as e:
            raise ArmingError("ARM_INVALID", "bad time") from e
        if not issued < expires:
            raise ArmingError("ARM_INVALID", "expires before it is issued")
        issued_ny, expires_ny = issued.astimezone(ET), expires.astimezone(ET)
        if expires_ny.date() != issued_ny.date() or expires_ny.timetz().replace(tzinfo=None) > ARM_LATEST_ET:
            raise ArmingError("ARM_INVALID", "an arming ends on the New York day it was issued, by 16:30 ET")
        rec = cls(
            account_ref=doc["account_ref"],
            env=Environment(doc["env"]),
            budgets_usd={b["engine"]: _usd(b["usd"]) for b in doc["budgets"]},
            per_trade_max_loss_usd=_usd(doc["per_trade_max_loss_usd"]),
            per_day_max_loss_usd=_usd(doc["per_day_max_loss_usd"]),
            per_week_max_loss_usd=_usd(doc["per_week_max_loss_usd"]),
            max_positions=int(doc["max_positions"]),
            max_gross_usd=_usd(doc["max_gross_usd"]),
            issued_at=issued,
            expires_at=expires,
            actor=doc["actor"],
        )
        if not rec.per_trade_max_loss_usd <= rec.per_day_max_loss_usd <= rec.per_week_max_loss_usd:
            raise ArmingError("ARM_INVALID", "per-trade <= per-day <= per-week loss limits")
        return rec

    def budget_for(self, engine: str) -> Decimal:
        """The engine's budget; zero (no entries) for an engine the owner did not list."""
        return self.budgets_usd.get(engine, Decimal(0))


def arming_violations(
    record: ArmingRecord | None, now: dt.datetime, account_number: object, env: object, policy: AccountPolicy
) -> list[str]:
    """Every reason `record` does not allow an order now; empty when it does."""
    if record is None:
        return ["NOT_ARMED"]
    out: list[str] = []
    try:
        n = require_aware(now)
    except FailClosedError:
        return ["CLOCK_NAIVE"]
    if n < record.issued_at:
        out.append("ARM_NOT_STARTED")
    if n >= record.expires_at:
        out.append("ARM_EXPIRED")
    if not isinstance(env, Environment) or env is not Environment.LIVE or record.env is not env:
        out.append("ENV_MISMATCH")
    out += policy.violations(record.account_ref, account_number)
    return out


def assert_armed(
    record: ArmingRecord | None, now: dt.datetime, account_number: object, env: object, *, policy: AccountPolicy
) -> None:
    """Raise ArmingError unless `record` arms `account_number` in `env` at `now`. Call before EVERY order.

    `account_number` is what the broker's account endpoint returned for the key in use, read fresh; `policy` maps the
    record's `account_ref` to the number the owner configured for it."""
    v = arming_violations(record, now, account_number, env, policy)
    if v:
        raise ArmingError(v)
