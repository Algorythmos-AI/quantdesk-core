from __future__ import annotations

import dataclasses
import datetime as dt
import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

import pytest

from quantdesk_core import contracts
from quantdesk_core.config import Environment
from quantdesk_core.errors import FailClosedError
from quantdesk_core.safety import (
    AccountPolicy,
    AccountPolicyError,
    ArmingError,
    ArmingRecord,
    DisarmReason,
    LiveFlag,
    LiveFlagError,
    _normalise_account,
    _usd,
    arming_violations,
    assert_armed,
    live_flag_from,
    mask_account,
    parse_live_flag,
)
from tests.unit.helpers import (
    DENIED_ACCOUNT,
    FAKE_LIVE_ACCOUNT,
    FAKE_PAPER_ACCOUNT,
    NOW,
    OTHER_ACCOUNT,
    arm_doc,
)

POLICY = AccountPolicy(allow={"live-main": FAKE_LIVE_ACCOUNT}, deny=frozenset({DENIED_ACCOUNT}))


# ---- PR #715: the live flag ------------------------------------------------------------------------------------


@pytest.mark.parametrize("raw", [None, "", "  ", "0", "false", "FALSE", " no ", "off", "Off"])
def test_pr715_live_flag_only_plain_off_values_are_off(raw: str | None) -> None:
    assert parse_live_flag(raw) in (LiveFlag.UNSET, LiveFlag.OFF)


@pytest.mark.parametrize(
    "raw", ["1", "true", "TRUE", "yes", "on", "y", "enabled", "TRUE!", "0 ", "falsey", "nein", "2"]
)
def test_pr715_live_flag_anything_else_is_an_error_never_on(raw: str) -> None:
    if raw == "0 ":
        assert parse_live_flag(raw) is LiveFlag.OFF  # surrounding spaces are ignored
        return
    with pytest.raises(LiveFlagError) as e:
        parse_live_flag(raw)
    assert e.value.codes == ("LIVE_FLAG_INVALID",)


def test_pr715_live_flag_has_no_on_value() -> None:
    assert {m.value for m in LiveFlag} == {"unset", "off"}


def test_live_flag_reads_only_the_mapping_it_is_given() -> None:
    assert live_flag_from({}, "QD_LIVE") is LiveFlag.UNSET
    with pytest.raises(LiveFlagError):
        live_flag_from({"QD_LIVE": "true"}, "QD_LIVE")


# ---- arming ------------------------------------------------------------------------------------------------------


def test_arming_record_validates_against_the_control_contract() -> None:
    rec = ArmingRecord.from_dict(arm_doc())
    assert rec.env is Environment.LIVE
    assert rec.budget_for("gap_hunter") == 500
    assert rec.budget_for("not_listed") == 0
    assert contracts.errors("control", arm_doc()) == []


@pytest.mark.parametrize(
    "over",
    [
        {"env": "paper"},
        {"account_ref": "12345678"},
        {"account_ref": "acct-1234"},
        {"budgets": []},
        {"budgets": [{"engine": "gap_hunter", "usd": 1}, {"engine": "gap_hunter", "usd": 2}]},
        {"per_trade_max_loss_usd": -1},
        {"per_trade_max_loss_usd": 100},
        {"expires_at": "2026-12-01T08:00:00-05:00"},
        {"expires_at": "2026-12-03T08:00:00-05:00"},
        {"issued_at": "2026-12-01T09:00:00"},
        {"extra": 1},
    ],
)
def test_arming_record_rejects_bad_documents(over: dict[str, object]) -> None:
    with pytest.raises(ArmingError):
        ArmingRecord.from_dict(arm_doc(**over))


def test_assert_armed_passes_for_the_armed_account() -> None:
    assert_armed(ArmingRecord.from_dict(arm_doc()), NOW, FAKE_LIVE_ACCOUNT, Environment.LIVE, policy=POLICY)


def test_assert_armed_fails_closed_without_a_record() -> None:
    with pytest.raises(ArmingError) as e:
        assert_armed(None, NOW, FAKE_LIVE_ACCOUNT, Environment.LIVE, policy=POLICY)
    assert e.value.codes == ("NOT_ARMED",)


