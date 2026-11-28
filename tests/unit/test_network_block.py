from __future__ import annotations

import socket

import pytest

from tests.conftest import NetworkBlockedError


def test_network_is_blocked_in_tests() -> None:
    with pytest.raises(NetworkBlockedError):
        socket.create_connection(("192.0.2.1", 443), timeout=0.1)
    with pytest.raises(NetworkBlockedError):
        socket.getaddrinfo("example.invalid", 443)
    s = socket.socket()
    try:
        with pytest.raises(NetworkBlockedError):
            s.connect(("192.0.2.1", 443))
    finally:
        s.close()
