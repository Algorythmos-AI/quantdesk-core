"""Core's HTTP transport: a request that fails closes its own line.

The pool of `httpcore` drops a line once that says it is closed. Here the line of a failed request always is, whatever
step it failed at, so the pool holds only lines that are in use or may be used again. It is closed by the thread whose
request failed, after the failure: no other request's line is touched, and nothing is sent again.

The caller gets the error of the request, as without this: whatever the close does, and also if a later `httpx` had no
such place (`HTTPTransport._pool` is private to it; the version is pinned and tests/unit/test_client_lines.py drives
the real one)."""

from __future__ import annotations

import contextlib

import httpcore
import httpx


class Line(httpcore.ConnectionInterface):
    def __init__(self, line: httpcore.ConnectionInterface) -> None:
        self._line = line

    def handle_request(self, request: httpcore.Request) -> httpcore.Response:
        try:
            return self._line.handle_request(request)
        except httpcore.ConnectionNotAvailable:  # another request has it: the pool finds this one a line
            raise
        except BaseException:
            with contextlib.suppress(Exception):
                self._line.close()
            raise

    def close(self) -> None:
        self._line.close()

    def info(self) -> str:
        return self._line.info()

    def can_handle_request(self, origin: httpcore.Origin) -> bool:
        return self._line.can_handle_request(origin)

    def is_available(self) -> bool:
        return self._line.is_available()

    def has_expired(self) -> bool:
        return self._line.has_expired()

    def is_idle(self) -> bool:
        return self._line.is_idle()

    def is_closed(self) -> bool:
        return self._line.is_closed()


class ClosingTransport(httpx.HTTPTransport):
    def __init__(self, proxy: str | None = None) -> None:
        super().__init__(proxy=proxy, trust_env=False)
        pool = getattr(self, "_pool", None)
        create = getattr(pool, "create_connection", None)
        if pool is not None and create is not None:
            pool.create_connection = lambda origin: Line(create(origin))