def test_assert_armed_fails_closed_on_expiry() -> None:
    rec = ArmingRecord.from_dict(arm_doc())
    with pytest.raises(ArmingError) as e:
        assert_armed(rec, rec.expires_at, FAKE_LIVE_ACCOUNT, Environment.LIVE, policy=POLICY)
    assert "ARM_EXPIRED" in e.value.codes
    with pytest.raises(ArmingError) as e:
        assert_armed(rec, rec.issued_at - dt.timedelta(seconds=1), FAKE_LIVE_ACCOUNT, Environment.LIVE, policy=POLICY)
    assert "ARM_NOT_STARTED" in e.value.codes


def test_assert_armed_fails_closed_on_env_mismatch() -> None:
    rec = ArmingRecord.from_dict(arm_doc())
    for env in ("live", "paper", None):
        with pytest.raises(ArmingError) as e:
            assert_armed(rec, NOW, FAKE_LIVE_ACCOUNT, env, policy=POLICY)
        assert "ENV_MISMATCH" in e.value.codes


def test_assert_armed_fails_closed_on_account_mismatch() -> None:
    rec = ArmingRecord.from_dict(arm_doc())
    with pytest.raises(ArmingError) as e:
        assert_armed(rec, NOW, OTHER_ACCOUNT, Environment.LIVE, policy=POLICY)
    assert e.value.codes == ("ACCOUNT_MISMATCH",)
    assert OTHER_ACCOUNT not in str(e.value)


def test_assert_armed_refuses_a_denylisted_account_even_if_allowlisted_elsewhere() -> None:
    policy = AccountPolicy(
        allow={"live-main": FAKE_LIVE_ACCOUNT, "live-two": OTHER_ACCOUNT}, deny=frozenset({DENIED_ACCOUNT})
    )
    rec = ArmingRecord.from_dict(arm_doc())
    assert "ACCOUNT_DENYLISTED" in arming_violations(rec, NOW, DENIED_ACCOUNT, Environment.LIVE, policy)


def test_assert_armed_refuses_a_paper_shaped_account() -> None:
    policy = AccountPolicy(allow={"live-main": FAKE_PAPER_ACCOUNT}, deny=frozenset())
    rec = ArmingRecord.from_dict(arm_doc())
    assert arming_violations(rec, NOW, FAKE_PAPER_ACCOUNT, Environment.LIVE, policy) == ["ACCOUNT_IS_PAPER"]


@pytest.mark.parametrize("acct", [None, "", "  ", 12345678, "ab-cd", "Z" * 40])
def test_assert_armed_refuses_an_unreadable_account(acct: object) -> None:
    rec = ArmingRecord.from_dict(arm_doc())
    assert arming_violations(rec, NOW, acct, Environment.LIVE, POLICY) == ["ACCOUNT_UNREADABLE"]


def test_assert_armed_refuses_a_naive_time() -> None:
    rec = ArmingRecord.from_dict(arm_doc())
    assert arming_violations(
        rec,
        dt.datetime(2026, 12, 1, 10),
        FAKE_LIVE_ACCOUNT,
        Environment.LIVE,
        POLICY,
    ) == ["CLOCK_NAIVE"]


# ---- account policy ----------------------------------------------------------------------------------------------


def test_account_policy_loads_from_a_file(tmp_path: Path) -> None:
    p = tmp_path / "accounts.json"
    p.write_text(json.dumps({"allow": {"live-main": FAKE_LIVE_ACCOUNT}, "deny": [DENIED_ACCOUNT]}))
    pol = AccountPolicy.from_file(p)
    assert pol.violations("live-main", FAKE_LIVE_ACCOUNT) == []


@pytest.mark.parametrize(
    "content",
    ["", "{", "[]", '{"allow": {}}', '{"allow": [], "deny": []}', '{"allow": {}, "deny": [], "x": 1}'],
)
def test_account_policy_unreadable_or_malformed_raises(tmp_path: Path, content: str) -> None:
    p = tmp_path / "accounts.json"
    p.write_text(content)
    with pytest.raises(AccountPolicyError):
        AccountPolicy.from_file(p)


def test_account_policy_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(AccountPolicyError):
        AccountPolicy.from_file(tmp_path / "nope.json")


def test_account_policy_rejects_an_account_both_allowed_and_denied() -> None:
    with pytest.raises(AccountPolicyError):
        AccountPolicy(allow={"live-main": FAKE_LIVE_ACCOUNT}, deny=frozenset({FAKE_LIVE_ACCOUNT.lower()}))


