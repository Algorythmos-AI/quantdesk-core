"""Core's HTTP client and its lines through the proxy. The client, the channels and the library are the real ones; the
proxy and the servers behind it are made up, over a pair of local sockets: no network."""

from __future__ import annotations

import contextlib
import os
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import certifi
import httpcore
import httpx
import pytest
from httpcore._backends.sync import SyncBackend, SyncStream
from pydantic import SecretStr

from quantdesk_core import pushover, telegram
from quantdesk_core.alerts import PushoverChannel, TelegramChannel
from quantdesk_core.config import http_client, http_transport
from quantdesk_core.hc import HealthChecks

PROXY = ("proxy", 3128)
URL = "http://proxy:3128"
ASK = "https://hc-ping.com/x"
HOSTS = ("api.telegram.org", "api.pushover.net", "hc-ping.com")
PAGE = {"title": "TEST", "message": "a page", "priority": 5}


@pytest.fixture(scope="session")
def cert(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    d = tmp_path_factory.mktemp("cert")
    c, k = d / "c.pem", d / "k.pem"
    names = ",".join(f"DNS:{h}" for h in HOSTS)
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-keyout", str(k), "-out", str(c),
         "-subj", "/CN=servers", "-addext", f"subjectAltName={names}"],
        check=True, capture_output=True,
    )  # fmt: skip
    return c, k


class Way:
    """The proxy and the servers behind it. `mode`: what happens once a line is asked for."""

    def __init__(self, cert: tuple[Path, Path]) -> None:
        self.mode, self.lines, self.asked = "well", 0, list[str]()
        self.to: set[tuple[str, int]] = set()  # every address a client opened a line to
        self.modes: dict[str, str] = {}  # for one thread's lines, by its name
        self.go = threading.Event()  # what an answer to `/held` waits for
        self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._tls.load_cert_chain(*map(str, cert))

    def open_line(self, host: str, port: int, **_k: object) -> SyncStream:
        self.to.add((host, port))
        ours, far = socket.socketpair()
        mode = self.modes.get(threading.current_thread().name, self.mode)
        threading.Thread(target=self._one, args=(far, mode), daemon=True).start()
        return SyncStream(ours)

    @staticmethod
    def _head(c: socket.socket, start: bytes = b"") -> bytes:
        got = b""
        while b"\r\n\r\n" not in got:
            more = c.recv(4096)
            if not more or not (got + more).startswith(start):
                raise OSError("closed, or not asked as a proxy")
            got += more
        return got

    def _one(self, c: socket.socket, mode: str) -> None:
        with c, contextlib.suppress(Exception):  # the client's side is what is tested
            self._head(c, b"CONNECT ")
            self.lines += 1
            c.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            if mode in ("break", "stall"):
                c.recv(65536)
                if mode == "stall":
                    c.recv(65536)  # until the client gives up
                return
            with self._tls.wrap_socket(c, server_side=True) as t:
                while True:
                    self._answer(t, self._head(t))

    def _answer(self, t: ssl.SSLSocket, got: bytes) -> None:
        head, _, body = got.partition(b"\r\n\r\n")
        size = next((int(x.split(b":")[1]) for x in head.split(b"\r\n") if x.lower().startswith(b"content-length")), 0)
        while len(body) < size:
            body += t.recv(4096)
        path = head.split(b" ")[1].decode()
        self.asked.append(path)
        if path == "/held":
            self.go.wait(20)
        raw = b'{"ok": true, "status": 1}'
        t.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(raw) + raw)


