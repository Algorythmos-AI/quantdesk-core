"""Acceptance: a Clear (or a lowering) removes only the exact kill that the page showed."""

import contextlib
import datetime as dt
import threading
from pathlib import Path
from typing import Any

import pytest

from quantdesk_core.kill import KillError, KillFiles, KillSeen, KillState

T0 = dt.datetime(2026, 12, 29, tzinfo=dt.UTC)
S1, S2, S3 = KillState.NO_ENTRIES, KillState.CANCEL_ALL, KillState.FLATTEN


@pytest.fixture
def k(tmp_path: Path) -> KillFiles:
    return KillFiles(tmp_path / "kill", "options_clone", engines=["options_clone", "gap_hunter"])


def put(k: KillFiles, state: KillState, scope: str = "root", after: int = 0, reason: str = "OWNER") -> None:
    k.set(state, scope, "owner", reason, T0 + dt.timedelta(seconds=after))


def clear(k: KillFiles, seen: KillSeen, scope: str = "root") -> dict[str, Any]:
    return k.clear(scope, "owner", "ALL_GOOD", T0 + dt.timedelta(minutes=5), seen=seen)


@pytest.mark.parametrize("scope", ["root", "engine"])
def test_the_kill_that_was_seen_is_cleared(k: KillFiles, scope: str) -> None:
    put(k, S2, scope)
    clear(k, k.look(scope).seen, scope)
    assert k.read().state is None


@pytest.mark.parametrize("scope", ["root", "engine"])
@pytest.mark.parametrize("newer", [S2, S3])
def test_a_higher_kill_set_since_stays(k: KillFiles, scope: str, newer: KillState) -> None:
    put(k, S1, scope)
    seen = k.look(scope).seen
    put(k, newer, scope, after=1)
    with pytest.raises(KillError) as e:
        clear(k, seen, scope)
    assert e.value.codes[0] == "KILL_CHANGED" and k.read().state is newer


def test_a_new_kill_of_the_same_level_stays_too(k: KillFiles) -> None:
    """The reason that comparing only the level is not enough."""
    put(k, S2, reason="FIRST")
    seen = k.look("root").seen
    put(k, S2, after=1, reason="NEW_FAULT")
    with pytest.raises(KillError):
        clear(k, seen)
    assert k.read().state is S2


def test_a_lowering_from_an_old_page_does_not_lower_a_newer_kill(k: KillFiles) -> None:
    put(k, S2)
    seen = k.look("root").seen
    put(k, S3, after=1)
    with pytest.raises(KillError):
        k.lower(S1, "root", "owner", "ALL_GOOD", T0, seen=seen)
    assert k.read().state is S3


def test_without_what_was_seen_nothing_is_cleared(k: KillFiles) -> None:
    put(k, S1)
    with pytest.raises(TypeError):
        k.clear("root", "owner", "ALL_GOOD", T0)  # type: ignore[call-arg]
    assert k.read().state is S1


def test_an_unreadable_kill_can_be_cleared_only_as_the_bytes_that_were_seen(k: KillFiles) -> None:
    put(k, S1)
    k.root_path.write_text("damaged")
    seen = k.look("root").seen
    k.root_path.write_text("damaged otherwise")
    with pytest.raises(KillError):
        clear(k, seen)
    clear(k, k.look("root").seen)
    assert k.read().state is None


def test_a_kill_and_a_clear_at_the_same_moment_never_lose_the_kill(k: KillFiles) -> None:
    for i in range(150):
        put(k, S1, after=2 * i)
        seen, go = k.look("root").seen, threading.Barrier(2)

        def kill(i: int = i, go: threading.Barrier = go) -> None:
            go.wait()
            put(k, S3, after=2 * i + 1)

        def ack(seen: KillSeen = seen, go: threading.Barrier = go) -> None:
            go.wait()
            with contextlib.suppress(KillError):
                clear(k, seen)

        ts = [threading.Thread(target=f) for f in (kill, ack)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert k.read().state is S3
        clear(k, k.look("root").seen)