def test_empty_allowlist_refuses_everything() -> None:
    pol = AccountPolicy(allow={}, deny=frozenset())
    assert pol.violations("live-main", FAKE_LIVE_ACCOUNT) == ["ACCOUNT_REF_NOT_ALLOWED"]


def test_no_account_number_is_hard_coded_in_the_package() -> None:
    src = Path(__file__).resolve().parents[2] / "src"
    pattern = re.compile(r"['\"][A-Z]{0,4}\d{6,}['\"]")
    hits = [p.name for p in src.rglob("*.py") if pattern.search(p.read_text())]
    assert hits == []


# ---- disarm reasons ----------------------------------------------------------------------------------------------


def test_disarm_reasons_match_the_control_contract() -> None:
    enum_in_schema = contracts.schema("control")["$defs"]["disarm"]["properties"]["reason_code"]["enum"]
    assert sorted(enum_in_schema) == sorted(r.value for r in DisarmReason)
    assert {r.name.lower() for r in DisarmReason} == {
        "latch",
        "journal_failure",
        "reconcile_mismatch",
        "clock_skew",
        "entitlement_lost",
        "contract_mismatch",
        "owner",
    }


def test_mask_account_keeps_three_characters() -> None:
    assert mask_account(FAKE_LIVE_ACCOUNT) == "acct…111"
    assert mask_account("") == "acct…?"


@pytest.mark.parametrize(
    ("issued", "expires"),
    [
        ("2026-12-01T15:00:00-05:00", "2026-12-02T14:00:00-05:00"),  # next morning
        ("2026-12-01T09:00:00-05:00", "2026-12-01T16:31:00-05:00"),  # after 16:30 NY
        ("2026-12-01T23:00:00-05:00", "2026-12-02T00:30:00-05:00"),  # across midnight
        ("2026-12-01T13:00:00+00:00", "2026-12-01T22:00:00+00:00"),  # 17:00 NY, written in UTC
    ],
)
def test_r22_arming_ends_on_its_new_york_day_by_16_30(issued: str, expires: str) -> None:
    with pytest.raises(ArmingError):
        ArmingRecord.from_dict(arm_doc(issued_at=issued, expires_at=expires))


def test_r22_arming_until_16_30_ny_is_accepted() -> None:
    rec = ArmingRecord.from_dict(arm_doc(issued_at="2026-12-01T13:00:00+00:00", expires_at="2026-12-01T21:30:00Z"))
    assert rec.expires_at.hour == 21


# ---- boundary and exact-message tests (mutation survivors, 2026-12-06) -------------------------------------------


def test_parse_live_flag_non_string_raises_with_code_only() -> None:
    with pytest.raises(LiveFlagError) as e:
        parse_live_flag(cast(Any, 1))
    assert e.value.codes == ("LIVE_FLAG_INVALID",)
    assert e.value.detail == ""
    assert str(e.value) == "LIVE_FLAG_INVALID"


@pytest.mark.parametrize("raw", ["on", "maybe", "ON "])
def test_parse_live_flag_error_has_exact_code_and_detail(raw: str) -> None:
    with pytest.raises(LiveFlagError) as e:
        parse_live_flag(raw)
    assert e.value.codes == ("LIVE_FLAG_INVALID",)
    assert e.value.detail == "only unset, 0, false, no or off are accepted"
    assert str(e.value) == "LIVE_FLAG_INVALID: only unset, 0, false, no or off are accepted"


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        (None, LiveFlag.UNSET),
        ("", LiveFlag.UNSET),
        (" \t ", LiveFlag.UNSET),
        ("0", LiveFlag.OFF),
        (" off", LiveFlag.OFF),
        ("off ", LiveFlag.OFF),
        ("NO", LiveFlag.OFF),
        ("False", LiveFlag.OFF),
    ],
)
def test_parse_live_flag_exact_result(raw: str | None, want: LiveFlag) -> None:
    assert parse_live_flag(raw) is want


