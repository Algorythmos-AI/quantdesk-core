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


# ---- Boundary and exact-message tests (mutation survivors, 2026-12-06) -------------------------------------------


@pytest.mark.parametrize(
    ("bad", "detail"),
    [
        (math.nan, "$: not a finite number"),
        ({"a": math.inf}, ".a: not a finite number"),
        ([1, -math.inf], "[1]: not a finite number"),
        ({"a": [0, {"b": math.nan}]}, ".a[1].b: not a finite number"),
        ({1: "x"}, "$: a key that is not a string"),
        ({"a": {2: "x"}}, ".a: a key that is not a string"),
        ([{"k": {None: 1}}], "[0].k: a key that is not a string"),
        ({1, 2}, "$: type set has no canonical JSON form"),
        (b"x", "$: type bytes has no canonical JSON form"),
        ({"a": dt.date(2026, 1, 1)}, ".a: type date has no canonical JSON form"),
        ({"a": [[1, frozenset()]]}, ".a[0][1]: type frozenset has no canonical JSON form"),
    ],
)
def test_canonical_json_refusal_names_the_path_and_the_reason(bad: object, detail: str) -> None:
    with pytest.raises(IdError) as e:
        canonical_json(bad)
    assert e.value.codes == ("ID_NOT_CANONICAL",)
    assert e.value.detail == detail
    assert str(e.value) == f"ID_NOT_CANONICAL: {detail}"


@pytest.mark.parametrize(
    ("value", "spelled"),
    [
        (2.0**53 - 1, "9007199254740991"),
        (-(2.0**53 - 1), "-9007199254740991"),
        (2.0**53, "9007199254740992.0"),
        (-(2.0**53), "-9007199254740992.0"),
        (2.0**60, "1.152921504606847e+18"),
        (2**60, "1152921504606846976"),
        (1.5, "1.5"),
        (-0.5, "-0.5"),
        (7.0, "7"),
    ],
)
def test_canonical_json_integral_floats_become_integers_only_below_2_to_the_53(value: float, spelled: str) -> None:
    assert canonical_json(value) == spelled
    assert canonical_json({"v": value}) == f'{{"v":{spelled}}}'


def test_canonical_json_exact_spelling_of_scalars_tuples_and_nesting() -> None:
    assert canonical_json(None) == "null"
    assert canonical_json([True, False, None, "s"]) == '[true,false,null,"s"]'
    assert canonical_json((1, 2.0, (3.5, "x"))) == '[1,2,[3.5,"x"]]'
    assert canonical_json({"z": {"y": 1, "x": (2.0,)}, "a": []}) == '{"a":[],"z":{"x":[2],"y":1}}'
    assert canonical_json({"é": "ü", "a": "☃"}) == '{"a":"☃","é":"ü"}'
    assert canonical_json(True) == "true" and canonical_json(1) == "1"


@pytest.mark.parametrize("engine", ["Gap", "g", "1gap", "gap-hunter", "", "a" * 25, 5, None])
def test_intent_id_refuses_a_bad_engine_with_its_code(engine: Any) -> None:
    with pytest.raises(IdError) as e:
        intent_id(engine, DAY, "{}")
    assert e.value.codes == ("ID_BAD_ENGINE",)
    assert e.value.detail == ""
    assert str(e.value) == "ID_BAD_ENGINE"


def test_intent_id_accepts_engines_at_the_length_limits() -> None:
    assert intent_id("ab", DAY, "{}").startswith("qd-ab-20261201-")
    assert intent_id("a" * 24, DAY, "{}").startswith(f"qd-{'a' * 24}-20261201-")


@pytest.mark.parametrize("date", [dt.datetime(2026, 12, 1, 9, 30, tzinfo=dt.UTC), "2026-12-01", 20261201, None])
def test_intent_id_refuses_anything_but_a_date(date: Any) -> None:
    with pytest.raises(IdError) as e:
        intent_id("gap_hunter", date, "{}")
    assert e.value.codes == ("ID_BAD_DATE",)
    assert e.value.detail == "a date, not a datetime"
    assert str(e.value) == "ID_BAD_DATE: a date, not a datetime"


@pytest.mark.parametrize("text", ["not json", "", "{", None, 5])
def test_intent_id_refuses_terms_that_are_not_json(text: Any) -> None:
    with pytest.raises(IdError) as e:
        intent_id("gap_hunter", DAY, text)
    assert e.value.codes == ("ID_NOT_CANONICAL",)
    assert e.value.detail == "not JSON"
    assert str(e.value) == "ID_NOT_CANONICAL: not JSON"
    assert isinstance(e.value.__cause__, TypeError | ValueError)


