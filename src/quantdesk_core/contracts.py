r"""Load and validate the JSON Schema contracts, and check them against their lock.

The schemas live in the repository's `contracts/` folder and ship inside the wheel as `quantdesk_core/_contracts`.
A mismatch between the files and `contracts.lock.json` is a `contract_mismatch` disarm reason: a service that finds
one must not trade.

Patterns (review R8). JSON Schema patterns are ECMA-262 regexes; production validates with ajv (`u` flag), where `$`
is the end of input and `\d` is ASCII. Python's `re` differs on both (`$` also matches before a final newline, `\d`
matches any Unicode digit). So the contracts spell digits `[0-9]` and end with `(?![\s\S])`, which means "end of
input" in both engines, and this module validates with an ASCII-only `pattern` keyword that also turns a trailing
`$` into `\Z`. `tests/parity/pattern_cases.json` holds every pattern's verdict on hostile inputs; the TypeScript
consumers run the same file through ajv with `node scripts/ajv_parity.mjs <path to ajv>` and must agree.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, validators
from jsonschema.exceptions import SchemaError, ValidationError

from quantdesk_core.errors import FailClosedError

LOCK_NAME = "contracts.lock.json"
NAMES = (
    "calendar",
    "control",
    "health",
    "ingest_journal",
    "ingest_options_edition",
    "ingest_radar",
    "intent",
    "order_event",
    "readiness",
    "snapshot",
    "snapshot_v1",
)


class ContractError(FailClosedError):
    """A document does not match its contract, or the contracts do not match their lock."""


@functools.cache
def compile_pattern(pattern: str) -> re.Pattern[str]:
    r"""A schema pattern as Python must run it to agree with ajv: ASCII classes, and a trailing `$` as `\Z`."""
    p = pattern[:-1] + r"\Z" if pattern.endswith("$") and not pattern.endswith(r"\$") else pattern
    return re.compile(p, re.ASCII)


def _ascii_pattern(_v: Any, pattern: str, instance: Any, _schema: Any) -> Iterator[ValidationError]:
    if isinstance(instance, str) and not compile_pattern(pattern).search(instance):
        yield ValidationError(f"does not match the pattern {pattern!r}")


_Validator: Any = validators.extend(Draft202012Validator, {"pattern": _ascii_pattern})  # type: ignore[no-untyped-call]


def contracts_dir() -> Path:
    """The installed bundle (`_contracts` in the wheel), or the repository's `contracts/` in a source checkout."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "_contracts", here.parent.parent / "contracts"):
        if (candidate / LOCK_NAME).is_file():
            return candidate
    raise ContractError("CONTRACT_MISMATCH", "contracts bundle not found")


def file_hashes(directory: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(directory.glob("*.schema.json"))}


def bundle_digest(files: dict[str, str]) -> str:
    lines = "".join(f"{name}  {digest}\n" for name, digest in sorted(files.items()))
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def lock_drift(directory: Path | None = None) -> list[str]:
    """Differences between the schema files and the lock; empty when they agree. The set of files must also be
    exactly the set of contracts this library knows (`NAMES`, review R19)."""
    d = directory or contracts_dir()
    try:
        lock = json.loads((d / LOCK_NAME).read_text(encoding="utf-8"))
        want = dict(lock["files"])
        bundle = lock["bundle_sha256"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        return [f"lock unreadable ({e.__class__.__name__})"]
    have = file_hashes(d)
    out = [f"{n}: not in the lock" for n in sorted(have.keys() - want.keys())]
    out += [f"{n}: missing" for n in sorted(want.keys() - have.keys())]
    out += [f"{n}: sha256 differs" for n in sorted(have.keys() & want.keys()) if have[n] != want[n]]
    if bundle != bundle_digest(want):
        out.append("bundle_sha256 differs")
    expected = {f"{n}.schema.json" for n in NAMES}
    out += [f"{n}: a known contract is missing" for n in sorted(expected - have.keys())]
    out += [f"{n}: not a known contract" for n in sorted(have.keys() - expected)]
    return out


def assert_lock(directory: Path | None = None) -> str:
    """Raise ContractError on any drift; return the bundle digest (what a service reports in its health)."""
    d = directory or contracts_dir()
    problems = lock_drift(d)
    if problems:
        raise ContractError("CONTRACT_MISMATCH", "; ".join(problems))
    return bundle_digest(file_hashes(d))


@functools.cache
def schema(name: str) -> dict[str, Any]:
    if name not in NAMES:
        raise ContractError("CONTRACT_UNKNOWN", name)
    try:
        data = json.loads((contracts_dir() / f"{name}.schema.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ContractError("CONTRACT_MISMATCH", f"{name} unreadable ({e.__class__.__name__})") from e
    if not isinstance(data, dict):
        raise ContractError("CONTRACT_MISMATCH", f"{name} is not an object")
    return data


@functools.cache
def validator(name: str) -> Any:
    s = schema(name)
    try:
        Draft202012Validator.check_schema(s)
    except SchemaError as e:
        raise ContractError("CONTRACT_INVALID", name) from e
    return _Validator(s)


def _cross_field(name: str, doc: object) -> list[str]:
    """Rules JSON Schema cannot state, run beside it. order_event (0.4.0): `reason_code` is `reason_codes[0]` when
    both are there. A reader that only runs the schema (ajv) checks the shape, not this."""
    if name != "order_event" or not isinstance(doc, dict):
        return []
    codes, code = doc.get("reason_codes"), doc.get("reason_code")
    if isinstance(codes, list) and codes and isinstance(code, str) and code != codes[0]:
        return ["$.reason_codes: first"]
    return []


def errors(name: str, doc: object) -> list[str]:
    """Every way `doc` breaks contract `name`, as JSON paths with the failing keyword (never the values)."""
    found = [f"{e.json_path}: {e.validator}" for e in validator(name).iter_errors(doc)]
    return sorted(found + _cross_field(name, doc))


def validate(name: str, doc: object) -> None:
    problems = errors(name, doc)
    if problems:
        raise ContractError("CONTRACT_VIOLATION", f"{name}: " + "; ".join(problems[:10]))
