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
        clock=lambda: 100.0,
        sleep=lambda s: pytest.fail("must not wait past the deadline"),
    )
    assert p.send(b"{}", tries=5, deadline=101.0).code == "network_ConnectError"
    assert p.send(b"x" * 4_000_001).code == "body_too_large"


@pytest.mark.parametrize("url", ["http://api.example.test", "https://u@api.example.test", "https://a.test/?q=1"])
def test_publisher_refuses_a_url_that_is_not_plain_https(url: str) -> None:
    with pytest.raises(ValueError):
        Publisher(url, "gateway-1", KEY)