@pytest.fixture
def way(cert: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> Iterator[Way]:
    w = Way(cert)
    monkeypatch.setattr(SyncBackend, "connect_tcp", w.open_line)
    monkeypatch.setattr(certifi, "where", lambda: str(cert[0]))
    yield w
    w.go.set()
    assert w.to <= {PROXY}, "a line went past the proxy"


def _pool(client: httpx.Client) -> Any:
    return client._transport._pool  # type: ignore[attr-defined]


def _fail(client: httpx.Client, way: Way, n: int, mode: str = "break", url: str = ASK) -> set[str]:
    way.mode, said = mode, set()
    for _ in range(n):
        with pytest.raises(httpx.HTTPError) as e:
            client.get(url)
        said.add(type(e.value).__name__)
    way.mode = "well"
    return said


def _telegram() -> Callable[[], bool]:
    target = telegram.TelegramTarget(SecretStr("1:made-up"), 1)
    c = TelegramChannel(target, telegram.DEFAULT_BASE, None, URL)
    return lambda: c.post(PAGE) == "sent"


def _pushover() -> Callable[[], bool]:
    target = pushover.PushoverTarget(SecretStr("a" * 30), SecretStr("u" * 30))
    c = PushoverChannel(target, pushover.DEFAULT_BASE, None, URL)
    return lambda: c.post(PAGE) == "sent"


def _ping() -> Callable[[], bool]:
    h = HealthChecks(SecretStr("made-up"), "host", proxy=URL)
    return lambda: h.ping("qd-test")


@pytest.mark.parametrize("make", [_telegram, _pushover, _ping], ids=["telegram", "pushover", "the ping"])
def test_client_lines_after_a_bad_time_the_next_message_goes_out_once(
    way: Way, make: Callable[[], Callable[[], bool]]
) -> None:
    send = make()
    way.mode = "break"
    assert not any(send() for _ in range(100))
    assert way.asked == []
    way.mode = "well"
    assert send()
    assert len(way.asked) == 1


@pytest.mark.parametrize(("mode", "error"), [("break", "ConnectError"), ("stall", "ConnectTimeout")])
def test_client_lines_none_is_left_behind_and_the_error_is_the_requests_own(way: Way, mode: str, error: str) -> None:
    with http_client(0.2 if mode == "stall" else 5.0, URL) as c:
        assert _fail(c, way, 3, mode) == {error}
        files = len(os.listdir("/dev/fd"))
        assert _fail(c, way, 12, mode) == {error}
        assert _pool(c).connections == [] and _pool(c)._requests == []
        end = time.monotonic() + 5
        while len(os.listdir("/dev/fd")) > files + 1 and time.monotonic() < end:
            time.sleep(0.01)  # the far end closes its own a moment later
        assert len(os.listdir("/dev/fd")) <= files + 1


def test_client_lines_after_a_bad_time_five_questions_share_one_line(way: Way) -> None:
    with http_client(5.0, URL) as c:
        _fail(c, way, 25)
        for _ in range(5):
            assert c.get(ASK).status_code == 200
        assert way.lines == 26


def test_client_lines_a_slow_answer_is_not_cut_by_failures_beside_it(way: Way) -> None:
    with http_client(20.0, URL) as c:
        got: list[int] = []
        t = threading.Thread(target=lambda: got.append(c.get("https://hc-ping.com/held").status_code))
        t.start()
        end = time.monotonic() + 5
        while way.asked != ["/held"] and time.monotonic() < end:
            time.sleep(0.01)
        _fail(c, way, 30, url="https://api.telegram.org/x")
        assert got == [] and way.asked == ["/held"]
        way.go.set()
        t.join(5)
        assert got == [200] and way.asked == ["/held"]


def test_client_lines_one_that_opens_is_not_touched_by_a_failure_beside_it(
    way: Way, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, at, go = ssl.SSLContext.wrap_socket, threading.Event(), threading.Event()

    def wrap(self: ssl.SSLContext, *a: Any, **k: Any) -> ssl.SSLSocket:
        if threading.current_thread().name == "the page":
            at.set()
            go.wait(10)
        return real(self, *a, **k)

    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap)
    with http_client(20.0, URL) as c:
        got: list[int] = []
        t = threading.Thread(target=lambda: got.append(c.get(ASK).status_code), name="the page")
        t.start()
        assert at.wait(5)
        _fail(c, way, 30, url="https://api.telegram.org/x")
        go.set()
        t.join(5)
        assert got == [200] and way.asked == ["/x"]


class Taken(httpcore.ConnectionInterface):
    def __init__(self, error: BaseException, at_close: Exception | None = None) -> None:
        self.error, self.at_close, self.closed = error, at_close, 0

    def handle_request(self, request: httpcore.Request) -> httpcore.Response:
        raise self.error

    def close(self) -> None:
        self.closed += 1
        if self.at_close is not None:
            raise self.at_close


@pytest.mark.parametrize(
    ("error", "at_close", "closed"),
    [
        (httpcore.ConnectionNotAvailable(), None, 0),  # another request has it, and would lose its answer
        (httpcore.ConnectError(), None, 1),
        (RuntimeError("not the library's"), None, 1),
        (KeyboardInterrupt(), None, 1),
        (httpcore.ReadTimeout(), OSError("at the close"), 1),  # the request's own error is told, not this one
    ],
    ids=["taken by another", "failed", "another kind", "stopped", "its close fails too"],
)
def test_client_lines_only_the_line_of_a_failed_request_is_closed_and_its_error_told(
    error: BaseException, at_close: Exception | None, closed: int
) -> None:
    from quantdesk_core.lines import Line

    line = Taken(error, at_close)
    with pytest.raises(type(error)) as e:
        Line(line).handle_request(httpcore.Request("GET", "https://server.test/"))
    assert e.value is error and line.closed == closed


def test_client_lines_the_pinned_library_has_the_place_this_needs(way: Way) -> None:
    from quantdesk_core.lines import Line

    assert (httpx.__version__, httpcore.__version__) == ("0.29.0", "1.0.9"), "read lines.py before a new version"
    with http_client(5.0, URL) as c:
        assert c.get(ASK).status_code == 200
        (line,) = _pool(c).connections
        assert isinstance(line, Line)


@pytest.mark.parametrize("name", ["_pool", "create_connection"])
def test_client_lines_without_that_place_the_transport_is_the_librarys_own(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A client that starts and fails as before, never one that cannot start."""
    from quantdesk_core.lines import ClosingTransport

    real = getattr
    monkeypatch.setattr(
        "quantdesk_core.lines.getattr", lambda o, n, *d: d[0] if n == name else real(o, n, *d), raising=False
    )
    with ClosingTransport(URL) as t:
        assert "create_connection" not in vars(t._pool)


@pytest.mark.parametrize("proxy", [None, URL], ids=["direct", "proxy"])
def test_client_lines_the_way_out_and_its_limits_are_the_librarys_own(
    monkeypatch: pytest.MonkeyPatch, proxy: str | None
) -> None:
    ours: Any = http_transport(proxy)._pool
    own: Any = httpx.HTTPTransport(trust_env=False, proxy=proxy)._pool
    same = ("_max_connections", "_max_keepalive_connections", "_keepalive_expiry", "_http1", "_http2", "_retries")
    assert type(ours) is type(own) and [getattr(ours, n) for n in same] == [getattr(own, n) for n in same]
    assert ours._ssl_context.verify_mode is ssl.CERT_REQUIRED and ours._ssl_context.check_hostname
    monkeypatch.setenv("SSL_CERT_FILE", "/nowhere")
    http_transport(proxy).close()  # the environment names no other authority
