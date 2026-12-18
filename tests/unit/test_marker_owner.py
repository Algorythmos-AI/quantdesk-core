"""Core 0.3.1: a process claims only the priority-5 markers of its own role (`owner`). Several processes share one
alerts root (a service and its jobs; the api's requests, flush thread and jobs); a process that claimed another's lost
page used to raise it in the wrong process while the page's owner kept its gate open. Test values only; no network."""

from __future__ import annotations

import datetime as dt
import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from quantdesk_core import alerts as alerts_mod
from quantdesk_core.alerts import Alerts, PageLostError, Pager
from tests.unit.test_pushover import (
    PO,
    PUB_KEY,
    RELAY,
    TARGET,
    Clock,
    Handler,
    Wire,
    _files,
    _flat,
    _secrets,
    _wait,
    down,
)

SERVICE, JOBS = "md-service", "md-jobs"


def _alerts(w: Wire, root: Path, clock: Clock, owner: str | None, *, pushover: bool = False) -> Alerts:
    return Alerts(
        root,
        TARGET,
        transport=httpx.MockTransport(w._tg),
        pushover_target=PO if pushover else None,
        pushover_transport=httpx.MockTransport(w._po),
        clock=clock,
        owner=owner,
    )


def _marks(root: Path) -> list[Path]:
    d = root / "spool" / ".p5"
    return sorted(d.glob("*.json")) if d.is_dir() else []


def _marker(root: Path, name: str, body: Any) -> Path:
    d = root / "spool" / ".p5"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{name}.json"
    p.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    return p


def _spooled_p5(w: Wire, root: Path, clock: Clock, owner: str | None) -> Alerts:
    """An Alerts of `owner` whose priority-5 page went out on no channel (Telegram down): spooled and marked."""
    a = _alerts(w, root, clock, owner)
    assert a.notify("stop missing", "m", priority=5) is False
    return a


# ---- the named tests ----------------------------------------------------------------------------------------------------


def test_a_process_never_claims_another_roles_lost_page(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down)  # down for both, so the service cannot deliver the job's page from the shared spool either
    service = _alerts(w, tmp_path, clock, SERVICE)
    job = _spooled_p5(w, tmp_path, clock, JOBS)
    (marker,) = _marks(tmp_path)
    assert json.loads(marker.read_text())["owner"] == JOBS  # the marker names its role
    clock.t += 61
    service.flush_and_check()  # the job's page, overdue: not the service's to claim
    assert service.flush().lost == 0
    assert service.notify("summary", "m", priority=2) is False  # a new page (`_deliver`) claims nothing either
    assert _marks(tmp_path) == [marker]  # left for the job's role
    with pytest.raises(PageLostError):
        job.flush_and_check()  # the owner raises it
    job.flush_and_check()  # once
    assert _marks(tmp_path) == []


def test_a_process_never_claims_another_roles_lost_page_through_the_pager_sweep(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down)
    service = Pager(_alerts(w, tmp_path, clock, SERVICE), tick_s=0.01, flush_every_s=0.01)
    _spooled_p5(w, tmp_path, clock, JOBS)
    clock.t += 61
    threading.Event().wait(0.2)  # many watchdog sweeps
    service.check()
    assert service.lost == 0 and len(_marks(tmp_path)) == 1
    job = Pager(_alerts(w, tmp_path, clock, JOBS), tick_s=0.01)  # the job's role sweeps
    assert _wait(lambda: job.lost == 1)
    with pytest.raises(PageLostError):
        job.check()
    job.close(5)
    service.close(5)
    assert service.lost == 0