def test_live_flag_from_reads_the_named_key_only() -> None:
    assert live_flag_from({"QD_LIVE": "off", "OTHER": "true"}, "QD_LIVE") is LiveFlag.OFF
    assert live_flag_from({"OTHER": "off"}, "QD_LIVE") is LiveFlag.UNSET


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        (FAKE_LIVE_ACCOUNT, FAKE_LIVE_ACCOUNT),
        (f" {FAKE_LIVE_ACCOUNT.lower()} ", FAKE_LIVE_ACCOUNT),
        ("a1b2c3", "A1B2C3"),
    ],
)
def test_normalise_account_exact_result(raw: str, want: str) -> None:
    assert _normalise_account(raw) == want


@pytest.mark.parametrize(
    "raw",
    [
        None,
        12345678,
        FAKE_LIVE_ACCOUNT.encode(),
        "",
        FAKE_LIVE_ACCOUNT[:5],
        f"{FAKE_LIVE_ACCOUNT}-X",
        f"{FAKE_LIVE_ACCOUNT[:2]} {FAKE_LIVE_ACCOUNT[2:]}",
        "Z" * 21,
    ],
)
def test_normalise_account_unreadable_has_exact_code(raw: object) -> None:
    with pytest.raises(ArmingError) as e:
        _normalise_account(raw)
    assert e.value.codes == ("ACCOUNT_UNREADABLE",)
    assert e.value.detail == ""
    assert str(e.value) == "ACCOUNT_UNREADABLE"


def test_normalise_account_length_bounds() -> None:
    assert _normalise_account("Z" * 6) == "Z" * 6
    assert _normalise_account("Z" * 20) == "Z" * 20


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("abc", "acct…abc"),
        ("  abcd  ", "acct…bcd"),
        ("ab", "acct…?"),
        ("  ab  ", "acct…?"),
        ("", "acct…?"),
        (cast(Any, 12345), "acct…?"),
        (cast(Any, None), "acct…?"),
    ],
)
def test_mask_account_exact_output(raw: str, want: str) -> None:
    assert mask_account(raw) == want


def test_account_policy_normalises_allow_and_deny() -> None:
    pol = AccountPolicy(
        allow={"live-main": f" {FAKE_LIVE_ACCOUNT.lower()} "},
        deny=frozenset({f"{DENIED_ACCOUNT.lower()} ", OTHER_ACCOUNT}),
    )
    assert pol.allow == {"live-main": FAKE_LIVE_ACCOUNT}
    assert pol.deny == frozenset({DENIED_ACCOUNT, OTHER_ACCOUNT})
    assert isinstance(pol.deny, frozenset)
    assert pol.violations("live-main", FAKE_LIVE_ACCOUNT.lower()) == []
    assert pol.violations("live-main", DENIED_ACCOUNT.lower()) == ["ACCOUNT_DENYLISTED", "ACCOUNT_MISMATCH"]


@pytest.mark.parametrize(
    ("allow", "deny"),
    [
        ({"live-main": "ab-cd"}, frozenset[str]()),
        ({"live-main": cast(Any, 12345678)}, frozenset[str]()),
        ({}, frozenset({"ZZ"})),
        ({}, frozenset({cast(Any, None)})),
    ],
)
def test_account_policy_malformed_number_has_exact_error(allow: dict[str, str], deny: frozenset[str]) -> None:
    with pytest.raises(AccountPolicyError) as e:
        AccountPolicy(allow=allow, deny=deny)
    assert e.value.codes == ("ACCOUNT_POLICY_INVALID",)
    assert e.value.detail == "an account number is malformed"
    assert str(e.value) == "ACCOUNT_POLICY_INVALID: an account number is malformed"
    assert isinstance(e.value.__cause__, ArmingError)


def test_account_policy_overlap_counts_accounts_in_the_message() -> None:
    with pytest.raises(AccountPolicyError) as e:
        AccountPolicy(
            allow={"live-main": FAKE_LIVE_ACCOUNT, "live-two": OTHER_ACCOUNT},
            deny=frozenset({FAKE_LIVE_ACCOUNT.lower(), OTHER_ACCOUNT, DENIED_ACCOUNT}),
        )
    assert e.value.codes == ("ACCOUNT_POLICY_INVALID",)
    assert e.value.detail == "2 account(s) both allowed and denied"
    with pytest.raises(AccountPolicyError) as e:
        AccountPolicy(allow={"live-main": FAKE_LIVE_ACCOUNT}, deny=frozenset({FAKE_LIVE_ACCOUNT}))
    assert str(e.value) == "ACCOUNT_POLICY_INVALID: 1 account(s) both allowed and denied"


