from __future__ import annotations

import datetime as dt
import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

import contracts_hash
from quantdesk_core import contracts
from quantdesk_core.contracts import ContractError, assert_lock, lock_drift
from quantdesk_core.ids import intent_id_for
from tests.unit.helpers import arm_doc, intent_doc

DIR = Path(__file__).resolve().parents[2] / "contracts"
OWN = ("calendar", "control", "health", "intent", "order_event", "readiness", "snapshot", "snapshot_v1")
INGEST = {
    "ingest_radar": "stocksdelta/radar",
    "ingest_options_edition": "stocksdelta/options",
    "ingest_journal": "stocksdelta/journal",
}


def _nodes(n: Any, path: str = "#") -> Iterator[tuple[str, dict[str, Any]]]:
    if isinstance(n, dict):
        yield path, n
        for k, v in n.items():
            yield from _nodes(v, f"{path}/{k}")
    elif isinstance(n, list):
        for i, v in enumerate(n):
            yield from _nodes(v, f"{path}/{i}")


# ---- the bundle --------------------------------------------------------------------------------------------------


def test_contract_files_match_the_lock() -> None:
    assert lock_drift(DIR) == []
    assert contracts_hash.drift(DIR) == []
    assert assert_lock(DIR) == contracts_hash.build_lock(DIR)["bundle_sha256"]
    assert sorted(p.name.removesuffix(".schema.json") for p in DIR.glob("*.schema.json")) == sorted(contracts.NAMES)


def test_lock_check_catches_any_drift(tmp_path: Path) -> None:
    d = tmp_path / "c"
    shutil.copytree(DIR, d)
    p = d / "intent.schema.json"
    p.write_bytes(p.read_bytes() + b" ")
    assert "intent.schema.json: sha256 differs" in lock_drift(d)
    assert contracts_hash.main(["--check", str(d)]) == 1
    (d / "extra.schema.json").write_text("{}")
    assert any("not in the lock" in x for x in lock_drift(d))
    with pytest.raises(ContractError) as e:
        assert_lock(d)
    assert e.value.codes == ("CONTRACT_MISMATCH",)
    assert contracts_hash.main(["--write", str(d)]) == 0
    assert contracts_hash.main(["--check", str(d)]) == 0