def test_a_restarted_process_claims_its_predecessors_lost_page(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down)
    _spooled_p5(w, tmp_path / "flush", clock, SERVICE)  # then the process dies
    _alerts(w, tmp_path / "flush", clock, JOBS)  # another role starts meanwhile: never matters
    restarted = _alerts(w, tmp_path / "flush", clock, SERVICE)  # a new instance of the same role
    clock.t += 61
    with pytest.raises(PageLostError):
        restarted.flush_and_check()

    _spooled_p5(w, tmp_path / "pager", clock, SERVICE)
    clock.t += 61
    p = Pager(_alerts(w, tmp_path / "pager", clock, SERVICE), tick_s=0.01)
    assert _wait(lambda: p.lost == 1)
    with pytest.raises(PageLostError):
        p.close(5)


def test_without_an_owner_every_marker_is_claimed_as_before(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down)
    plain = _spooled_p5(w, tmp_path, clock, None)
    (marker,) = _marks(tmp_path)
    assert json.loads(marker.read_text()) == {"raised": clock.t}  # the 0.3.0 marker, byte for byte in meaning
    job = _spooled_p5(w, tmp_path, clock, JOBS)
    clock.t += 61
    flushed = plain.flush()  # no owner: claims every overdue marker, its own and the job's, as in 0.3.0
    assert flushed.lost == 2 and _marks(tmp_path) == []
    job.flush_and_check()  # already claimed: one page raises in one process

    # and without an owner the Pager's close is unchanged: a spooled page inside its 60 s is left to the sweep
    p = Pager(_alerts(w, tmp_path / "pager", clock, None), tick_s=0.01)
    p.fire("stop", "stop missing", "m", priority=5)
    assert _wait(lambda: len(_marks(tmp_path / "pager")) == 1 and len(_files(tmp_path / "pager", "telegram")) == 1)
    p.close(5)


def test_an_unowned_legacy_marker_is_claimed_by_any_role(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down)
    _marker(tmp_path / "v030", "a" * 32, {"raised": clock.t})  # written by core 0.3.0
    clock.t += 61
    with pytest.raises(PageLostError):
        _alerts(w, tmp_path / "v030", clock, JOBS).flush_and_check()

    root = tmp_path / "v020"
    _flat(root, "00000000000000000001-b.json", 5)  # core 0.2.0's flat spool, raised now
    clock2 = Clock(dt.datetime.now(dt.UTC).timestamp())
    service = _alerts(w, root, clock2, SERVICE)
    service.flush_and_check()  # migrated, inside 60 s
    (marker,) = _marks(root)
    assert "owner" not in json.loads(marker.read_text())  # migrated unowned: any role may claim it
    clock2.t += 61
    with pytest.raises(PageLostError):
        _alerts(w, root, clock2, JOBS).flush_and_check()  # a role other than the one that migrated it


GOOD = ["a", "md-service", "md-jobs", "exec-gateway", "api", "a" + "b" * 31, "x9-"]
BAD: list[object] = [
    "",
    "A",
    "Md-service",
    "1api",
    "-api",
    "md_service",
    "md service",
    "md-service\n",
    "a" + "b" * 32,
    "api.",
    "é",
    5,
    b"api",
]


@pytest.mark.parametrize("bad", BAD, ids=repr)
def test_a_bad_owner_name_is_refused(tmp_path: Path, bad: object) -> None:
    secrets = _secrets(tmp_path, None, None)
    (secrets / "qd_publish_key").write_text("p" * 32)
    makers: list[Callable[[], Alerts]] = [
        lambda: Alerts(tmp_path, TARGET, owner=bad),  # type: ignore[arg-type]
        lambda: Alerts.from_secrets(tmp_path, secrets, owner=bad),  # type: ignore[arg-type]
        lambda: Alerts.for_relay(tmp_path, RELAY, "gap-hunter", PUB_KEY, owner=bad),  # type: ignore[arg-type]
        lambda: Alerts.for_relay_from_secrets(tmp_path, RELAY, "gap-hunter", secrets, owner=bad),  # type: ignore[arg-type]
    ]
    for make in makers:
        with pytest.raises(ValueError, match="owner must be a role name") as e:
            make()
        assert repr(bad) not in str(e.value) or bad == ""