def test_account_policy_rejects_one_account_under_two_refs() -> None:
    with pytest.raises(AccountPolicyError) as e:
        AccountPolicy(allow={"live-main": FAKE_LIVE_ACCOUNT, "live-two": FAKE_LIVE_ACCOUNT.lower()}, deny=frozenset())
    assert e.value.codes == ("ACCOUNT_POLICY_INVALID",)
    assert e.value.detail == "one account under two refs"
    assert str(e.value) == "ACCOUNT_POLICY_INVALID: one account under two refs"


def test_account_policy_keeps_ref_keys_as_given() -> None:
    pol = AccountPolicy(allow={"live-main": FAKE_LIVE_ACCOUNT, "live-two": OTHER_ACCOUNT}, deny=frozenset())
    assert pol.allow == {"live-main": FAKE_LIVE_ACCOUNT, "live-two": OTHER_ACCOUNT}
    assert pol.deny == frozenset()


def test_account_policy_from_file_exact_result(tmp_path: Path) -> None:
    p = tmp_path / "accounts.json"
    p.write_text(
        json.dumps({"allow": {"live-main": FAKE_LIVE_ACCOUNT.lower()}, "deny": [DENIED_ACCOUNT, OTHER_ACCOUNT]}),
        encoding="utf-8",
    )
    pol = AccountPolicy.from_file(p)
    assert pol == AccountPolicy(allow={"live-main": FAKE_LIVE_ACCOUNT}, deny=frozenset({DENIED_ACCOUNT, OTHER_ACCOUNT}))
    assert pol.allow == {"live-main": FAKE_LIVE_ACCOUNT}
    assert pol.deny == frozenset({DENIED_ACCOUNT, OTHER_ACCOUNT})


def test_account_policy_from_file_missing_has_exact_error(tmp_path: Path) -> None:
    with pytest.raises(AccountPolicyError) as e:
        AccountPolicy.from_file(tmp_path / "nope.json")
    assert e.value.codes == ("ACCOUNT_POLICY_UNREADABLE",)
    assert e.value.detail == "FileNotFoundError"
    assert str(e.value) == "ACCOUNT_POLICY_UNREADABLE: FileNotFoundError"
    assert isinstance(e.value.__cause__, FileNotFoundError)


@pytest.mark.parametrize("content", ["", "{", "not json"])
def test_account_policy_from_file_bad_json_has_exact_error(tmp_path: Path, content: str) -> None:
    p = tmp_path / "accounts.json"
    p.write_text(content, encoding="utf-8")
    with pytest.raises(AccountPolicyError) as e:
        AccountPolicy.from_file(p)
    assert e.value.codes == ("ACCOUNT_POLICY_UNREADABLE",)
    assert e.value.detail == "JSONDecodeError"
    assert str(e.value) == "ACCOUNT_POLICY_UNREADABLE: JSONDecodeError"


@pytest.mark.parametrize(
    "doc",
    [
        [],
        "allow",
        {"allow": {}},
        {"deny": []},
        {"allow": {}, "deny": [], "x": 1},
        {"allow": [], "deny": []},
        {"allow": {}, "deny": {}},
        {"allow": {}, "deny": DENIED_ACCOUNT},
        {"allow": None, "deny": []},
    ],
)
def test_account_policy_from_file_wrong_shape_has_exact_error(tmp_path: Path, doc: object) -> None:
    p = tmp_path / "accounts.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(AccountPolicyError) as e:
        AccountPolicy.from_file(p)
    assert e.value.codes == ("ACCOUNT_POLICY_INVALID",)
    assert e.value.detail == "expected exactly allow (object) and deny (list)"
    assert str(e.value) == "ACCOUNT_POLICY_INVALID: expected exactly allow (object) and deny (list)"


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        (0, Decimal(0)),
        (0.0, Decimal("0.0")),
        (0.5, Decimal("0.5")),
        (0.1, Decimal("0.1")),
        (1, Decimal(1)),
        (2500, Decimal(2500)),
        ("12.34", Decimal("12.34")),
        ("0", Decimal(0)),
    ],
)
def test_usd_exact_result(raw: object, want: Decimal) -> None:
    got = _usd(raw)
    assert isinstance(got, Decimal)
    assert got == want
    assert str(got) == str(want)


