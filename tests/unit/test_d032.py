"""D-032 (infra `docs/design/paper-account.md`, section 5 and 15): the owner's own paper account.

The environment is a fact of the account the owner chose, written once in the account policy. From it core derives the
two trading hosts, the key-pair file names and the direction of the account-number prefix check, and nothing else."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from quantdesk_core import contracts
from quantdesk_core.config import (
    ABSENT_MARKER,
    BROKER_KEY_FILES,
    HOSTS,
    ConfigError,
    Environment,
    Host,
    base_url_for,
    is_absent_marker,
    parse_environment,
    read_broker_keys,
)
from quantdesk_core.safety import (
    PAPER_PREFIX,
    AccountPolicy,
    AccountPolicyError,
    ArmingRecord,
    arming_violations,
)
from tests.unit.helpers import DENIED_ACCOUNT, FAKE_LIVE_ACCOUNT, FAKE_PAPER_ACCOUNT, NOW, OTHER_ACCOUNT, arm_doc

SRC = Path(__file__).resolve().parents[2] / "src" / "quantdesk_core"
OTHER_PAPER = "PAZZ0002"
LIVE = AccountPolicy(
    env=Environment.LIVE, account_ref="live-main", account_number=FAKE_LIVE_ACCOUNT, deny=frozenset({DENIED_ACCOUNT})
)
PAPER = AccountPolicy(
    env=Environment.PAPER,
    account_ref="paper-main",
    account_number=FAKE_PAPER_ACCOUNT,
    deny=frozenset({OTHER_PAPER, DENIED_ACCOUNT}),
)


# ---- config: the environment, its hosts and its key pair -------------------------------------------------------------


def test_d032_environment_has_live_and_paper_only() -> None:
    assert [e.value for e in Environment] == ["live", "paper"]
    assert parse_environment("live") is Environment.LIVE
    assert parse_environment("paper") is Environment.PAPER
    for bad in ("Live", "PAPER", "Paper", "", " paper", "paper ", None, "sandbox", 1, Environment):
        with pytest.raises(ConfigError) as e:
            parse_environment(bad)
        assert e.value.codes == ("ENV_UNKNOWN",)


def test_d032_paper_hosts_are_trading_only() -> None:
    assert dict(HOSTS[Environment.PAPER]) == {
        Host.TRADING: "https://paper-api.alpaca.markets",
        Host.TRADING_STREAM: "wss://paper-api.alpaca.markets/stream",
    }
    assert base_url_for(Environment.PAPER) == "https://paper-api.alpaca.markets"
    assert base_url_for(Environment.PAPER, Host.TRADING_STREAM) == "wss://paper-api.alpaca.markets/stream"
    for h in (Host.DATA, Host.DATA_STREAM_SIP, Host.DATA_STREAM_OPRA):
        with pytest.raises(ConfigError) as e:
            base_url_for(Environment.PAPER, h)
        assert e.value.codes == ("HOST_NOT_IN_ENV",)
    assert dict(HOSTS[Environment.LIVE]) == {  # unchanged
        Host.TRADING: "https://api.alpaca.markets",
        Host.TRADING_STREAM: "wss://api.alpaca.markets/stream",
        Host.DATA: "https://data.alpaca.markets",
        Host.DATA_STREAM_SIP: "wss://stream.data.alpaca.markets/v2/sip",
        Host.DATA_STREAM_OPRA: "wss://stream.data.alpaca.markets/v1beta1/opra",
    }
    with pytest.raises(TypeError):
        HOSTS[Environment.PAPER][Host.DATA] = "https://x"  # type: ignore[index]
    for bad in ("paper", "live", None):
        with pytest.raises(ConfigError) as e:
            base_url_for(bad)  # type: ignore[arg-type]
        assert e.value.codes == ("ENV_UNKNOWN",)


def test_d032_broker_key_files_name_each_envs_pair() -> None:
    assert dict(BROKER_KEY_FILES) == {
        Environment.LIVE: ("qd_alpaca_live_key_id", "qd_alpaca_live_secret_key"),
        Environment.PAPER: ("qd_alpaca_paper_key_id", "qd_alpaca_paper_secret_key"),
    }
    assert ABSENT_MARKER == "__qd_absent__"
    from quantdesk_core import pushover

    assert vars(pushover)["is_absent_marker"] is is_absent_marker  # pushover's reader uses config's one definition


def _pair(d: Path, env: Environment, key_id: str | None, secret: str | None) -> None:
    for name, value in zip(BROKER_KEY_FILES[env], (key_id, secret), strict=True):
        if value is not None:
            (d / name).write_text(value)


def test_d032_read_broker_keys_reads_the_envs_pair(tmp_path: Path) -> None:
    _pair(tmp_path, Environment.PAPER, "PKID\n", "  psecret \n")
    _pair(tmp_path, Environment.LIVE, ABSENT_MARKER, ABSENT_MARKER + "\n")
    k, s = read_broker_keys(Environment.PAPER, tmp_path)
    assert (k.get_secret_value(), s.get_secret_value()) == ("PKID", "psecret")
    assert "psecret" not in repr((k, s))


@pytest.mark.parametrize(
    ("key_id", "secret"),
    [
        (None, "s"),
        ("k", None),
        ("", "s"),
        ("k", "  \n"),
        (ABSENT_MARKER, "s"),
        ("k", ABSENT_MARKER + "\n"),
        (None, None),
    ],
)
def test_d032_read_broker_keys_absent(tmp_path: Path, key_id: str | None, secret: str | None) -> None:
    _pair(tmp_path, Environment.LIVE, key_id, secret)
    with pytest.raises(ConfigError) as e:
        read_broker_keys(Environment.LIVE, tmp_path)
    assert e.value.codes == ("BROKER_KEY_ABSENT",)


def test_d032_read_broker_keys_marker_counts_as_absent(tmp_path: Path) -> None:
    _pair(tmp_path, Environment.PAPER, ABSENT_MARKER, ABSENT_MARKER)
    with pytest.raises(ConfigError) as e:
        read_broker_keys(Environment.PAPER, tmp_path)
    assert e.value.codes == ("BROKER_KEY_ABSENT",)
    (tmp_path / "qd_alpaca_paper_key_id").write_text(" " + ABSENT_MARKER + "\n\n")  # stray blanks: still absent
    (tmp_path / "qd_alpaca_paper_secret_key").write_text("s")
    with pytest.raises(ConfigError) as e:
        read_broker_keys(Environment.PAPER, tmp_path)
    assert e.value.codes == ("BROKER_KEY_ABSENT",)


@pytest.mark.parametrize("which", [0, 1])
def test_d032_read_broker_keys_ambiguous(tmp_path: Path, which: int) -> None:
    _pair(tmp_path, Environment.PAPER, "k", "s")
    (tmp_path / BROKER_KEY_FILES[Environment.LIVE][which]).write_text("a-live-value")
    with pytest.raises(ConfigError) as e:
        read_broker_keys(Environment.PAPER, tmp_path)
    assert e.value.codes == ("BROKER_KEY_AMBIGUOUS",)
    assert "a-live-value" not in str(e.value)


def test_d032_read_broker_keys_absent_and_ambiguous_both_named(tmp_path: Path) -> None:
    _pair(tmp_path, Environment.LIVE, "k", "s")
    with pytest.raises(ConfigError) as e:
        read_broker_keys(Environment.PAPER, tmp_path)
    assert e.value.codes == ("BROKER_KEY_ABSENT", "BROKER_KEY_AMBIGUOUS")


def test_d032_read_broker_keys_other_pair_missing_is_fine(tmp_path: Path) -> None:
    _pair(tmp_path, Environment.LIVE, "k", "s")
    k, s = read_broker_keys(Environment.LIVE, tmp_path)
    assert (k.get_secret_value(), s.get_secret_value()) == ("k", "s")
    (tmp_path / "qd_alpaca_paper_key_id").write_text("")  # empty holds no value
    (tmp_path / "qd_alpaca_paper_secret_key").write_text(ABSENT_MARKER)
    assert read_broker_keys(Environment.LIVE, tmp_path)[0].get_secret_value() == "k"


def test_d032_read_broker_keys_unreadable_or_odd_files_fail_closed(tmp_path: Path) -> None:
    _pair(tmp_path, Environment.LIVE, "k", "s")
    (tmp_path / "qd_alpaca_paper_key_id").write_bytes(b"\xff\xfe")  # not UTF-8: cannot prove it is empty
    with pytest.raises(ConfigError) as e:
        read_broker_keys(Environment.LIVE, tmp_path)
    assert e.value.codes == ("BROKER_KEY_AMBIGUOUS",)
    (tmp_path / "qd_alpaca_paper_key_id").unlink()
    (tmp_path / "qd_alpaca_paper_key_id").mkdir()  # a folder in its place
    with pytest.raises(ConfigError) as e:
        read_broker_keys(Environment.LIVE, tmp_path)
    assert e.value.codes == ("BROKER_KEY_AMBIGUOUS",)
    (tmp_path / "qd_alpaca_paper_key_id").rmdir()
    (tmp_path / "qd_alpaca_live_secret_key").unlink()
    (tmp_path / "qd_alpaca_live_secret_key").symlink_to(tmp_path / "qd_alpaca_live_key_id")
    with pytest.raises(ConfigError) as e:
        read_broker_keys(Environment.LIVE, tmp_path)
    assert e.value.codes == ("BROKER_KEY_ABSENT",)  # a symlink is never read as a secret
    with pytest.raises(ConfigError) as e:
        read_broker_keys("live", tmp_path)  # type: ignore[arg-type]
    assert e.value.codes == ("ENV_UNKNOWN",)


@pytest.mark.parametrize("which", [0, 1])
def test_d032_read_broker_keys_other_pair_symlink_is_ambiguous(tmp_path: Path, which: int) -> None:
    """A symlink cannot be proved empty: in the other env's pair it may point at a usable key, so it is refused."""
    _pair(tmp_path, Environment.PAPER, "k", "s")
    target = tmp_path / "elsewhere"
    target.write_text("a-live-value")
    (tmp_path / BROKER_KEY_FILES[Environment.LIVE][which]).symlink_to(target)
    with pytest.raises(ConfigError) as e:
        read_broker_keys(Environment.PAPER, tmp_path)
    assert e.value.codes == ("BROKER_KEY_AMBIGUOUS",)
    (tmp_path / BROKER_KEY_FILES[Environment.LIVE][which]).unlink()
    (tmp_path / BROKER_KEY_FILES[Environment.LIVE][which]).symlink_to(tmp_path / "nowhere")  # dangling: still refused
    with pytest.raises(ConfigError) as e:
        read_broker_keys(Environment.PAPER, tmp_path)
    assert e.value.codes == ("BROKER_KEY_AMBIGUOUS",)


