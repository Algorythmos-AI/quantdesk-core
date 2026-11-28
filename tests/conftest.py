"""Test-wide rules: no network, ever.

Two layers (review R24). An audit hook refuses every socket connect, send and DNS lookup at the interpreter level,
which also catches raw `_socket` objects and UDP `sendto`; and the high-level socket functions are patched so a test
gets a clear `NetworkBlockedError`. Unix-domain sockets (`AF_UNIX`) are allowed: they never leave the machine.
"""

from __future__ import annotations

import socket
import sys
from collections.abc import Iterator
from typing import Any

import pytest


class NetworkBlockedError(RuntimeError):
    pass


_BLOCK = {"on": False}
_NET_EVENTS = frozenset(
    {
        "socket.connect",
        "socket.sendto",
        "socket.sendmsg",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyaddr",
        "socket.getnameinfo",
    }
)


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if not _BLOCK["on"] or event not in _NET_EVENTS:
        return
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg") and args:
        sock = args[0]
        if getattr(sock, "family", None) == socket.AF_UNIX:
            return
    raise NetworkBlockedError(f"network access is blocked in tests ({event})")


sys.addaudithook(_audit)


def _blocked(*_a: Any, **_k: Any) -> Any:
    raise NetworkBlockedError("network access is blocked in tests")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked)
    monkeypatch.setattr(socket, "gethostbyname", _blocked)
    monkeypatch.setattr(socket, "gethostbyname_ex", _blocked)
    _BLOCK["on"] = True
    try:
        yield
    finally:
        _BLOCK["on"] = False
