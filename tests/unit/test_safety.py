from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

import pytest

from quantdesk_core import contracts
from quantdesk_core.config import Environment
from quantdesk_core.safety import (
    AccountPolicy,
    AccountPolicyError,
    ArmingError,
    ArmingRecord,
    DisarmReason,
    LiveFlag,
    LiveFlagError,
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