def test_m1_paper_host_only_in_config() -> None:
    offenders = [p.name for p in SRC.rglob("*.py") if p.name != "config.py" and "paper-api" in p.read_text()]
    assert offenders == []


# ---- the account policy ------------------------------------------------------------------------------------------------


def _write(tmp_path: Path, doc: Any) -> Path:
    p = tmp_path / "accounts.json"
    p.write_text(json.dumps(doc) if not isinstance(doc, str) else doc)
    return p


def test_d032_policy_from_file_exact(tmp_path: Path) -> None:
    p = _write(tmp_path, {"env": "paper", "allow": {"paper-main": "pazz0001 "}, "deny": [OTHER_PAPER, DENIED_ACCOUNT]})
    assert AccountPolicy.from_file(p) == PAPER
    p = _write(tmp_path, {"env": "live", "allow": {"live-main": FAKE_LIVE_ACCOUNT}, "deny": [DENIED_ACCOUNT]})
    assert AccountPolicy.from_file(p) == LIVE


def _refused(tmp_path: Path, doc: Any) -> AccountPolicyError:
    with pytest.raises(AccountPolicyError) as e:
        AccountPolicy.from_file(_write(tmp_path, doc))
    return e.value


@pytest.mark.parametrize("env", [None, "", "Paper", "LIVE", "sandbox", 1, ["paper"]])
def test_d032_policy_requires_env(tmp_path: Path, env: object) -> None:
    doc: dict[str, Any] = {"allow": {"live-main": FAKE_LIVE_ACCOUNT}, "deny": [DENIED_ACCOUNT]}
    assert _refused(tmp_path, doc).codes == ("ACCOUNT_POLICY_INVALID",)  # missing
    e = _refused(tmp_path, {**doc, "env": env})
    assert (e.codes, e.detail) == (("ACCOUNT_POLICY_INVALID",), "env")