@pytest.mark.parametrize("good", GOOD)
def test_a_good_owner_name_is_kept(tmp_path: Path, good: str) -> None:
    assert Alerts(tmp_path, TARGET, owner=good).owner == good
    assert Alerts.for_relay(tmp_path, RELAY, "gap-hunter", PUB_KEY, owner=good).owner == good
    assert Alerts(tmp_path, TARGET).owner is None


@pytest.mark.parametrize(
    "body",
    ["", "{", "not json", "[]", "null", {"owner": JOBS}, {"raised": "soon"}, {"raised": None, "owner": SERVICE}],
    ids=repr,
)
def test_an_unreadable_marker_is_claimed_at_once_by_a_role_owned_process(tmp_path: Path, body: Any) -> None:
    """Fail closed: a marker nobody can read is a page nobody can prove was sent, so the first process to sweep it
    raises it, whatever its role. A readable owner with an unreadable time stays that owner's (and is overdue)."""
    w, clock = Wire(tg=down), Clock()
    _marker(tmp_path, "c" * 32, body)
    owned_by_jobs = isinstance(body, dict) and body.get("owner") == JOBS
    service = _alerts(w, tmp_path, clock, SERVICE)
    if owned_by_jobs:
        service.flush_and_check()  # a well-formed other role: never the service's
        assert len(_marks(tmp_path)) == 1
        with pytest.raises(PageLostError):
            _alerts(w, tmp_path, clock, JOBS).flush_and_check()  # overdue at once for its own role
    else:
        with pytest.raises(PageLostError):
            service.flush_and_check()  # no 60 s wait: an unreadable time is overdue
    assert _marks(tmp_path) == []


@pytest.mark.parametrize("owner", [5, "Bad Name", "md-service\n", "", None, ["md-jobs"]], ids=repr)
def test_a_marker_with_a_malformed_owner_is_claimed_by_any_role(tmp_path: Path, owner: object) -> None:
    w, clock = Wire(tg=down), Clock()
    _marker(tmp_path, "d" * 32, {"raised": clock.t, "owner": owner})
    clock.t += 61
    with pytest.raises(PageLostError):
        _alerts(w, tmp_path, clock, SERVICE).flush_and_check()


# ---- the other claim paths --------------------------------------------------------------------------------------------


def test_a_refused_spooled_page_of_another_role_is_left_to_its_owner(tmp_path: Path) -> None:
    """The spools are shared too: the service's flush may meet the job's spooled page and see it refused. The
    service drops the copy but leaves the job's marker; the job raises it once its 60 s are up."""
    clock = Clock()
    w = Wire(tg=down)
    job = _spooled_p5(w, tmp_path, clock, JOBS)
    w.tg_handler = lambda r: httpx.Response(403, json={"ok": False})
    service = _alerts(w, tmp_path, clock, SERVICE)
    assert service.flush() == alerts_mod.Flushed(sent=0, dropped=1, lost=0)  # not the service's loss
    service.flush_and_check()
    assert _files(tmp_path, "telegram") == [] and len(_marks(tmp_path)) == 1
    job.flush_and_check()  # inside 60 s
    clock.t += 61
    with pytest.raises(PageLostError):
        job.flush_and_check()

    # the job's own flush meeting its own refused page still counts it at once, as before
    root = tmp_path / "own"
    w2 = Wire(tg=down)
    job2 = _spooled_p5(w2, root, clock, JOBS)
    w2.tg_handler = lambda r: httpx.Response(403, json={"ok": False})
    assert job2.flush().lost == 1