@pytest.mark.parametrize("name", contracts.NAMES)
def test_every_schema_is_valid_draft_2020_12_with_an_id(name: str) -> None:
    s = contracts.schema(name)
    Draft202012Validator.check_schema(s)
    assert s["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert s["$id"] == f"https://schemas.algorythmos.com/quantdesk/{name}.schema.json"
    nodes = list(_nodes(s))
    assert not any("definitions" in n for _, n in nodes)
    assert not any(str(n.get("$ref", "")).startswith("#/definitions") for _, n in nodes)


@pytest.mark.parametrize("name", contracts.NAMES)
def test_every_object_is_closed(name: str) -> None:
    open_objects = [
        p
        for p, n in _nodes(contracts.schema(name))
        if (n.get("type") == "object" or (isinstance(n.get("type"), list) and "object" in n["type"]))
        and n.get("additionalProperties") is not False
    ]
    assert open_objects == []


@pytest.mark.parametrize("name", ["snapshot", "snapshot_v1"])
def test_snapshot_has_no_free_text(name: str) -> None:
    free = [
        p
        for p, n in _nodes(contracts.schema(name))
        if (n.get("type") == "string" or (isinstance(n.get("type"), list) and "string" in n["type"]))
        and not ({"pattern", "enum", "const"} & n.keys())
    ]
    assert free == []
    names = {k for _, n in _nodes(contracts.schema(name)) for k in n.get("properties", {})}
    assert not names & {"headline", "headlines", "note", "notes", "text", "message", "summary", "why", "title"}


def test_shared_definitions_are_identical_across_contracts() -> None:
    seen: dict[str, tuple[str, Any]] = {}
    for name in OWN:
        for key, d in contracts.schema(name).get("$defs", {}).items():
            if key in seen:
                assert seen[key][1] == d, f"{key} differs between {seen[key][0]} and {name}"
            else:
                seen[key] = (name, d)


@pytest.mark.parametrize(("name", "const"), INGEST.items())
def test_ingest_copies_keep_the_production_document_shape(name: str, const: str) -> None:
    s = contracts.schema(name)
    assert s["properties"]["schema"]["const"] == const
    assert "Ported from trading-lab-research@96b66c09" in s["$comment"]


# ---- examples ----------------------------------------------------------------------------------------------------


def _intent(**over: Any) -> dict[str, Any]:
    d = intent_doc(**over)
    return {**d, "intent_id": intent_id_for(d, dt.date(2026, 12, 1))}


def test_intent_examples() -> None:
    assert contracts.errors("intent", _intent()) == []
    option = _intent(
        asset_class="option",
        occ="ABCD261218C00200000",
        qty=1,
        order={"type": "stop_limit", "limit_price": 1.2, "stop_price": 1.25, "tif": "day", "ttl_s": 20},
    )
    assert contracts.errors("intent", option) == []
    flatten = _intent(
        kind="flatten",
        side="sell",
        protection=None,
        order={"type": "market", "limit_price": None, "stop_price": None, "tif": "day", "ttl_s": None},
    )
    assert contracts.errors("intent", flatten) == []


@pytest.mark.parametrize(
    "over",
    [
        {"account_ref": "PA12345678"},
        {"account_ref": "live-1234"},
        {"asset_class": "option"},  # an option needs its occ
        {"occ": "ABCD261218C00200000"},  # a stock has none
        {"protection": None},  # an entry is always protected
        {"order": {"type": "market", "limit_price": None, "stop_price": None, "tif": "day", "ttl_s": None}},
        {"order": {"type": "limit", "limit_price": None, "stop_price": None, "tif": "day", "ttl_s": 30}},
        {"reason_code": "free text reason"},
        {"qty": 0},
        {"qty": 1.5},
        {"created_at": "2026-12-01T14:31:01"},
        {"intent_id": "wt-gap-20261201-0123456789ab"},
        {"note": "x"},
    ],
)
def test_intent_rejects(over: dict[str, Any]) -> None:
    assert contracts.errors("intent", {**_intent(), **over}) != []


def _event(**over: Any) -> dict[str, Any]:
    iid = _intent()["intent_id"]
    d = {
        "schema": "quantdesk/order_event@1",
        "event": "fill",
        "seq": 7,
        "intent_id": iid,
        "engine": "gap_hunter",
        "account_ref": "live-main",
        "client_order_id": f"{iid}-e0",
        "broker_order_id": "b1c2d3e4-0000-4000-8000-1",
        "broker_status": "filled",
        "qty_filled": 10,
        "avg_price": 10.24,
        "reason_code": None,
        "raw": json.dumps({"status": "filled", "anything": {"nested": [1, 2]}}),
        "ts": "2026-12-01T14:31:02+00:00",
    }
    d.update(over)
    return d


def test_order_event_examples_and_rules() -> None:
    assert contracts.errors("order_event", _event()) == []
    assert contracts.errors("order_event", _event(event="sent", qty_filled=None, avg_price=None)) == []
    assert contracts.errors("order_event", _event(qty_filled=0)) != []
    assert contracts.errors("order_event", _event(event="rejected", reason_code=None)) != []
    assert contracts.errors("order_event", _event(raw={"status": "filled"})) != []
    assert contracts.errors("order_event", _event(event="filled")) != []


def test_control_examples() -> None:
    ts = "2026-12-01T15:00:00+00:00"
    good = [
        arm_doc(),
        {
            "schema": "quantdesk/control@1",
            "type": "disarm",
            "account_ref": "live-main",
            "reason_code": "CLOCK_SKEW",
            "actor": "gateway",
            "ts": ts,
        },
        {
            "schema": "quantdesk/control@1",
            "type": "kill",
            "state": 3,
            "scope": "root",
            "engine": None,
            "actor": "owner",
            "reason_code": "OWNER_KILL",
            "ts": ts,
        },
        {
            "schema": "quantdesk/control@1",
            "type": "kill_clear",
            "scope": "engine",
            "engine": "gap_hunter",
            "actor": "owner",
            "reason_code": "RESUME",
            "ts": ts,
        },
        {
            "schema": "quantdesk/control@1",
            "type": "lease",
            "account_ref": "live-main",
            "holder": "gateway-1",
            "token": 42,
            "expires_at": ts,
        },
    ]
    for doc in good:
        assert contracts.errors("control", doc) == [], doc["type"]
    assert contracts.errors("control", arm_doc(env="paper")) == []  # D-032
    bad = [
        arm_doc(env="sandbox"),
        arm_doc(env="Paper"),
        {**good[1], "reason_code": "SOMETHING"},
        {**good[2], "state": 4},
        {**good[2], "scope": "engine", "engine": None},
        {**good[2], "scope": "root", "engine": "gap_hunter"},
        {**good[3], "reason_code": ""},
        {**good[4], "token": 0},
        {**good[4], "extra": True},
    ]
    for doc in bad:
        assert contracts.errors("control", doc) != [], doc


def test_snapshot_and_health_examples() -> None:
    iid = _intent()["intent_id"]
    snap: dict[str, Any] = {
        "schema": "quantdesk/snapshot@2",
        "env": "live",
        "as_of": "2026-12-01T15:00:00+00:00",
        "account_ref": "live-main",
        "armed": True,
        "arm_expires_at": "2026-12-01T21:00:00+00:00",
        "kill_state": 0,
        "engines": [
            {
                "engine": "gap_hunter",
                "armed": True,
                "kill_state": 0,
                "budget_usd": 500,
                "used_usd": 102.4,
                "left_usd": 397.6,
                "latches": [],
                "positions": [
                    {
                        "asset_class": "stock",
                        "symbol": "ABCD",
                        "occ": None,
                        "qty": 10,
                        "avg_price": 10.24,
                        "protected_at_broker": True,
                        "stop_order_ids": ["b1c2"],
                    }
                ],
                "working_orders": [
                    {
                        "client_order_id": f"{iid}-p0",
                        "broker_order_id": "b1c2",
                        "kind": "protect",
                        "side": "sell",
                        "type": "stop",
                        "qty": 10,
                        "limit_price": None,
                        "stop_price": 9.8,
                        "broker_status": "new",
                    }
                ],
                "health": {"status": "ok", "codes": []},
                "slo": {"order_ack_p95_ms": 180, "journal_lag_ms": 3, "quote_age_ms": 400, "heartbeat_age_s": 1},
            }
        ],
    }
    assert contracts.errors("snapshot", snap) == []
    snap["engines"][0]["positions"][0]["note"] = "headline text"
    assert contracts.errors("snapshot", snap) != []
    health = {
        "schema": "quantdesk/health@1",
        "service": "quantdesk-core",
        "version": "0.1.0",
        "contracts_sha256": assert_lock(DIR),
        "status": "ok",
        "checks": [{"name": "journal", "status": "ok", "code": None, "observed_at": "2026-12-01T15:00:00Z"}],
        "ts": "2026-12-01T15:00:00Z",
    }
    assert contracts.errors("health", health) == []
    assert contracts.errors("health", {**health, "status": "fine"}) != []


def test_validate_raises_with_paths_not_values() -> None:
    with pytest.raises(ContractError) as e:
        contracts.validate("intent", {**_intent(), "account_ref": "secret-number-9999"})
    assert "9999" not in str(e.value)
    with pytest.raises(ContractError):
        contracts.schema("nope")


# ---- cancel intents and cancel_refused ---------------------------------------------------------------------------


def _cancel(**over: Any) -> dict[str, Any]:
    target = _intent()["intent_id"]
    d = intent_doc(kind="cancel", side="sell", target_intent_id=target, reason_code="STALE_ENTRY")
    for k in ("order", "qty", "protection"):
        d.pop(k)
    d.update(over)
    return {**d, "intent_id": intent_id_for(d, dt.date(2026, 12, 1))}


def test_cancel_intent_is_valid_without_order_qty_or_protection() -> None:
    assert contracts.errors("intent", _cancel()) == []


@pytest.mark.parametrize(
    "change",
    [
        {"drop": "target_intent_id"},
        {"set": {"target_intent_id": "qd-gap_hunter-20261201-xyz"}},
        {"set": {"target_intent_id": None}},
        {"set": {"qty": 10}},
        {"set": {"protection": None}},
        {"set": {"order": {"type": "limit", "limit_price": 1.0, "stop_price": None, "tif": "day", "ttl_s": 30}}},
    ],
)
def test_cancel_intent_rejects(change: dict[str, Any]) -> None:
    d = _cancel()
    if "drop" in change:
        d.pop(change["drop"])
    d.update(change.get("set", {}))
    assert contracts.errors("intent", d) != []


@pytest.mark.parametrize("kind", ["entry", "protect", "exit", "flatten"])
def test_other_kinds_keep_their_requirements_and_take_no_target(kind: str) -> None:
    base = _intent(kind=kind, **({"protection": None} if kind in ("exit", "flatten") else {}))
    assert contracts.errors("intent", base) == []
    for k in ("order", "qty", "protection"):
        assert contracts.errors("intent", {k2: v for k2, v in base.items() if k2 != k}) != [], (kind, k)
    assert contracts.errors("intent", {**base, "target_intent_id": base["intent_id"]}) != []


def test_every_intent_kind_is_covered_by_a_rule() -> None:
    s = contracts.schema("intent")
    assert s["properties"]["kind"]["enum"] == ["entry", "protect", "exit", "flatten", "cancel"]
    assert s["properties"]["target_intent_id"] == {
        "description": s["properties"]["target_intent_id"]["description"],
        "$ref": "#/$defs/intent_id",
    }
    assert not {"order", "qty", "protection"} & set(s["required"])


def test_cancel_refused_event() -> None:
    assert (
        contracts.errors(
            "order_event",
            _event(
                event="cancel_refused",
                qty_filled=None,
                avg_price=None,
                broker_status="filled",
                reason_code="ALREADY_FILLED",
            ),
        )
        == []
    )
    assert (
        contracts.errors(
            "order_event", _event(event="cancel_refused", qty_filled=None, avg_price=None, reason_code=None)
        )
        != []
    )
    assert "cancel_refused" in contracts.schema("order_event")["properties"]["event"]["enum"]


# ---- R8: patterns accept exactly what ajv accepts ----------------------------------------------------------------


def _patterns() -> list[str]:
    return sorted(
        {n["pattern"] for name in contracts.NAMES for _, n in _nodes(contracts.schema(name)) if "pattern" in n}
    )


def test_r8_patterns_use_ascii_digits_and_a_strict_end() -> None:
    for p in _patterns():
        assert r"\d" not in p and r"\w" not in p and r"\s" not in p.replace(r"[\s\S]", ""), p
        assert not p.endswith("$"), p


@pytest.mark.parametrize(
    "over",
    [
        {"symbol": "ABCD\n"},
        {"created_at": "٢٠٢٦-١٢-٠١T14:31:01Z"},
        {"created_at": "2026-12-01T14:31:01Z\n"},
        {"reason_code": "GAP_BREAK\n"},
        {"engine": "gap_hunter\n"},
    ],
)
def test_r8_a_trailing_newline_or_non_ascii_digit_is_refused(over: dict[str, Any]) -> None:
    assert contracts.errors("intent", {**_intent(), **over}) != []


def test_r8_arming_actor_with_a_newline_is_refused() -> None:
    from quantdesk_core.safety import ArmingError, ArmingRecord

    with pytest.raises(ArmingError):
        ArmingRecord.from_dict(arm_doc(actor="owner\n"))


PARITY = Path(__file__).resolve().parents[1] / "parity" / "pattern_cases.json"


def test_r8_pattern_parity_file_matches_this_validator() -> None:
    """tests/parity/pattern_cases.json: every contract pattern against hostile inputs, with the verdict both engines
    must give. Regenerate with `python scripts/pattern_cases.py`; the TypeScript repos check it with ajv
    (`node scripts/ajv_parity.mjs <ajv dir>`)."""
    import pattern_cases

    assert json.loads(PARITY.read_text()) == pattern_cases.build()
    for case in json.loads(PARITY.read_text())["cases"]:
        anchored = case["pattern"].endswith(r"(?![\s\S])")  # the one prefix pattern is production's own
        if anchored and (case["input"].endswith("\n") or any(not c.isascii() for c in case["input"])):
            assert case["match"] is False, case


# ---- R9: entries are day orders with a short TTL -----------------------------------------------------------------


@pytest.mark.parametrize(
    "order",
    [
        {"type": "limit", "limit_price": 10.25, "stop_price": None, "tif": "gtc", "ttl_s": 30},
        {"type": "limit", "limit_price": 10.25, "stop_price": None, "tif": "day", "ttl_s": None},
        {"type": "limit", "limit_price": 10.25, "stop_price": None, "tif": "day", "ttl_s": 601},
        {"type": "limit", "limit_price": 10.25, "stop_price": None, "tif": "day", "ttl_s": 0},
    ],
)
def test_r9_entry_needs_tif_day_and_a_ttl_of_1_to_600(order: dict[str, Any]) -> None:
    assert contracts.errors("intent", _intent(order=order)) != []


def test_r9_gtc_only_for_protect() -> None:
    gtc = {"type": "stop", "limit_price": None, "stop_price": 9.8, "tif": "gtc", "ttl_s": None}
    assert contracts.errors("intent", _intent(kind="protect", side="sell", order=gtc)) == []
    for kind in ("exit", "flatten"):
        assert contracts.errors("intent", _intent(kind=kind, side="sell", protection=None, order=gtc)) != []
    ok = {"type": "limit", "limit_price": 10.25, "stop_price": None, "tif": "day", "ttl_s": 600}
    assert contracts.errors("intent", _intent(order=ok)) == []


# ---- R19: the lock covers exactly the known contracts ------------------------------------------------------------


def test_r19_a_known_contract_dropped_from_folder_and_lock_is_drift(tmp_path: Path) -> None:
    d = tmp_path / "c"
    shutil.copytree(DIR, d)
    (d / "intent.schema.json").unlink()
    contracts_hash.main(["--write", str(d)])
    assert "intent.schema.json: a known contract is missing" in lock_drift(d)
    with pytest.raises(ContractError):
        assert_lock(d)


def test_r8_the_validator_layer_itself_is_ascii_and_strict_at_the_end() -> None:
    """Defence in depth: even a pattern written the old way is run as ajv runs it."""
    old_style = contracts.compile_pattern(r"^\d{4}$")
    assert old_style.search("2026") and not old_style.search("2026\n") and not old_style.search("٢٠٢٦")
    assert contracts.compile_pattern(r"^a\$").search("a$")
    v = contracts._Validator({"type": "string", "pattern": r"^\d+$"})
    assert v.is_valid("12") and not v.is_valid("12\n") and not v.is_valid("١٢")


# ---- the desk feed: optional snapshot fields, readiness and calendar (0.2.0) -----------------------------------------


def _snapshot_v010() -> dict[str, Any]:
    """A snapshot exactly as 0.1.0 producers send it: none of the 0.2.0 optional fields."""
    return {
        "schema": "quantdesk/snapshot@1",
        "as_of": "2026-12-04T15:00:00+00:00",
        "account_ref": "live-main",
        "armed": False,
        "arm_expires_at": None,
        "kill_state": 1,
        "engines": [
            {
                "engine": "options_clone",
                "armed": False,
                "kill_state": 1,
                "budget_usd": 125,
                "used_usd": 0,
                "left_usd": 125,
                "latches": [],
                "positions": [
                    {
                        "asset_class": "option",
                        "symbol": "ABCD",
                        "occ": "ABCD261218C00200000",
                        "qty": 1,
                        "avg_price": 1.2,
                        "protected_at_broker": True,
                        "stop_order_ids": ["b1c2"],
                    }
                ],
                "working_orders": [],
                "health": {"status": "ok", "codes": []},
                "slo": {
                    "order_ack_p95_ms": None,
                    "journal_lag_ms": None,
                    "quote_age_ms": None,
                    "heartbeat_age_s": None,
                },
            }
        ],
    }


def _snapshot_v2() -> dict[str, Any]:
    """The same document as a 0.4.0 producer sends it: `quantdesk/snapshot@2` with its env (D-032)."""
    return {**_snapshot_v010(), "schema": "quantdesk/snapshot@2", "env": "live"}


def _delivery(**over: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "id": "dlv-20261204-0001",
        "symbol_ref_only": False,
        "qty": 100,
        "kind": "exercise",
        "date": "2026-12-04",
        "closed": False,
    }
    d.update(over)
    return d


def test_snapshot_additions_are_optional_so_every_v010_document_still_validates() -> None:
    """The 0.2.0 fields are additive and optional, so the const stayed quantdesk/snapshot@1: a reader on 0.2.0
    accepts every 0.1.0 document. The reverse does not hold (objects are closed), so readers deploy first. The frozen
    @1 file (snapshot_v1) still does; @2 (0.4.0) keeps the same fields optional and adds only the required env."""
    assert contracts.errors("snapshot_v1", _snapshot_v010()) == []
    assert contracts.errors("snapshot", _snapshot_v2()) == []
    for name, const in (("snapshot_v1", "quantdesk/snapshot@1"), ("snapshot", "quantdesk/snapshot@2")):
        s = contracts.schema(name)
        assert s["properties"]["schema"]["const"] == const
        assert {"gross_usd", "broker_position_count", "deliveries"}.isdisjoint(s["required"])
        assert {"entries_off_codes", "disarmed_codes"}.isdisjoint(s["$defs"]["engine_state"]["required"])
        assert {"mark_price", "mark_at"}.isdisjoint(s["$defs"]["position"]["required"])


def test_snapshot_with_every_addition() -> None:
    snap = _snapshot_v2()
    snap.update(
        gross_usd=120.0,
        broker_position_count=1,
        deliveries=[_delivery(), _delivery(id="dlv-20261204-0002", qty=-100, kind=None, closed=True)],
    )
    e = snap["engines"][0]
    e.update(entries_off_codes=["KILL_1", "NOT_ARMED"], disarmed_codes=["RECONCILE_MISMATCH"])
    e["positions"][0].update(mark_price=1.35, mark_at="2026-12-04T14:59:58Z")
    assert contracts.errors("snapshot", snap) == []
    e["positions"][0].update(mark_price=0, mark_at="2026-12-04T14:59:58Z")  # a worthless option is marked, not refused
    assert contracts.errors("snapshot", snap) == []
    e["positions"][0].update(mark_price=None, mark_at=None)
    assert contracts.errors("snapshot", snap) == []


@pytest.mark.parametrize(
    "bad",
    [
        {"gross_usd": -1},
        {"broker_position_count": 1.5},
        {"broker_position_count": -1},
        {"deliveries": [_delivery(symbol="ABCD")]},
        {"deliveries": [_delivery(symbol_ref="ABCD")]},
        {"deliveries": [_delivery(symbol_ref_only=True)]},
        {"deliveries": [_delivery(id="ABCD")]},
        {"deliveries": [_delivery(id="dlv-20261204-0001\n")]},
        {"deliveries": [_delivery(id="dlv-2026124-0001")]},
        {"deliveries": [_delivery(kind="expiry")]},
        {"deliveries": [_delivery(qty=1.5)]},
        {"deliveries": [_delivery(date="2026-12-04T00:00:00Z")]},
        {"deliveries": [_delivery(closed=None)]},
    ],
)
def test_snapshot_additions_reject(bad: dict[str, Any]) -> None:
    assert contracts.errors("snapshot", {**_snapshot_v2(), **bad}) != []


@pytest.mark.parametrize(
    "over",
    [
        {"entries_off_codes": ["not a code"]},
        {"disarmed_codes": ["X"]},
        {"entries_off_codes": ["A1"] * 33},
    ],
)
def test_engine_code_lists_are_reason_codes(over: dict[str, Any]) -> None:
    snap = _snapshot_v2()
    snap["engines"][0].update(over)
    assert contracts.errors("snapshot", snap) != []


@pytest.mark.parametrize(
    "over",
    [
        {"mark_price": -0.01},
        {"mark_price": "1.2"},
        {"mark_at": "2026-12-04 14:59:58"},
        {"mark_at": "2026-12-04T14:59:58"},
    ],
)
def test_position_mark_rejects(over: dict[str, Any]) -> None:
    snap = _snapshot_v2()
    snap["engines"][0]["positions"][0].update(over)
    assert contracts.errors("snapshot", snap) != []


def test_a_delivery_never_carries_a_symbol() -> None:
    d = contracts.schema("snapshot")["$defs"]["delivery"]
    assert d["additionalProperties"] is False
    assert not {"symbol", "occ", "underlying", "symbol_ref"} & d["properties"].keys()
    assert d["properties"]["symbol_ref_only"] == {**d["properties"]["symbol_ref_only"], "const": False}


def _readiness() -> dict[str, Any]:
    return {
        "schema": "quantdesk/readiness@1",
        "as_of": "2026-12-05",
        "capital_usd": 500,
        "first_engine": "options_clone",
        "phases": [
            {
                "id": "P2",
                "name": "Market data",
                "status": "not_started",
                "owner": "agents",
                "next": "Call the quote routes from inside the network; then five sessions.",
                "evidence": None,
                "date": None,
            }
        ],
        "checklist": [
            {
                "id": "reconcile_dry_run",
                "item": "End-of-day reconciliation green on a dry run.",
                "status": "partial",
                "owner": "owner",
                "next": "Fund the account, then run it once.",
                "evidence": "quantdesk-infra docs/runbooks/p1-record.md",
                "date": "2026-12-05",
            }
        ],
    }


def test_readiness_example() -> None:
    assert contracts.errors("readiness", _readiness()) == []
    assert contracts.errors("readiness", {**_readiness(), "capital_usd": None, "first_engine": None}) == []


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(schema="quantdesk/readiness@2"),
        lambda d: d.update(as_of="2026-12-05T00:00:00Z"),
        lambda d: d.update(first_engine="Options Clone"),
        lambda d: d.update(extra=1),
        lambda d: d["phases"][0].update(status="blocked"),
        lambda d: d["checklist"][0].update(status="ticked"),
        lambda d: d["checklist"][0].update(item="<script>x</script>"),
        lambda d: d["checklist"][0].update(next="two\nlines"),
        lambda d: d["checklist"][0].update(next="x" * 301),
        lambda d: d["checklist"][0].update(owner=""),
        lambda d: d["phases"][0].update(name="n" * 61),
        lambda d: d["phases"][0].pop("evidence"),
        lambda d: d["phases"][0].update(note="free text"),
        lambda d: d.update(checklist=[d["checklist"][0]] * 65),
    ],
)
def test_readiness_rejects(change: Any) -> None:
    d = _readiness()
    change(d)
    assert contracts.errors("readiness", d) != []