@pytest.mark.parametrize(
    "allow",
    [
        {},
        {"live-main": FAKE_LIVE_ACCOUNT, "live-two": OTHER_ACCOUNT},
        [FAKE_LIVE_ACCOUNT],
        {"Live Main": FAKE_LIVE_ACCOUNT},
    ],
)
def test_d032_policy_exactly_one_allow(tmp_path: Path, allow: object) -> None:
    e = _refused(tmp_path, {"env": "live", "allow": allow, "deny": [DENIED_ACCOUNT]})
    assert e.codes == ("ACCOUNT_POLICY_INVALID",) and FAKE_LIVE_ACCOUNT not in str(e)


@pytest.mark.parametrize("deny", [[], {}, DENIED_ACCOUNT, None])
def test_d032_policy_deny_non_empty(tmp_path: Path, deny: object) -> None:
    e = _refused(tmp_path, {"env": "live", "allow": {"live-main": FAKE_LIVE_ACCOUNT}, "deny": deny})
    assert e.codes == ("ACCOUNT_POLICY_INVALID",)


def test_d032_policy_constructor_rules_and_detail_words() -> None:
    cases: list[tuple[dict[str, Any], str]] = [
        ({"env": "paper"}, "env"),
        ({"account_ref": "Live Main"}, "allow"),
        ({"account_ref": 7}, "allow"),
        ({"account_number": "x"}, "number"),
        ({"deny": frozenset()}, "deny"),
        ({"deny": frozenset({"bad"})}, "number"),
        ({"deny": frozenset({FAKE_LIVE_ACCOUNT.lower()})}, "denied"),
        ({"account_number": FAKE_PAPER_ACCOUNT}, "prefix"),
    ]
    base: dict[str, Any] = {
        "env": Environment.LIVE,
        "account_ref": "live-main",
        "account_number": FAKE_LIVE_ACCOUNT,
        "deny": frozenset({DENIED_ACCOUNT}),
    }
    for over, word in cases:
        with pytest.raises(AccountPolicyError) as e:
            AccountPolicy(**{**base, **over})
        assert (e.value.codes, e.value.detail) == (("ACCOUNT_POLICY_INVALID",), word), over
        assert FAKE_LIVE_ACCOUNT not in str(e.value) and FAKE_PAPER_ACCOUNT not in str(e.value)