def test_a_page_is_never_held_behind_another_roles_spooled_copy(tmp_path: Path) -> None:
    """A priority-5 page whose latch has a waiting copy in the spool is "held" (not posted twice). A copy under
    another role's marker must not stand in for this process's page: that role, not this one, would raise it."""
    clock = Clock()
    w = Wire(tg=lambda r: httpx.Response(403, json={"ok": False}), po=lambda r: httpx.Response(503))
    job = _alerts(w, tmp_path, clock, JOBS, pushover=True)
    assert job.fire("unprotected", "stop missing", "m", priority=5)  # spooled on Pushover, the job's marker
    service = _alerts(w, tmp_path, clock, SERVICE, pushover=True)
    assert service.fire("unprotected", "stop missing", "m", priority=5)  # same latch, same bucket
    assert len(w.po_forms()) == 2  # posted, not held behind the job's copy
    owners = sorted(json.loads(m.read_text())["owner"] for m in _marks(tmp_path))
    assert owners == [JOBS, SERVICE]
    clock.t += 61
    with pytest.raises(PageLostError):
        service.flush_and_check()  # the service's own page raises in the service
    with pytest.raises(PageLostError):
        job.flush_and_check()

    # its own role's waiting copy still holds a repeat, as before
    root = tmp_path / "own"
    w2 = Wire(tg=lambda r: httpx.Response(403, json={"ok": False}), po=lambda r: httpx.Response(503))
    a = _alerts(w2, root, clock, SERVICE, pushover=True)
    assert a.fire("unprotected", "stop missing", "m", priority=5)
    assert not _alerts(w2, root, clock, SERVICE, pushover=True).fire("unprotected", "again", "m", priority=5)  # held
    assert len(w2.po_forms()) == 1 and len(_marks(root)) == 1


def test_relay_roles_claim_only_their_own_markers(tmp_path: Path) -> None:
    clock = Clock()

    def relay(owner: str | None, handler: Handler) -> Alerts:
        client = httpx.Client(transport=httpx.MockTransport(handler))
        return Alerts.for_relay(tmp_path, RELAY, "gap-hunter", PUB_KEY, client=client, clock=clock, owner=owner)

    offline = lambda r: httpx.Response(500)  # noqa: E731 — spooled, retried later
    gateway = relay("exec-gateway", offline)
    assert gateway.notify("stop missing", "m", priority=5) is False
    (marker,) = _marks(tmp_path)
    assert json.loads(marker.read_text())["owner"] == "exec-gateway"
    jobs = relay("exec-jobs", offline)
    clock.t += 61
    jobs.flush_and_check()
    assert _marks(tmp_path) == [marker] and len(_files(tmp_path, "relay")) == 1
    with pytest.raises(PageLostError):
        relay("exec-gateway", offline).flush_and_check()  # the gateway, restarted
    lost = httpx.Response(503, json={"error": "PAGE_LOST"})
    with pytest.raises(PageLostError):  # a relay PAGE_LOST is still a loss at once, owner or not
        relay("exec-gateway", lambda r: lost).notify("stop missing", "m", priority=5)


# ---- leaving: a job's unsent page -------------------------------------------------------------------------------------


def test_pager_close_raises_for_its_own_spooled_unsent_page(tmp_path: Path) -> None:
    """A job's Pager that spooled a priority-5 page and closes inside its 60 s: no other role will claim the marker
    now, so close counts it. The marker stays for the role's next process."""
    clock = Clock()
    w = Wire(tg=down)
    p = Pager(_alerts(w, tmp_path, clock, JOBS), tick_s=0.01)
    p.fire("stop", "stop missing", "m", priority=5)
    assert _wait(lambda: len(_files(tmp_path, "telegram")) == 1)
    assert _wait(lambda: not p._open)  # settled as spooled: no longer in the in-memory 60 s rule
    p.check()
    with pytest.raises(PageLostError):
        p.close(5)
    assert p.lost == 1 and len(_marks(tmp_path)) == 1
    clock.t += 61
    with pytest.raises(PageLostError):  # the next run of the role raises it again: twice is safe, never is not
        _alerts(w, tmp_path, clock, JOBS).flush_and_check()

    # a page delivered from the spool before close is not counted
    root = tmp_path / "sent"
    w2 = Wire(tg=down)
    p2 = Pager(_alerts(w2, root, clock, JOBS), tick_s=0.01, flush_every_s=0.01)
    p2.fire("stop", "stop missing", "m", priority=5)
    assert _wait(lambda: len(_files(root, "telegram")) == 1)
    w2.tg_handler = lambda r: httpx.Response(200, json={"ok": True})
    assert _wait(lambda: not _files(root, "telegram") and not _marks(root))
    p2.close(5)
    assert p2.lost == 0


