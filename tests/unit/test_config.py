from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from pydantic import SecretStr

from quantdesk_core.config import (
    HOSTS,
    ConfigError,
    Environment,
    FileSecrets,
    Host,
    base_url_for,
    parse_environment,
    read_secret,
)

SRC = Path(__file__).resolve().parents[2] / "src" / "quantdesk_core"


class DemoSecrets(FileSecrets):
    qd_demo_key: SecretStr


def test_environment_is_live_or_paper(  # D-032; was test_environment_has_exactly_one_value_live
) -> None:
    assert [e.value for e in Environment] == ["live", "paper"]
    assert parse_environment("live") is Environment.LIVE
    assert parse_environment("paper") is Environment.PAPER
    for bad in ("Live", "", None, "sandbox"):
        with pytest.raises(ConfigError):
            parse_environment(bad)


def test_m1_base_url_for_is_the_single_place_for_hosts() -> None:
    assert base_url_for(Environment.LIVE) == "https://api.alpaca.markets"
    assert base_url_for(Environment.LIVE, Host.DATA) == "https://data.alpaca.markets"
    assert set(HOSTS[Environment.LIVE]) == set(Host)
    with pytest.raises(ConfigError):
        base_url_for("live")  # type: ignore[arg-type]


def test_m1_no_broker_host_outside_config_and_no_paper_host_anywhere() -> None:
    host = re.compile(r"alpaca\.markets")
    offenders = [p.name for p in SRC.rglob("*.py") if p.name != "config.py" and host.search(p.read_text())]
    assert offenders == []
    # D-032: the paper trading host may appear in config.py only, beside the live hosts
    assert [p.name for p in SRC.rglob("*.py") if "paper-api" in p.read_text()] == ["config.py"]


def test_secrets_come_only_from_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "qd_demo_key").write_text("from-file\n")
    monkeypatch.setenv("qd_demo_key", "from-env")
    monkeypatch.setenv("QD_DEMO_KEY", "from-env")
    s = DemoSecrets.load(tmp_path)
    assert s.qd_demo_key.get_secret_value() == "from-file"


def test_an_env_var_never_stands_in_for_a_missing_secret_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("qd_demo_key", "from-env")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("qd_demo_key=from-dotenv\n")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    with pytest.raises(ConfigError) as e:
        DemoSecrets.load(secrets)
    assert e.value.codes == ("SECRET_MISSING",)
    assert "from-env" not in str(e.value)


def test_missing_dir_and_empty_secret_raise(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as e:
        DemoSecrets.load(tmp_path / "absent")
    assert e.value.codes == ("SECRET_DIR_MISSING",)
    (tmp_path / "qd_demo_key").write_text("  \n")
    with pytest.raises(ConfigError) as e:
        DemoSecrets.load(tmp_path)
    assert e.value.codes in (("SECRET_EMPTY",), ("SECRET_MISSING",))


def test_secret_value_is_never_in_the_repr(tmp_path: Path) -> None:
    (tmp_path / "qd_demo_key").write_text("s3cr3t-value")
    s = DemoSecrets.load(tmp_path)
    assert "s3cr3t-value" not in repr(s) and "s3cr3t-value" not in str(s)


def test_read_secret(tmp_path: Path) -> None:
    (tmp_path / "qd_one").write_text("v\n")
    assert read_secret("qd_one", tmp_path).get_secret_value() == "v"
    (tmp_path / "qd_empty").write_text("")
    (tmp_path / "qd_link").symlink_to(tmp_path / "qd_one")
    for name, code in (
        ("qd_missing", "SECRET_MISSING"),
        ("qd_empty", "SECRET_EMPTY"),
        ("qd_link", "SECRET_MISSING"),
        ("APCA_API_KEY_ID", "SECRET_BAD_NAME"),
        ("../qd_one", "SECRET_BAD_NAME"),
    ):
        with pytest.raises(ConfigError) as e:
            read_secret(name, tmp_path)
        assert e.value.codes == (code,)


def test_a_secret_field_must_be_named_qd(tmp_path: Path) -> None:
    class Bad(FileSecrets):
        api_key: SecretStr

    (tmp_path / "api_key").write_text("x")
    with pytest.raises(ConfigError):
        Bad.load(tmp_path)


def test_the_package_never_reads_the_environment_or_dotenv() -> None:
    offenders = []
    for p in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(p.read_text())):
            if isinstance(node, ast.Attribute) and node.attr in {"environ", "getenv", "environb"}:
                offenders.append(f"{p.name}:{node.lineno}")
            if isinstance(node, ast.Import | ast.ImportFrom):
                names = [a.name for a in node.names] + ([node.module] if isinstance(node, ast.ImportFrom) else [])
                if any(n and "dotenv" in n for n in names):
                    offenders.append(f"{p.name}:{node.lineno}")
    assert offenders == []


def test_r16_a_secret_file_that_is_not_utf8_is_a_config_error(tmp_path: Path) -> None:
    (tmp_path / "qd_demo_key").write_bytes(b"\xff\xfe")
    with pytest.raises(ConfigError) as e:
        DemoSecrets.load(tmp_path)
    assert e.value.codes == ("SECRET_UNREADABLE",)
    with pytest.raises(ConfigError) as e:
        read_secret("qd_demo_key", tmp_path)
    assert e.value.codes == ("SECRET_UNREADABLE",)


def test_r17_hosts_cannot_be_retargeted_at_runtime() -> None:
    with pytest.raises(TypeError):
        HOSTS[Environment.LIVE][Host.TRADING] = "https://elsewhere.example"  # type: ignore[index]
    with pytest.raises(TypeError):
        HOSTS[Environment.LIVE] = {}  # type: ignore[index]
    assert base_url_for(Environment.LIVE) == "https://api.alpaca.markets"


def test_r18_an_origin_has_no_path_and_a_url_may() -> None:
    from quantdesk_core.config import https_origin, https_url

    assert https_origin("https://api.telegram.org") == "https://api.telegram.org"
    with pytest.raises(ValueError):
        https_origin("https://evil.example/anything")
    assert https_url("https://api.example.test/ingest") == "https://api.example.test/ingest"