def test_d032_policy_prefix_direction_paper(tmp_path: Path) -> None:
    e = _refused(tmp_path, {"env": "paper", "allow": {"paper-main": FAKE_LIVE_ACCOUNT}, "deny": [OTHER_PAPER]})
    assert (e.codes, e.detail) == (("ACCOUNT_POLICY_INVALID",), "prefix")


def test_d032_policy_prefix_direction_live(tmp_path: Path) -> None:
    e = _refused(tmp_path, {"env": "live", "allow": {"live-main": FAKE_PAPER_ACCOUNT}, "deny": [DENIED_ACCOUNT]})
    assert (e.codes, e.detail) == (("ACCOUNT_POLICY_INVALID",), "prefix")


@pytest.mark.parametrize(
    "doc",
    [
        {"env": "live", "allow": {"live-main": FAKE_LIVE_ACCOUNT}, "deny": [DENIED_ACCOUNT], "x": 1},
        {"env": "live", "allow": {"live-main": FAKE_LIVE_ACCOUNT}},
        {"env": "live", "deny": [DENIED_ACCOUNT]},
        [],
        "{",
    ],
)
def test_d032_policy_extra_key_refused(tmp_path: Path, doc: Any) -> None:
    assert _refused(tmp_path, doc).codes in (("ACCOUNT_POLICY_INVALID",), ("ACCOUNT_POLICY_UNREADABLE",))