@pytest.mark.parametrize("raw", [True, False, None, [1], {"usd": 1}, Decimal(1), b"1", "abc", "", "1,000"])
def test_usd_not_a_number_has_exact_error(raw: object) -> None:
    with pytest.raises(ArmingError) as e:
        _usd(raw)
    assert e.value.codes == ("ARM_INVALID",)
    assert e.value.detail == "an amount is not a number"
    assert str(e.value) == "ARM_INVALID: an amount is not a number"


@pytest.mark.parametrize(
    "raw", [-1, -0.01, "-0.01", "nan", "NaN", "sNaN", "inf", "-Infinity", float("inf"), float("nan")]
)
def test_usd_negative_or_not_finite_has_exact_error(raw: object) -> None:
    with pytest.raises(ArmingError) as e:
        _usd(raw)
    assert e.value.codes == ("ARM_INVALID",)
    assert e.value.detail == "an amount is negative or not finite"
    assert str(e.value) == "ARM_INVALID: an amount is negative or not finite"


def test_usd_not_a_number_chains_the_decimal_error() -> None:
    with pytest.raises(ArmingError) as e:
        _usd("abc")
    assert isinstance(e.value.__cause__, InvalidOperation)


def test_arming_record_from_dict_builds_every_field() -> None:
    rec = ArmingRecord.from_dict(arm_doc(per_trade_max_loss_usd=0.1, max_positions=0, actor="owner.two"))
    assert rec == ArmingRecord(
        account_ref="live-main",
        env=Environment.LIVE,
        budgets_usd={"gap_hunter": Decimal(500), "options_clone": Decimal(300)},
        per_trade_max_loss_usd=Decimal("0.1"),
        per_day_max_loss_usd=Decimal(75),
        per_week_max_loss_usd=Decimal(150),
        max_positions=0,
        max_gross_usd=Decimal(2000),
        issued_at=dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.timezone(dt.timedelta(hours=-5))),
        expires_at=dt.datetime(2026, 12, 1, 16, 0, tzinfo=dt.timezone(dt.timedelta(hours=-5))),
        actor="owner.two",
    )
    assert str(rec.per_trade_max_loss_usd) == "0.1"
    assert type(rec.max_positions) is int
    assert rec.budget_for("options_clone") == Decimal(300)


def test_arming_record_reads_max_positions_and_budgets_from_the_doc() -> None:
    rec = ArmingRecord.from_dict(arm_doc(max_positions=7, budgets=[{"engine": "solo", "usd": 12.5}]))
    assert rec.max_positions == 7
    assert rec.budgets_usd == {"solo": Decimal("12.5")}
    assert rec.budget_for("gap_hunter") == 0


@pytest.mark.parametrize("doc", [arm_doc(type="disarm"), arm_doc(type="ARM"), [], "arm", None])
def test_arming_record_not_an_arm_record_has_exact_error(doc: Any) -> None:
    with pytest.raises(ArmingError) as e:
        ArmingRecord.from_dict(doc)
    assert e.value.codes == ("ARM_INVALID",)
    assert e.value.detail == "not an arm record"
    assert str(e.value) == "ARM_INVALID: not an arm record"


def test_arming_record_without_a_type_is_not_an_arm_record() -> None:
    doc = arm_doc()
    del doc["type"]
    with pytest.raises(ArmingError) as e:
        ArmingRecord.from_dict(doc)
    assert e.value.detail == "not an arm record"


@pytest.mark.parametrize("over", [{"env": "paper"}, {"extra": 1}, {"max_positions": 101}, {"actor": "Owner"}])
def test_arming_record_contract_problems_are_listed_in_the_detail(over: dict[str, object]) -> None:
    doc = arm_doc(**over)
    problems = contracts.errors("control", doc)
    assert problems
    with pytest.raises(ArmingError) as e:
        ArmingRecord.from_dict(doc)
    assert e.value.codes == ("ARM_INVALID",)
    assert e.value.detail == "; ".join(problems[:5])
    assert e.value.detail == "$: oneOf"