def test_a_job_exiting_raises_its_own_unsent_page(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down)
    job = _spooled_p5(w, tmp_path, clock, JOBS)
    job.flush_and_check()  # inside 60 s: nothing
    with pytest.raises(PageLostError):
        job.flush_and_check(exiting=True)
    job.flush_and_check(exiting=True)  # once per process
    assert len(_marks(tmp_path)) == 1  # left for the role's next run

    root = tmp_path / "sent"
    w2 = Wire(tg=down)
    job2 = _spooled_p5(w2, root, clock, JOBS)
    w2.tg_handler = lambda r: httpx.Response(200, json={"ok": True})
    job2.flush_and_check(exiting=True)  # the flush delivered it: not a loss
    assert _marks(root) == []


# ---- writing the marker ----------------------------------------------------------------------------------------------


def test_a_marker_is_never_seen_half_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A role-owned process claims an unreadable marker at once, so a marker must never be readable half-written:
    another role sweeping mid-write would take the page and its owner would never raise it."""
    clock = Clock()
    w = Wire(tg=down)
    service = _alerts(w, tmp_path, clock, SERVICE)
    job = _alerts(w, tmp_path, clock, JOBS)
    seen: list[list[str]] = []
    real = Path.write_text

    def torn(self: Path, data: str, *args: Any, **kwargs: Any) -> int:
        if self.parent.name == ".p5" and not seen:
            real(self, data[: len(data) // 2], *args, **kwargs)  # the first half is on disk
            seen.append(service._overdue())  # another role sweeps right now
        return real(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", torn)
    assert job.notify("stop missing", "m", priority=5) is False
    monkeypatch.undo()
    assert seen == [[]]  # the service saw nothing to claim
    clock.t += 61
    service.flush_and_check()
    with pytest.raises(PageLostError):
        job.flush_and_check()


def test_a_page_held_behind_its_roles_waiting_copy_is_counted_at_exit(tmp_path: Path) -> None:
    """A repeat held behind an earlier copy of its own role (from a process that has exited) relies on that copy's
    marker. The exit check of the process that held it counts that copy too, or nobody would until the role ran
    again."""
    clock = Clock()

    def wire() -> Wire:
        return Wire(tg=lambda r: httpx.Response(403, json={"ok": False}), po=lambda r: httpx.Response(503))

    w = wire()
    assert _alerts(w, tmp_path, clock, JOBS, pushover=True).fire("unprotected", "stop missing", "m", priority=5)
    clock.t += 2  # that run exits; the next run of the role fires the same alert in the same bucket
    p = Pager(_alerts(w, tmp_path, clock, JOBS, pushover=True), tick_s=0.01)
    p.fire("unprotected", "stop missing", "m", priority=5)
    assert _wait(lambda: not p._open)  # settled: held behind the earlier copy
    assert len(w.po_forms()) == 1 and len(_marks(tmp_path)) == 1
    with pytest.raises(PageLostError):
        p.close(5)

    root = tmp_path / "alerts"
    w2 = wire()
    assert _alerts(w2, root, clock, JOBS, pushover=True).fire("unprotected", "stop missing", "m", priority=5)
    job = _alerts(w2, root, clock, JOBS, pushover=True)
    assert not job.fire("unprotected", "stop missing", "m", priority=5)  # held
    with pytest.raises(PageLostError):
        job.flush_and_check(exiting=True)
