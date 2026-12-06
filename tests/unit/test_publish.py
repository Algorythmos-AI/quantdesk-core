from __future__ import annotations

import hashlib
import hmac
from collections.abc import Callable

import httpx
import pytest
from pydantic import SecretStr

from quantdesk_core.publish import KEY_HEADER, SIG_HEADER, TS_HEADER, Publisher, sign, verify

KEY = SecretStr("k" * 32)


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def test_sign_is_hmac_sha256_over_ts_dot_body() -> None:
    want = hmac.new(b"k" * 32, b"1764421800." + b'{"a":1}', hashlib.sha256).hexdigest()
    assert sign(b'{"a":1}', KEY, 1764421800) == f"sha256={want}"


def test_send_signs_and_the_receiver_verifies() -> None:
    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(202)

    p = Publisher("https://api.example.test/ingest", "gateway-1", KEY, client=_client(ok), clock=lambda: 1764421800.5)
    res = p.send(b'{"a":1}')
    assert res.ok and res.code == "http_202"
    h = dict(seen[0].headers)
    assert h[TS_HEADER] == "1764421800" and h[KEY_HEADER] == "gateway-1"
    assert verify(seen[0].content, h, {"gateway-1": KEY}, now=1764421810) == "gateway-1"


@pytest.mark.parametrize(
    ("mutate", "now"),
    [
        (lambda h: {**h, SIG_HEADER: "sha256=" + "0" * 64}, 1764421800),
        (lambda h: {**h, KEY_HEADER: "someone-else"}, 1764421800),
        (lambda h: {**h, TS_HEADER: "1764421801"}, 1764421800),
        (lambda h: h, 1764421800 + 301),
        (lambda h: {k: v for k, v in h.items() if k != TS_HEADER}, 1764421800),
    ],
)
def test_verify_refuses_a_bad_or_stale_signature(mutate: Callable[[dict[str, str]], dict[str, str]], now: int) -> None:
    body = b'{"a":1}'
    h = {TS_HEADER: "1764421800", KEY_HEADER: "gateway-1", SIG_HEADER: sign(body, KEY, 1764421800)}
    assert verify(body, mutate(h), {"gateway-1": KEY}, now=now) == ""
    assert verify(body + b" ", h, {"gateway-1": KEY}, now=1764421800) == ""


