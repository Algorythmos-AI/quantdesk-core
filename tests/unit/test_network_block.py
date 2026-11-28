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


def test_r24_raw_sockets_udp_and_dns_are_blocked_too() -> None:
    import _socket

    raw = _socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(NetworkBlockedError):
            raw.connect_ex(("192.0.2.1", 443))
    finally:
        raw.close()
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        with pytest.raises(NetworkBlockedError):
            udp.sendto(b"x", ("192.0.2.1", 53))
    finally:
        udp.close()
    with pytest.raises(NetworkBlockedError):
        socket.gethostbyname("example.invalid")
    with pytest.raises(NetworkBlockedError):
        _socket.gethostbyname("example.invalid")