def test_d032_policy_normalises_and_holds_one_account() -> None:
    pol = AccountPolicy(
        env=Environment.PAPER,
        account_ref="paper-main",
        account_number=" pazz0001\n",
        deny=frozenset({" zz000999 ", OTHER_PAPER.lower()}),
    )
    assert pol == PAPER
    assert (pol.env, pol.account_ref, pol.account_number, pol.deny) == (
        Environment.PAPER,
        "paper-main",
        "PAZZ0001",
        frozenset({"ZZ000999", "PAZZ0002"}),
    )
    assert PAPER_PREFIX == "PA"


def test_d032_violations_account_not_paper() -> None:
    assert PAPER.violations("paper-main", FAKE_PAPER_ACCOUNT) == []
    assert PAPER.violations("paper-main", FAKE_LIVE_ACCOUNT) == ["ACCOUNT_NOT_PAPER", "ACCOUNT_MISMATCH"]
    assert PAPER.violations("paper-main", OTHER_PAPER) == ["ACCOUNT_DENYLISTED", "ACCOUNT_MISMATCH"]
    assert PAPER.violations("paper-main", DENIED_ACCOUNT) == [
        "ACCOUNT_DENYLISTED",
        "ACCOUNT_NOT_PAPER",
        "ACCOUNT_MISMATCH",
    ]
    assert PAPER.violations("live-main", FAKE_PAPER_ACCOUNT) == ["ACCOUNT_REF_NOT_ALLOWED"]
    assert PAPER.violations("paper-main", "x") == ["ACCOUNT_UNREADABLE"]
    assert PAPER.violations("paper-main", None) == ["ACCOUNT_UNREADABLE"]
    assert PAPER.violations("paper-main", " pazz0001 ") == []


def test_d032_violations_account_is_paper_live_unchanged() -> None:
    assert LIVE.violations("live-main", FAKE_LIVE_ACCOUNT) == []
    assert LIVE.violations("live-main", FAKE_PAPER_ACCOUNT) == ["ACCOUNT_IS_PAPER", "ACCOUNT_MISMATCH"]
    assert LIVE.violations("live-main", OTHER_ACCOUNT) == ["ACCOUNT_MISMATCH"]
    assert LIVE.violations("live-main", DENIED_ACCOUNT) == ["ACCOUNT_DENYLISTED", "ACCOUNT_MISMATCH"]
    assert LIVE.violations("paper-main", FAKE_LIVE_ACCOUNT) == ["ACCOUNT_REF_NOT_ALLOWED"]
    assert LIVE.violations("paper-main", OTHER_ACCOUNT) == ["ACCOUNT_REF_NOT_ALLOWED"]


def test_d032_env_mismatch_record_vs_policy() -> None:
    paper_rec = ArmingRecord.from_dict(arm_doc(env="paper", account_ref="paper-main"))
    live_rec = ArmingRecord.from_dict(arm_doc())
    assert paper_rec.env is Environment.PAPER
    assert arming_violations(paper_rec, NOW, FAKE_PAPER_ACCOUNT, Environment.PAPER, PAPER) == []
    assert arming_violations(live_rec, NOW, FAKE_LIVE_ACCOUNT, Environment.LIVE, LIVE) == []
    # a paper record under a live policy, and the reverse
    assert "ENV_MISMATCH" in arming_violations(paper_rec, NOW, FAKE_LIVE_ACCOUNT, Environment.LIVE, LIVE)
    assert "ENV_MISMATCH" in arming_violations(paper_rec, NOW, FAKE_PAPER_ACCOUNT, Environment.PAPER, LIVE)
    assert "ENV_MISMATCH" in arming_violations(live_rec, NOW, FAKE_PAPER_ACCOUNT, Environment.PAPER, PAPER)
    assert "ENV_MISMATCH" in arming_violations(live_rec, NOW, FAKE_LIVE_ACCOUNT, Environment.LIVE, PAPER)
    assert arming_violations(paper_rec, NOW, FAKE_PAPER_ACCOUNT, Environment.LIVE, PAPER) == ["ENV_MISMATCH"]
    # a string is never an environment
    assert arming_violations(paper_rec, NOW, FAKE_PAPER_ACCOUNT, "paper", PAPER) == ["ENV_MISMATCH"]
    assert arming_violations(live_rec, NOW, FAKE_LIVE_ACCOUNT, "live", LIVE) == ["ENV_MISMATCH"]