@pytest.mark.parametrize("text", ['{"b":1, "a":2}', '{"b":1,"a":2}', '{"a":1.0}', "[1, 2]", '"\\u00e9"', " {}"])
def test_intent_id_refuses_terms_spelled_another_way(text: str) -> None:
    with pytest.raises(IdError) as e:
        intent_id("gap_hunter", DAY, text)
    assert e.value.codes == ("ID_NOT_CANONICAL",)
    assert e.value.detail == "terms are not in canonical form"
    assert str(e.value) == "ID_NOT_CANONICAL: terms are not in canonical form"


def test_intent_id_exact_shape_for_minimal_terms() -> None:
    iid = intent_id("ab", dt.date(2027, 1, 2), "{}")
    assert iid.startswith("qd-ab-20270102-")
    assert parse_intent_id(iid) == ("ab", dt.date(2027, 1, 2), iid[-16:])
    assert intent_id("ab", dt.date(2027, 1, 2), "{}") == iid
    assert intent_id("ab", dt.date(2027, 1, 3), "{}") != iid
    assert intent_id("ac", dt.date(2027, 1, 2), "{}") != iid


@pytest.mark.parametrize("engine", [None, "", "Gap", 5])
def test_intent_id_for_refuses_a_missing_or_bad_engine(engine: Any) -> None:
    doc = intent_doc(engine=engine)
    with pytest.raises(IdError) as e:
        intent_id_for(doc, DAY)
    assert e.value.codes == ("ID_BAD_ENGINE",)
    doc.pop("engine")
    with pytest.raises(IdError) as e:
        intent_id_for(doc, DAY)
    assert e.value.codes == ("ID_BAD_ENGINE",)


@pytest.mark.parametrize(
    "value",
    [
        "wt-gap-20261201-0123456789abcdef",
        "qd-x-1-2",
        "qd-gap_hunter-20261201-0123456789ABCDEF",
        "qd-gap_hunter-20261201-0123456789abcdef-e0",
        " qd-gap_hunter-20261201-0123456789abcdef",
        "",
        None,
        20261201,
        b"qd-gap_hunter-20261201-0123456789abcdef",
    ],
)
def test_parse_intent_id_refuses_malformed_ids_with_its_code(value: Any) -> None:
    with pytest.raises(IdError) as e:
        parse_intent_id(value)
    assert e.value.codes == ("ID_MALFORMED",)
    assert e.value.detail == ""
    assert str(e.value) == "ID_MALFORMED"


@pytest.mark.parametrize(
    "value",
    [
        "qd-gap_hunter-20261301-0123456789abcdef",
        "qd-gap_hunter-20260230-0123456789abcdef",
        "qd-gap_hunter-20261200-0123456789abcdef",
        "qd-gap_hunter-00001201-0123456789abcdef",
    ],
)
def test_parse_intent_id_refuses_an_impossible_date(value: str) -> None:
    with pytest.raises(IdError) as e:
        parse_intent_id(value)
    assert e.value.codes == ("ID_MALFORMED",)
    assert e.value.detail == "bad date"
    assert str(e.value) == "ID_MALFORMED: bad date"
    assert isinstance(e.value.__cause__, ValueError)


def test_parse_intent_id_returns_each_part() -> None:
    assert parse_intent_id("qd-ab-20240229-fedcba9876543210") == ("ab", dt.date(2024, 2, 29), "fedcba9876543210")


@pytest.mark.parametrize("given", [None, 5, b"qd-gap_hunter-20261201-0123456789abcdef"])
def test_verify_intent_id_refuses_a_missing_or_non_text_id(given: Any) -> None:
    doc = _with_id(intent_doc())
    with pytest.raises(IdError) as e:
        verify_intent_id({**doc, "intent_id": given})
    assert e.value.codes == ("ID_MALFORMED",)
    assert str(e.value) == "ID_MALFORMED"
    doc.pop("intent_id")
    with pytest.raises(IdError) as e:
        verify_intent_id(doc)
    assert e.value.codes == ("ID_MALFORMED",)


def test_verify_intent_id_refuses_an_engine_mismatch_with_its_code() -> None:
    doc = _with_id(intent_doc())
    with pytest.raises(IdError) as e:
        verify_intent_id({**doc, "engine": "options_clone"})
    assert e.value.codes == ("ID_ENGINE_MISMATCH",)
    assert str(e.value) == "ID_ENGINE_MISMATCH"
    no_engine = dict(doc)
    no_engine.pop("engine")
    with pytest.raises(IdError) as e:
        verify_intent_id(no_engine)
    assert e.value.codes == ("ID_ENGINE_MISMATCH",)


def test_verify_intent_id_refuses_a_malformed_id_string() -> None:
    doc = _with_id(intent_doc())
    with pytest.raises(IdError) as e:
        verify_intent_id({**doc, "intent_id": "qd-gap_hunter-20261301-0123456789abcdef"})
    assert e.value.codes == ("ID_MALFORMED",)
    assert e.value.detail == "bad date"