def test_arming_record_detail_lists_at_most_five_contract_problems(monkeypatch: pytest.MonkeyPatch) -> None:
    problems = [f"$.p{i}: type" for i in range(7)]
    monkeypatch.setattr(contracts, "errors", lambda name, doc: list(problems))
    with pytest.raises(ArmingError) as e:
        ArmingRecord.from_dict(arm_doc())
    assert e.value.codes == ("ARM_INVALID",)
    assert e.value.detail == "$.p0: type; $.p1: type; $.p2: type; $.p3: type; $.p4: type"


def test_arming_record_duplicate_engine_has_exact_error() -> None:
    with pytest.raises(ArmingError) as e:
        ArmingRecord.from_dict(
            arm_doc(
                budgets=[{"engine": "gap_hunter", "usd": 1}, {"engine": "solo", "usd": 1}, {"engine": "solo", "usd": 2}]
            )
        )
    assert e.value.codes == ("ARM_INVALID",)
    assert e.value.detail == "an engine has two budgets"
    assert str(e.value) == "ARM_INVALID: an engine has two budgets"


@pytest.mark.parametrize(
    "over",
    [{"issued_at": "2026-13-01T09:00:00-05:00"}, {"expires_at": "2026-12-01T25:00:00-05:00"}],
)
def test_arming_record_unparseable_time_has_exact_error(over: dict[str, object]) -> None:
    doc = arm_doc(**over)
    assert contracts.errors("control", doc) == []
    with pytest.raises(ArmingError) as e:
        ArmingRecord.from_dict(doc)
    assert e.value.codes == ("ARM_INVALID",)
    assert e.value.detail == "bad time"
    assert str(e.value) == "ARM_INVALID: bad time"
    assert isinstance(e.value.__cause__, FailClosedError)


@pytest.mark.parametrize("expires", ["2026-12-01T09:00:00-05:00", "2026-12-01T08:59:59-05:00", "2026-12-01T14:00:00Z"])
def test_arming_record_must_expire_after_it_is_issued(expires: str) -> None:
    with pytest.raises(ArmingError) as e:
        ArmingRecord.from_dict(arm_doc(issued_at="2026-12-01T09:00:00-05:00", expires_at=expires))
    assert e.value.codes == ("ARM_INVALID",)
    assert e.value.detail == "expires before it is issued"
    assert str(e.value) == "ARM_INVALID: expires before it is issued"


def test_arming_record_one_second_window_is_accepted() -> None:
    rec = ArmingRecord.from_dict(arm_doc(issued_at="2026-12-01T09:00:00-05:00", expires_at="2026-12-01T09:00:01-05:00"))
    assert rec.expires_at - rec.issued_at == dt.timedelta(seconds=1)


R22_DETAIL = "an arming ends on the New York day it was issued, by 16:30 ET"


@pytest.mark.parametrize(
    ("issued", "expires"),
    [
        ("2026-12-01T01:00:00Z", "2026-12-01T10:00:00-05:00"),  # issued the evening before, New York time
        ("2026-12-01T15:00:00-05:00", "2026-12-02T14:00:00-05:00"),
        ("2026-12-01T09:00:00-05:00", "2026-12-01T16:30:01-05:00"),
        ("2026-12-01T09:00:00-05:00", "2026-12-01T16:30:00.000001-05:00"),
        ("2026-12-01T13:00:00+00:00", "2026-12-01T22:00:00+00:00"),
    ],
)
def test_r22_rejection_has_exact_error(issued: str, expires: str) -> None:
    with pytest.raises(ArmingError) as e:
        ArmingRecord.from_dict(arm_doc(issued_at=issued, expires_at=expires))
    assert e.value.codes == ("ARM_INVALID",)
    assert e.value.detail == R22_DETAIL
    assert str(e.value) == f"ARM_INVALID: {R22_DETAIL}"


@pytest.mark.parametrize(
    ("issued", "expires"),
    [
        ("2026-12-01T09:00:00-05:00", "2026-12-01T16:30:00-05:00"),
        ("2026-12-01T00:00:00-05:00", "2026-12-01T16:29:59.999999-05:00"),
        ("2026-12-01T05:00:00Z", "2026-12-01T21:30:00Z"),
    ],
)
def test_r22_arming_within_the_new_york_day_is_accepted(issued: str, expires: str) -> None:
    rec = ArmingRecord.from_dict(arm_doc(issued_at=issued, expires_at=expires))
    assert rec.issued_at < rec.expires_at