# ---- contracts ---------------------------------------------------------------------------------------------------------


def test_d032_control_env_enum() -> None:
    assert contracts.errors("control", arm_doc(env="paper")) == []
    assert contracts.errors("control", arm_doc(env="live")) == []
    for bad in ("Paper", "sandbox", "", None):
        assert contracts.errors("control", arm_doc(env=bad)) != []
    assert contracts.schema("control")["$defs"]["arm"]["properties"]["schema"]["const"] == "quantdesk/control@1"


def _snap(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": "quantdesk/snapshot@2",
        "env": "paper",
        "as_of": "2026-12-01T10:00:00-05:00",
        "account_ref": "paper-main",
        "armed": False,
        "arm_expires_at": None,
        "kill_state": 0,
        "engines": [],
    }
    doc.update(over)
    return doc


def test_d032_snapshot_v2_requires_env() -> None:
    s = contracts.schema("snapshot")
    assert s["properties"]["schema"]["const"] == "quantdesk/snapshot@2"
    assert "env" in s["required"] and s["properties"]["env"] == {"enum": ["live", "paper"]}
    ok = _snap()
    assert contracts.errors("snapshot", ok) == [], contracts.errors("snapshot", ok)
    assert contracts.errors("snapshot", _snap(env="live")) == []
    no_env = {k: v for k, v in ok.items() if k != "env"}
    assert contracts.errors("snapshot", no_env) == ["$: required"]
    for bad in ("Paper", "", None, "sandbox"):
        assert contracts.errors("snapshot", _snap(env=bad)) == ["$.env: enum"]


def test_d032_snapshot_v1_refused_by_v2() -> None:
    v1 = {k: v for k, v in _snap(schema="quantdesk/snapshot@1").items() if k != "env"}
    assert contracts.errors("snapshot_v1", v1) == []  # @1 kept, frozen, for one release
    assert contracts.errors("snapshot", v1) != []  # @2 refuses @1
    assert contracts.errors("snapshot_v1", _snap()) != []  # and @1 refuses @2
    v1_schema = contracts.schema("snapshot_v1")
    assert v1_schema["properties"]["schema"]["const"] == "quantdesk/snapshot@1"
    assert "env" not in v1_schema["properties"]


def test_d032_snapshot_v1_is_the_0_3_1_file_with_its_own_id() -> None:
    """The frozen copy is the v0.3.1 snapshot schema byte for byte, except its `$id` (one id per file, so a reader can
    load both in one validator registry)."""
    d = Path(__file__).resolve().parents[2] / "contracts"
    v1 = (d / "snapshot_v1.schema.json").read_text(encoding="utf-8")
    was = v1.replace("/quantdesk/snapshot_v1.schema.json", "/quantdesk/snapshot.schema.json", 1)
    import hashlib

    assert (
        hashlib.sha256(was.encode()).hexdigest() == "ff42265cbc60c9187058e139d222a9c70e92affc895b3c18eb94526a5797e3f0"
    )


# ---- rule 1 wording ----------------------------------------------------------------------------------------------------


def test_d032_no_paper_profile_wording_and_env_sentence() -> None:
    root = Path(__file__).resolve().parents[2]
    agents = (root / "AGENTS.md").read_text(encoding="utf-8")
    assert "paper profile" not in agents
    assert "No setting, flag or default selects an environment" in agents
    assert "## Owner-only (D-030, D-032)" in agents
    for p in SRC.rglob("*.py"):
        assert not re.search(r"paper profile", p.read_text(), re.I), p.name