def test_send_retries_transient_failures_then_reports_a_code() -> None:
    calls = {"n": 0}
    waits: list[float] = []

    def flaky(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectTimeout("t")
        return httpx.Response(503, text="secret upstream detail")

    p = Publisher("https://api.example.test/ingest", "gateway-1", KEY, client=_client(flaky), sleep=waits.append)
    res = p.send(b"{}", tries=3)
    assert not res.ok and res.code == "http_503" and calls["n"] == 3 and waits == [2.0, 4.0]


@pytest.mark.parametrize(("status", "ok"), [(409, True), (401, False), (422, False), (302, False), (307, False)])
def test_send_final_statuses_and_refused_redirects(status: int, ok: bool) -> None:
    calls = {"n": 0}

    def h(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(status, headers={"location": "https://evil.test/"})

    res = Publisher("https://api.example.test/i", "gateway-1", KEY, client=_client(h), sleep=lambda s: None).send(b"{}")
    assert res.ok is ok and calls["n"] == 1


def test_send_respects_the_deadline_and_body_limit() -> None:
    def down(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("x")

    p = Publisher(
        "https://api.example.test/i",
        "gateway-1",
        KEY,
        client=_client(down),
        clock=lambda: 1764421800.0,
        sleep=lambda s: pytest.fail("must not wait past the deadline"),
    )
    assert p.send(b"{}", tries=5, deadline=1764421801.0).code == "network_ConnectError"
    assert p.send(b"x" * 4_000_001).code == "body_too_large"


@pytest.mark.parametrize("url", ["http://api.example.test", "https://u@api.example.test", "https://a.test/?q=1"])
def test_publisher_refuses_a_url_that_is_not_plain_https(url: str) -> None:
    with pytest.raises(ValueError):
        Publisher(url, "gateway-1", KEY)


# ---- R4, R5: one canonical spelling, and a malformed request is a refusal, never an exception --------------------


def _good() -> tuple[bytes, dict[str, str]]:
    body = b'{"a":1}'
    return body, {TS_HEADER: "1764421800", KEY_HEADER: "gateway-1", SIG_HEADER: sign(body, KEY, 1764421800)}


@pytest.mark.parametrize(
    "ts",
    [
        "01764421800",
        "+1764421800",
        " 1764421800",
        "1764421800 ",
        "1764421800\n",
        "١٧٦٤٤٢١٨٠٠",
        "²",
        "",
        "17644218000",
        "176442180",
        "1.7644218e9",
        "0x6929d6a8",
    ],
)
def test_r4_verify_accepts_only_a_ten_digit_ascii_timestamp(ts: str) -> None:
    body, h = _good()
    assert verify(body, h, {"gateway-1": KEY}, now=1764421800) == "gateway-1"
    assert verify(body, {**h, TS_HEADER: ts}, {"gateway-1": KEY}, now=1764421800) == ""


@pytest.mark.parametrize(
    "sig",
    [
        "",
        "sha256=",
        "SHA256=" + "a" * 64,
        "sha256=" + "A" * 64,
        "sha256=" + "é" * 64,
        "sha256=" + "a" * 63,
        "sha256=" + "a" * 65,
        "x" * 71,
    ],
)
def test_r5_verify_refuses_malformed_signatures_without_raising(sig: str) -> None:
    body, h = _good()
    assert verify(body, {**h, SIG_HEADER: sig}, {"gateway-1": KEY}, now=1764421800) == ""


def test_r5_verify_never_raises_on_odd_header_types() -> None:
    body, h = _good()
    for odd in ({**h, TS_HEADER: 1764421800}, {**h, KEY_HEADER: None}, {**h, "x-qd-key-id": "ünïcode"}, {}):
        assert verify(body, odd, {"gateway-1": KEY}, now=1764421800) == ""  # type: ignore[arg-type]


def test_publisher_retries_are_signed_at_later_seconds() -> None:
    seen: list[httpx.Request] = []

    def down(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(503)

    p = Publisher(
        "https://api.example.test/i",
        "gateway-1",
        KEY,
        client=_client(down),
        clock=lambda: 1764421800.9,
        sleep=lambda s: None,
    )
    p.send(b"{}", tries=3)
    assert [r.headers[TS_HEADER] for r in seen] == ["1764421800", "1764421801", "1764421802"]


# ---- R6, R7: the default client --------------------------------------------------------------------------------


def test_r7_default_client_ignores_the_environment_and_refuses_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://evil.example:3128")
    p = Publisher("https://api.example.test/i", "gateway-1", KEY)
    assert p._client.follow_redirects is False and p._client.trust_env is False
    q = Publisher("https://api.example.test/i", "gateway-1", KEY, proxy="http://squid:3128")
    assert q._client.trust_env is False
    for bad in ("http://squid", "https://squid:3128", "http://evil.example:3128", "http://10.0.0.1:3128"):
        with pytest.raises(ValueError):
            Publisher("https://api.example.test/i", "gateway-1", KEY, proxy=bad)


def test_n2_signing_never_runs_ahead_of_the_clock() -> None:
    clock = {"t": 1764421800.0}
    stamps: list[tuple[float, int]] = []

    def ok(req: httpx.Request) -> httpx.Response:
        stamps.append((clock["t"], int(req.headers[TS_HEADER])))
        return httpx.Response(202)

    p = Publisher("https://api.example.test/i", "gateway-1", KEY, client=_client(ok), clock=lambda: clock["t"])
    for i in range(10):  # 10 different bodies over 10 s
        p.send(f'{{"n":{i}}}'.encode())
        clock["t"] += 1.0
    assert all(abs(ts - t) <= 1 for t, ts in stamps)
    stamps.clear()
    for i in range(400):  # a burst of 400 different bodies in one second
        p.send(f'{{"b":{i}}}'.encode())
    assert {ts for _, ts in stamps} == {int(clock["t"])}
    p.send(b'{"b":399}')  # the same body again, same second: moved on by one
    assert stamps[-1][1] == int(clock["t"]) + 1