def test_client_order_id_codes_and_seq_limits() -> None:
    iid = _with_id(intent_doc())["intent_id"]
    assert client_order_id(iid, "entry", 999) == f"{iid}-e999"
    assert client_order_id(iid, "exit", 0) == f"{iid}-x0"
    assert client_order_id(iid, "flatten", 1) == f"{iid}-f1"
    assert is_ours(client_order_id(iid, "flatten", 999), "gap_hunter")
    with pytest.raises(IdError) as e:
        client_order_id(iid, "bracket", 0)
    assert e.value.codes == ("ID_BAD_LEG",)
    assert str(e.value) == "ID_BAD_LEG"
    with pytest.raises(IdError) as e:
        client_order_id("qd-x-1-2", "entry", 0)
    assert e.value.codes == ("ID_MALFORMED",)


@pytest.mark.parametrize("seq", [-1, 1000, True, False, 1.0, 1.5, "1", None])
def test_client_order_id_refuses_a_bad_seq_with_its_code(seq: Any) -> None:
    iid = _with_id(intent_doc())["intent_id"]
    with pytest.raises(IdError) as e:
        client_order_id(iid, "entry", seq)
    assert e.value.codes == ("ID_BAD_SEQ",)
    assert str(e.value) == "ID_BAD_SEQ"


@pytest.mark.parametrize(
    ("x", "y", "where"),
    [
        ([1, 2], [1, 3], ["v[1]"]),
        ([{"a": 1}], [{"a": 2}], ["v[0].a"]),
        ([0, [1, 2]], [0, [1, "2"]], ["v[1][1]"]),
        ([[1], [2, 3]], [[1], [2]], ["v[1]"]),
        ({"a": {"b": {"c": 1}}}, {"a": {"b": {"c": 2}}}, ["v.a.b.c"]),
        ({"a": {"b": 1}}, {"a": {"c": 1}}, ["v.a.b", "v.a.c"]),
        ({"a": 1}, 1, ["v"]),
        (1, {"a": 1}, ["v"]),
        ([1], 1, ["v"]),
        (1, [1], ["v"]),
        ({}, [], ["v"]),
        ([], {}, ["v"]),
        (1, True, ["v"]),
        (False, 0, ["v"]),
        (0, None, ["v"]),
        ("a", "b", ["v"]),
        (1, 1.5, ["v"]),
        (2**53, 2.0**53, []),
        (2.0**53, 2**53, []),
        (2**53 + 1, 2.0**53, ["v"]),
        (1.5, 1.5, []),
        ("a", "a", []),
        (None, None, []),
        (True, True, []),
        ([1, [2, {"a": None}]], [1.0, [2.0, {"a": None}]], []),
    ],
)
def test_h3_compare_terms_exact_paths(x: object, y: object, where: list[str]) -> None:
    assert compare_terms({"v": x}, {"v": y}) == where


def test_h3_compare_terms_reports_every_difference_in_key_order() -> None:
    a = {"b": [1, 2], "a": {"y": 1, "x": 1}, "c": 1, "intent_id": "i1", "created_at": "t1"}
    b = {"b": [1, 3], "a": {"y": 2, "x": 1, "w": 0}, "d": 1, "intent_id": "i2", "created_at": "t2"}
    assert compare_terms(a, b) == ["a.w", "a.y", "b[1]", "c", "d"]


@pytest.mark.parametrize(
    ("a", "b", "detail"),
    [
        ({"v": math.nan}, {"v": 1}, ".v: not a finite number"),
        ({"v": 1}, {"v": math.inf}, ".v: not a finite number"),
        ({"v": {3: 1}}, {"v": 1}, ".v: a key that is not a string"),
        ({"v": 1}, {"v": [{4: 1}]}, ".v[0]: a key that is not a string"),
        ({1: 1}, {}, "$: a key that is not a string"),
        ({}, {"v": {1}}, ".v: type set has no canonical JSON form"),
    ],
)
def test_h3_compare_terms_refuses_terms_without_one_spelling(a: dict[Any, Any], b: dict[Any, Any], detail: str) -> None:
    with pytest.raises(IdError) as e:
        compare_terms(a, b)
    assert e.value.codes == ("ID_NOT_CANONICAL",)
    assert e.value.detail == detail


def test_h3_a_difference_under_an_empty_key_is_reported_at_the_root() -> None:
    """Mutation survivors `ids.x__diff__mutmut_23/48/54`: a top-level key of "" gives the leaf an empty path, so the
    `path or "$"` fallback is live in all three branches (a length mismatch, a type mismatch, a value mismatch)."""
    assert compare_terms({"": [1]}, {"": [1, 2]}) == ["$"]
    assert compare_terms({"": 1}, {"": "1"}) == ["$"]
    assert compare_terms({"": 1}, {"": 2}) == ["$"]