# ---- review of #16 (core 0.4.0): fixed before the tag ------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        '{"env": "live", "env": "paper", "allow": {"live-main": "ZZ000111"}, "deny": ["ZZ000999"]}',
        '{"env": "live", "allow": {"live-main": "ZZ000111", "live-main": "ZZ000222"}, "deny": ["ZZ000999"]}',
        '{"env": "live", "allow": {"live-main": "ZZ000111"}, "deny": ["ZZ000999"], "deny": ["ZZ000888"]}',
    ],
)
def test_d032_policy_duplicate_keys_refused(tmp_path: Path, text: str) -> None:
    """json.loads keeps the last of two equal keys, so a second `allow` entry under the same ref (or a second `env`)
    would silently replace the first: a duplicate anywhere is refused."""
    e = _refused(tmp_path, text)
    assert (e.codes, e.detail) == (("ACCOUNT_POLICY_INVALID",), "keys")


@pytest.mark.parametrize("deny", [[["x"]], [{}], [["ZZ000999"]], [{"a": "ZZ000999"}], [1234567], [None], [True]])
def test_d032_policy_malformed_deny_entry_is_invalid(tmp_path: Path, deny: object) -> None:
    e = _refused(tmp_path, {"env": "live", "allow": {"live-main": FAKE_LIVE_ACCOUNT}, "deny": deny})
    assert (e.codes, e.detail) == (("ACCOUNT_POLICY_INVALID",), "number")


@pytest.mark.parametrize("number", [[FAKE_LIVE_ACCOUNT], {"n": FAKE_LIVE_ACCOUNT}, 12345678, None, True])
def test_d032_policy_malformed_allow_number_is_invalid(tmp_path: Path, number: object) -> None:
    e = _refused(tmp_path, {"env": "live", "allow": {"live-main": number}, "deny": [DENIED_ACCOUNT]})
    assert (e.codes, e.detail) == (("ACCOUNT_POLICY_INVALID",), "number")


@pytest.mark.parametrize("number", ["1234567ß", "PA12345ı", "ZZ00011ı", "ＺＺ000111"])
def test_d032_non_ascii_account_number_is_unreadable(number: str) -> None:
    """`str.upper` maps some non-ASCII letters to ASCII (`ß` to `SS`, dotless i (U+0131) to `I`): the number must be ASCII
    before it is upper-cased, or a look-alike would pass as an account number."""
    assert LIVE.violations("live-main", number) == ["ACCOUNT_UNREADABLE"]
    assert PAPER.violations("paper-main", number) == ["ACCOUNT_UNREADABLE"]
    with pytest.raises(AccountPolicyError) as e:
        AccountPolicy(
            env=Environment.LIVE, account_ref="live-main", account_number=number, deny=frozenset({DENIED_ACCOUNT})
        )
    assert e.value.detail == "number"


@pytest.mark.parametrize(
    ("raw", "absent"),
    [
        (ABSENT_MARKER, True),
        (ABSENT_MARKER + "\n", True),
        (ABSENT_MARKER + "\n\n", False),
        (" " + ABSENT_MARKER, False),
        (ABSENT_MARKER + " \n", False),
        (ABSENT_MARKER + "\r\n", False),
    ],
)
def test_d032_absent_is_the_marker_and_at_most_one_newline(tmp_path: Path, raw: str, absent: bool) -> None:
    """One definition of absent, the same as pushover's: exactly the marker, optionally followed by one newline. A
    file that only strips to the marker is neither absent nor a key: the env's own pair refuses it as absent (no key),
    another env's pair as ambiguous (not provably empty)."""
    from quantdesk_core import pushover

    _pair(tmp_path, Environment.PAPER, "k", "s")
    (tmp_path / "qd_alpaca_live_key_id").write_text(raw)
    if absent:
        assert read_broker_keys(Environment.PAPER, tmp_path)[0].get_secret_value() == "k"
    else:
        with pytest.raises(ConfigError) as e:
            read_broker_keys(Environment.PAPER, tmp_path)
        assert e.value.codes == ("BROKER_KEY_AMBIGUOUS",)
    _pair(tmp_path, Environment.LIVE, None, "s")
    with pytest.raises(ConfigError) as e:
        read_broker_keys(Environment.LIVE, tmp_path)
    assert "BROKER_KEY_ABSENT" in e.value.codes
    (tmp_path / pushover.TOKEN_FILE).write_text(raw)
    assert (pushover._read(tmp_path / pushover.TOKEN_FILE)[0] == "absent") is absent