@pytest.mark.parametrize(
    ("trade", "day", "week"),
    [(25, 25, 25), (0, 0, 0), (25, 75, 75), (25, 25, 150), (0.1, 0.1, 0.1)],
)
def test_arming_record_equal_loss_limits_are_accepted(trade: float, day: float, week: float) -> None:
    rec = ArmingRecord.from_dict(
        arm_doc(per_trade_max_loss_usd=trade, per_day_max_loss_usd=day, per_week_max_loss_usd=week)
    )
    assert (rec.per_trade_max_loss_usd, rec.per_day_max_loss_usd, rec.per_week_max_loss_usd) == (
        Decimal(str(trade)),
        Decimal(str(day)),
        Decimal(str(week)),
    )


@pytest.mark.parametrize(
    ("trade", "day", "week"),
    [(76, 75, 150), (25, 151, 150), (25, 75, 74), (0.2, 0.1, 0.3), (0.1, 0.3, 0.2)],
)
def test_arming_record_loss_limits_out_of_order_have_exact_error(trade: float, day: float, week: float) -> None:
    with pytest.raises(ArmingError) as e:
        ArmingRecord.from_dict(
            arm_doc(per_trade_max_loss_usd=trade, per_day_max_loss_usd=day, per_week_max_loss_usd=week)
        )
    assert e.value.codes == ("ARM_INVALID",)
    assert e.value.detail == "per-trade <= per-day <= per-week loss limits"
    assert str(e.value) == "ARM_INVALID: per-trade <= per-day <= per-week loss limits"


def test_arming_violations_window_boundaries() -> None:
    rec = ArmingRecord.from_dict(arm_doc())
    tiny = dt.timedelta(microseconds=1)
    assert arming_violations(rec, rec.issued_at, FAKE_LIVE_ACCOUNT, Environment.LIVE, POLICY) == []
    assert arming_violations(rec, rec.issued_at - tiny, FAKE_LIVE_ACCOUNT, Environment.LIVE, POLICY) == [
        "ARM_NOT_STARTED"
    ]
    assert arming_violations(rec, rec.expires_at - tiny, FAKE_LIVE_ACCOUNT, Environment.LIVE, POLICY) == []
    assert arming_violations(rec, rec.expires_at, FAKE_LIVE_ACCOUNT, Environment.LIVE, POLICY) == ["ARM_EXPIRED"]
    assert_armed(rec, rec.issued_at, FAKE_LIVE_ACCOUNT, Environment.LIVE, policy=POLICY)


def test_arming_violations_lists_every_reason_in_order() -> None:
    rec = ArmingRecord.from_dict(arm_doc())
    later = rec.expires_at + dt.timedelta(hours=1)
    assert arming_violations(rec, later, DENIED_ACCOUNT, "live", POLICY) == [
        "ARM_EXPIRED",
        "ENV_MISMATCH",
        "ACCOUNT_DENYLISTED",
        "ACCOUNT_MISMATCH",
    ]
    with pytest.raises(ArmingError) as e:
        assert_armed(rec, later, DENIED_ACCOUNT, "live", policy=POLICY)
    assert e.value.codes == ("ARM_EXPIRED", "ENV_MISMATCH", "ACCOUNT_DENYLISTED", "ACCOUNT_MISMATCH")
    assert str(e.value) == "ARM_EXPIRED, ENV_MISMATCH, ACCOUNT_DENYLISTED, ACCOUNT_MISMATCH"


def test_arming_violations_env_must_be_the_records_env() -> None:
    rec = dataclasses.replace(ArmingRecord.from_dict(arm_doc()), env=cast(Environment, "live"))
    assert arming_violations(rec, NOW, FAKE_LIVE_ACCOUNT, Environment.LIVE, POLICY) == ["ENV_MISMATCH"]


def test_arming_violations_checks_the_records_account_ref() -> None:
    rec = dataclasses.replace(ArmingRecord.from_dict(arm_doc()), account_ref="live-two")
    policy = AccountPolicy(allow={"live-main": FAKE_LIVE_ACCOUNT, "live-two": OTHER_ACCOUNT}, deny=frozenset())
    assert arming_violations(rec, NOW, OTHER_ACCOUNT, Environment.LIVE, policy) == []
    assert arming_violations(rec, NOW, FAKE_LIVE_ACCOUNT, Environment.LIVE, policy) == ["ACCOUNT_MISMATCH"]
