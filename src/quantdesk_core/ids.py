# Ported from trading-lab-research@96b66c09 src/wt/core/ids.py; changes: qd- intent ids derived from canonical terms, term comparison for duplicates (H3).
"""Intent ids, client order ids, canonical JSON and duplicate-term comparison.

An intent id is `qd-<engine>-<YYYYMMDD>-<16 hex>`. The hex is the sha256 of the engine, the date and the canonical
JSON of the intent's *terms* (every field except `intent_id` and `created_at`), so an engine that re-sends the same
decision gets the same id, and the gateway can recompute the id from what it was sent.

Duplicate detection (H3): when the gateway already holds an intent with the id it is sent, it compares the terms with
`compare_terms`. Any difference is a refusal, never a silent "already have it".

Client order ids add a leg letter and a sequence number to the intent id (`-e0` entry, `-p0` protect, `-x0` exit,
`-f0` flatten), so every send has its own id and a search of the broker's order history by the intent id as prefix
finds all of them (C1).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
from collections.abc import Mapping
from typing import Any, Final

from quantdesk_core.errors import FailClosedError

PREFIX: Final = "qd"
ENGINE_RE: Final = re.compile(r"[a-z][a-z0-9_]{1,23}")
INTENT_ID_RE: Final = re.compile(r"qd-([a-z][a-z0-9_]{1,23})-([0-9]{8})-([0-9a-f]{16})", re.ASCII)
CLIENT_ORDER_ID_RE: Final = re.compile(
    r"(qd-[a-z][a-z0-9_]{1,23}-[0-9]{8}-[0-9a-f]{16})-([epxf])(0|[1-9][0-9]{0,2})", re.ASCII
)
LEGS: Final = {"entry": "e", "protect": "p", "exit": "x", "flatten": "f"}
VOLATILE: Final = frozenset({"intent_id", "created_at"})  # not terms: excluded from the id and from comparison
_INT_FLOAT_MAX: Final = 2**53


class IdError(FailClosedError):
    """An id or a document that cannot be made canonical."""


def _norm(x: object, path: str) -> Any:
    """`x` reduced to the canonical JSON value set. Raises IdError for anything else: NaN, infinity, bytes, sets,
    Decimals, datetimes and non-string keys have more than one honest JSON spelling, so none is guessed."""
    if x is None or isinstance(x, bool | str):
        return x
    if isinstance(x, int):
        return x
    if isinstance(x, float):
        if not math.isfinite(x):
            raise IdError("ID_NOT_CANONICAL", f"{path or '$'}: not a finite number")
        if x.is_integer() and abs(x) < _INT_FLOAT_MAX:
            return int(x)  # 5.0 and 5, and -0.0 and 0, are one value (JSON readers agree)
        return x
    if isinstance(x, Mapping):
        out: dict[str, Any] = {}
        for k, v in x.items():
            if not isinstance(k, str):
                raise IdError("ID_NOT_CANONICAL", f"{path or '$'}: a key that is not a string")
            out[k] = _norm(v, f"{path}.{k}")
        return out
    if isinstance(x, list | tuple):
        return [_norm(v, f"{path}[{i}]") for i, v in enumerate(x)]
    raise IdError("ID_NOT_CANONICAL", f"{path or '$'}: type {type(x).__name__} has no canonical JSON form")


def canonical_json(obj: object) -> str:
    """One spelling for one value: sorted keys, no spaces, UTF-8 text, no NaN, integral floats as integers."""
    return json.dumps(_norm(obj, ""), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def intent_terms(intent: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of an intent that define what it asks for (everything but VOLATILE)."""
    return {k: v for k, v in intent.items() if k not in VOLATILE}


def _engine(engine: str) -> str:
    if not isinstance(engine, str) or not ENGINE_RE.fullmatch(engine):
        raise IdError("ID_BAD_ENGINE")
    return engine


def intent_id(engine: str, date: dt.date, canonical_intent_json: str) -> str:
    """`qd-<engine>-<YYYYMMDD>-<16 hex>` for the canonical JSON of an intent's terms.

    `canonical_intent_json` must already be canonical (what `canonical_json(intent_terms(intent))` returns): a
    different spelling of the same terms would give a different id, so it is refused rather than re-spelled."""
    _engine(engine)
    if isinstance(date, dt.datetime) or not isinstance(date, dt.date):
        raise IdError("ID_BAD_DATE", "a date, not a datetime")
    try:
        respelled = canonical_json(json.loads(canonical_intent_json))
    except (TypeError, ValueError) as e:
        raise IdError("ID_NOT_CANONICAL", "not JSON") from e
    if respelled != canonical_intent_json:
        raise IdError("ID_NOT_CANONICAL", "terms are not in canonical form")
    day = date.strftime("%Y%m%d")
    h = hashlib.sha256(f"{engine}|{day}|{canonical_intent_json}".encode()).hexdigest()[:16]
    return f"{PREFIX}-{engine}-{day}-{h}"