def _calendar() -> dict[str, Any]:
    return {
        "schema": "quantdesk/calendar@1",
        "as_of": "2026-11-30T10:00:00+00:00",
        "from": "2026-12-24",
        "to": "2026-12-25",
        "days": [
            {
                "date": "2026-12-24",
                "open": "2026-12-24T09:30:00-05:00",
                "close": "2026-12-24T13:00:00-05:00",
                "half_day": True,
            },
            {"date": "2026-12-25", "open": None, "close": None, "half_day": False},
        ],
    }


def test_calendar_example() -> None:
    assert contracts.errors("calendar", _calendar()) == []


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(schema="quantdesk/calendar@2"),
        lambda d: d.update(**{"from": "2026-12-24T00:00:00Z"}),
        lambda d: d["days"][0].update(open="09:30"),
        lambda d: d["days"][0].update(close="2026-12-24T13:00:00"),
        lambda d: d["days"][0].pop("half_day"),
        lambda d: d["days"][0].update(note="Christmas Eve"),
        lambda d: d.update(days=[d["days"][1]] * 401),
    ],
)
def test_calendar_rejects(change: Any) -> None:
    d = _calendar()
    change(d)
    assert contracts.errors("calendar", d) != []


def test_new_contracts_ship_in_the_bundle_and_the_lock() -> None:
    lock = json.loads((DIR / "contracts.lock.json").read_text())
    for name in ("calendar", "readiness"):
        assert f"{name}.schema.json" in lock["files"]
        assert name in contracts.NAMES


