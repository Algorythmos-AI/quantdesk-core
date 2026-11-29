from __future__ import annotations

import datetime as dt
import json
import math
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from quantdesk_core import contracts
from quantdesk_core.ids import (
    IdError,
    canonical_json,
    client_order_id,
    compare_terms,
    intent_id,
    intent_id_for,
    intent_terms,
    is_ours,
    parse_intent_id,
    verify_intent_id,
)
from tests.unit.helpers import intent_doc

DAY = dt.date(2026, 12, 1)


def _with_id(doc: dict[str, Any]) -> dict[str, Any]:
    return {**doc, "intent_id": intent_id_for(doc, DAY)}


# ---- canonical JSON ----------------------------------------------------------------------------------------------

json_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(-(2**60), 2**60)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=20),
    lambda kids: st.lists(kids, max_size=5) | st.dictionaries(st.text(max_size=10), kids, max_size=5),
    max_leaves=30,
)


@given(json_values)
def test_canonical_json_round_trip_is_stable(v: Any) -> None:
    s = canonical_json(v)
    assert canonical_json(json.loads(s)) == s


@given(st.dictionaries(st.text(max_size=8), st.integers(), max_size=8))
def test_canonical_json_ignores_key_order(d: dict[str, int]) -> None:
    assert canonical_json(d) == canonical_json(dict(reversed(list(d.items()))))


def test_canonical_json_one_spelling_per_value() -> None:
    assert canonical_json({"b": 1, "a": [5.0, -0.0, 1.5]}) == '{"a":[5,0,1.5],"b":1}'
    assert canonical_json({"s": "é"}) == '{"s":"é"}'


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, {1: "x"}, {"a": {1, 2}}, b"x", dt.date(2026, 1, 1)])
def test_canonical_json_refuses_values_without_one_spelling(bad: object) -> None:
    with pytest.raises(IdError):
        canonical_json(bad)


# ---- intent ids --------------------------------------------------------------------------------------------------


def test_intent_id_golden_vector() -> None:
    """Pins the id algorithm: changing it re-ids every intent, so it must be a deliberate contract change."""
    terms = canonical_json(intent_terms(intent_doc()))
    assert intent_id("gap_hunter", DAY, terms) == "qd-gap_hunter-20261201-382194b3c98d5565"


def test_cancel_intent_id_golden_vector() -> None:
    """Pins the id of a cancel intent (kind cancel, target_intent_id, no order, qty or protection)."""
    d = intent_doc(
        kind="cancel",
        side="sell",
        target_intent_id="qd-gap_hunter-20261201-382194b3c98d5565",
        reason_code="STALE_ENTRY",
    )
    for k in ("order", "qty", "protection"):
        d.pop(k)
    assert intent_id("gap_hunter", DAY, canonical_json(intent_terms(d))) == "qd-gap_hunter-20261201-bbb0187336d2c618"


def test_intent_id_is_deterministic_and_matches_the_contract() -> None:
    doc = _with_id(intent_doc())
    assert intent_id_for(doc, DAY) == doc["intent_id"]
    assert contracts.errors("intent", doc) == []
    assert verify_intent_id(doc) == doc["intent_id"]


def test_intent_id_ignores_created_at_but_not_terms() -> None:
    a = _with_id(intent_doc())
    later = _with_id(intent_doc(created_at="2026-12-01T14:35:00+00:00"))
    other = _with_id(intent_doc(qty=11))
    assert a["intent_id"] == later["intent_id"]
    assert a["intent_id"] != other["intent_id"]


def test_intent_id_refuses_non_canonical_terms() -> None:
    with pytest.raises(IdError):
        intent_id("gap_hunter", DAY, '{"b":1, "a":2}')
    with pytest.raises(IdError):
        intent_id("gap_hunter", dt.datetime(2026, 12, 1, tzinfo=dt.UTC), "{}")
    with pytest.raises(IdError):
        intent_id("Gap-Hunter", DAY, "{}")


def test_verify_intent_id_refuses_an_id_that_does_not_match_its_terms() -> None:
    doc = _with_id(intent_doc())
    with pytest.raises(IdError) as e:
        verify_intent_id({**doc, "qty": 99})
    assert e.value.codes == ("ID_TERMS_MISMATCH",)
    with pytest.raises(IdError):
        verify_intent_id({**doc, "engine": "options_clone"})