def intent_id_for(intent: Mapping[str, Any], date: dt.date) -> str:
    """The id `intent` must carry: derived from its engine, `date` (the New York session date) and its terms."""
    return intent_id(str(intent.get("engine", "")), date, canonical_json(intent_terms(intent)))


def parse_intent_id(value: str) -> tuple[str, dt.date, str]:
    """(engine, date, hash) of a well-formed intent id; IdError otherwise."""
    m = INTENT_ID_RE.fullmatch(value) if isinstance(value, str) else None
    if m is None:
        raise IdError("ID_MALFORMED")
    try:
        day = dt.datetime.strptime(m.group(2), "%Y%m%d").date()  # noqa: DTZ007 — a calendar date, no time part
    except ValueError as e:
        raise IdError("ID_MALFORMED", "bad date") from e
    return m.group(1), day, m.group(3)


def verify_intent_id(intent: Mapping[str, Any], session_date: dt.date | None = None) -> str:
    """Recompute the id from the intent's own terms and the date in its id; raise unless they agree. With
    `session_date` (today's New York session), an id dated any other day is refused too (review R21).

    The id covers every term, `risk.decision_ts` and `decision_price` included: an engine must persist a decision
    and re-send it unchanged after a restart, or the gateway sees a new intent. The gateway keeps its own second
    duplicate key (engine, symbol, kind, session) for that case."""
    given = intent.get("intent_id")
    if not isinstance(given, str):
        raise IdError("ID_MALFORMED")
    engine, day, _ = parse_intent_id(given)
    if session_date is not None and day != session_date:
        raise IdError("ID_DATE_MISMATCH")
    if engine != intent.get("engine"):
        raise IdError("ID_ENGINE_MISMATCH")
    if intent_id_for(intent, day) != given:
        raise IdError("ID_TERMS_MISMATCH")
    return given


def client_order_id(intent_id_value: str, kind: str, seq: int) -> str:
    """The broker's client_order_id for send number `seq` of leg `kind` (entry, protect, exit, flatten)."""
    parse_intent_id(intent_id_value)
    if kind not in LEGS:
        raise IdError("ID_BAD_LEG")
    if isinstance(seq, bool) or not isinstance(seq, int) or not 0 <= seq <= 999:
        raise IdError("ID_BAD_SEQ")
    return f"{intent_id_value}-{LEGS[kind]}{seq}"


def is_ours(client_order_id_value: str | None, engine: str | None = None) -> bool:
    """True for a well-formed QuantDesk client order id (of `engine`, when given). Anything else is not adopted (C5)."""
    if not isinstance(client_order_id_value, str):
        return False
    m = CLIENT_ORDER_ID_RE.fullmatch(client_order_id_value)
    if m is None:
        return False
    try:
        own_engine = parse_intent_id(m.group(1))[0]  # also refuses an impossible date (review R20)
    except IdError:
        return False
    return engine is None or own_engine == engine


def _diff(a: Any, b: Any, path: str, out: list[str]) -> None:
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(a.keys() | b.keys()):
            sub = f"{path}.{k}" if path else k
            if k not in a or k not in b:
                out.append(sub)
            else:
                _diff(a[k], b[k], sub, out)
        return
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(path or "$")
            return
        for i, (x, y) in enumerate(zip(a, b, strict=True)):
            _diff(x, y, f"{path}[{i}]", out)
        return
    if type(a) is not type(b) and not (isinstance(a, int | float) and isinstance(b, int | float)):
        out.append(path or "$")  # True vs 1, "1" vs 1, None vs 0: different terms
        return
    if isinstance(a, bool) != isinstance(b, bool) or a != b:
        out.append(path or "$")


def compare_terms(a: Mapping[str, Any], b: Mapping[str, Any]) -> list[str]:
    """Dotted paths at which two intents' terms differ; empty when they ask for the same thing (H3).

    `intent_id` and `created_at` are ignored: a re-send carries a later `created_at`. Both are normalised first, so
    5 and 5.0, or key order, are not differences; True and 1 are."""
    out: list[str] = []
    _diff(_norm(intent_terms(a), ""), _norm(intent_terms(b), ""), "", out)
    return out