# ---- order_event.reason_codes (0.4.0): every code of a refusal, for the QD-EXP-0004 scorer --------------------------


def test_order_event_reason_codes_is_optional_and_lists_every_code() -> None:
    """Additive and optional on a closed object, so the const stays quantdesk/order_event@1 (contracts README): every
    0.3.1 event still validates. A reader deploys before the producer sends the field."""
    assert contracts.schema("order_event")["properties"]["schema"]["const"] == "quantdesk/order_event@1"
    assert "reason_codes" not in contracts.schema("order_event")["required"]
    rejected = _event(event="rejected", qty_filled=None, avg_price=None, reason_code="ENV_MISMATCH")
    assert contracts.errors("order_event", rejected) == []  # without the field
    both = {**rejected, "reason_codes": ["ENV_MISMATCH", "ACCOUNT_NOT_PAPER", "ACCOUNT_MISMATCH"]}
    assert contracts.errors("order_event", both) == []
    assert contracts.errors("order_event", {**rejected, "reason_codes": ["ENV_MISMATCH"]}) == []


@pytest.mark.parametrize(
    ("codes", "want"),
    [
        ([], ["$.reason_codes: minItems"]),
        (["ENV_MISMATCH", "ENV_MISMATCH"], ["$.reason_codes: uniqueItems"]),
        (["ENV_MISMATCH", "bad code"], ["$.reason_codes[1]: pattern"]),
        (["ENV_MISMATCH", 7], ["$.reason_codes[1]: type"]),
        (["ENV_MISMATCH"] + [f"CODE_{i}" for i in range(16)], ["$.reason_codes: maxItems"]),
        ("ENV_MISMATCH", ["$.reason_codes: type"]),
        (None, ["$.reason_codes: type"]),
    ],
)
def test_order_event_reason_codes_shape(codes: object, want: list[str]) -> None:
    doc = _event(event="rejected", qty_filled=None, avg_price=None, reason_code="ENV_MISMATCH", reason_codes=codes)
    assert contracts.errors("order_event", doc) == want


def test_order_event_reason_code_is_the_first_of_reason_codes() -> None:
    """reason_code == reason_codes[0] when both are there. JSON Schema cannot compare two fields, so the schema
    requires a non-null reason_code beside reason_codes and core's validator adds the equality (`$.reason_codes:
    first`); a TypeScript reader that only runs ajv checks the shape."""
    base = _event(event="rejected", qty_filled=None, avg_price=None)
    assert contracts.errors("order_event", {**base, "reason_code": "B_CODE", "reason_codes": ["A_CODE", "B_CODE"]}) == [
        "$.reason_codes: first"
    ]
    assert contracts.errors("order_event", {**_event(), "reason_codes": ["A_CODE"]}) == ["$.reason_code: type"]
    with pytest.raises(ContractError) as e:
        contracts.validate("order_event", {**base, "reason_code": "B_CODE", "reason_codes": ["A_CODE", "B_CODE"]})
    assert "B_CODE" not in str(e.value) and "first" in str(e.value)