def test_parse_intent_id() -> None:
    assert parse_intent_id("qd-gap_hunter-20261201-0123456789abcdef") == ("gap_hunter", DAY, "0123456789abcdef")
    for bad in ("wt-gap-20261201-0123456789abcdef", "qd-gap_hunter-20261301-0123456789abcdef", "qd-x-1-2"):
        with pytest.raises(IdError):
            parse_intent_id(bad)


# ---- H3: duplicate terms -----------------------------------------------------------------------------------------


def test_h3_duplicate_intent_with_different_terms_is_detected() -> None:
    a = _with_id(intent_doc())
    b = {**a, "qty": 20, "order": {**a["order"], "limit_price": 10.5}, "created_at": "2026-12-01T14:40:00+00:00"}
    assert compare_terms(a, b) == ["order.limit_price", "qty"]


def test_h3_a_true_resend_has_no_differences() -> None:
    a = _with_id(intent_doc())
    b = json.loads(json.dumps({**a, "created_at": "2026-12-01T14:40:00+00:00"}))
    b["qty"] = 10.0  # same number, other spelling
    assert compare_terms(a, b) == []


@pytest.mark.parametrize(
    ("x", "y", "where"),
    [
        (True, 1, ["v"]),
        ("1", 1, ["v"]),
        (None, 0, ["v"]),
        ([1], [1, 2], ["v"]),
        ({"a": 1}, {"a": 1, "b": None}, ["v.b"]),
    ],
)
def test_h3_type_and_shape_changes_are_differences(x: object, y: object, where: list[str]) -> None:
    assert compare_terms({"v": x}, {"v": y}) == where


@given(json_values, json_values)
def test_h3_compare_terms_is_symmetric_and_empty_on_equal(a: Any, b: Any) -> None:
    assert compare_terms({"v": a}, {"v": a}) == []
    assert compare_terms({"v": a}, {"v": b}) == compare_terms({"v": b}, {"v": a})


# ---- client order ids --------------------------------------------------------------------------------------------


def test_client_order_ids_share_the_intent_prefix() -> None:
    iid = _with_id(intent_doc())["intent_id"]
    assert client_order_id(iid, "entry", 0) == f"{iid}-e0"
    assert client_order_id(iid, "protect", 3) == f"{iid}-p3"
    assert is_ours(f"{iid}-x1") and is_ours(f"{iid}-x1", "gap_hunter")
    assert not is_ours(f"{iid}-x1", "options_clone")
    for bad in (None, "", "wt-gap-20261201-abc", f"{iid}-z1", f"{iid}-e1000", iid):
        assert not is_ours(bad)
    for kind, seq in (("bracket", 0), ("entry", -1), ("entry", 1000), ("entry", True)):
        with pytest.raises(IdError):
            client_order_id(iid, kind, seq)


def test_negative_zero_is_zero_in_canonical_json_and_in_ids() -> None:
    assert canonical_json(-0.0) == "0" and canonical_json({"a": -0.0}) == canonical_json({"a": 0})
    a = intent_doc(risk={"max_loss_usd": 0.0, "decision_price": 10.2, "decision_ts": "2026-12-01T14:31:00+00:00"})
    b = intent_doc(risk={"max_loss_usd": -0.0, "decision_price": 10.2, "decision_ts": "2026-12-01T14:31:00+00:00"})
    assert intent_id_for(a, DAY) == intent_id_for(b, DAY)


def test_r20_is_ours_refuses_ids_core_never_makes_and_never_raises() -> None:
    iid = _with_id(intent_doc())["intent_id"]
    assert not is_ours(f"{iid}-e007") and not is_ours(f"{iid}-e00")
    bad_date = "qd-gap_hunter-20261399-0123456789abcdef-e0"
    assert not is_ours(bad_date) and not is_ours(bad_date, "gap_hunter")
    assert is_ours(f"{iid}-e0", "gap_hunter")


def test_r21_verify_intent_id_checks_the_session_date_when_given() -> None:
    doc = _with_id(intent_doc())
    assert verify_intent_id(doc, DAY) == doc["intent_id"]
    with pytest.raises(IdError) as e:
        verify_intent_id(doc, dt.date(2026, 12, 2))
    assert e.value.codes == ("ID_DATE_MISMATCH",)
