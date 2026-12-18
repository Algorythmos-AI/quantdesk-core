"""Core 0.3.1: the instance that raised a priority-5 page gets first claim on its lost-page marker; any other process
(another role, or another instance of the same role) claims it only after a grace (`owner`). Several processes share one
alerts root (a service and its jobs; the api's requests, flush thread and jobs); a process that claimed another's lost
page used to raise it in the wrong process while the page's owner kept its gate open. Test values only; no network."""

from __future__ import annotations

import datetime as dt
import json
import os
import threading
import warnings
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
OWN = alerts_mod.P5_SEND_WITHIN_S + 1  # the raising instance claims its own marker
ANY = alerts_mod.P5_SEND_WITHIN_S + alerts_mod.P5_FALLBACK_GRACE_S + 1  # anyone claims it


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


def _taken(root: Path) -> list[Path]:
    d = root / "spool" / ".p5"
    return sorted(d.glob("*.taken")) if d.is_dir() else []


def _spooled_p5(w: Wire, root: Path, clock: Clock, owner: str | None) -> Alerts:
    """An Alerts of `owner` whose priority-5 page went out on no channel (Telegram down): spooled and marked."""
    a = _alerts(w, root, clock, owner)
    assert a.notify("stop missing", "m", priority=5) is False
    return a


# ---- the named tests ----------------------------------------------------------------------------------------------------


def test_a_process_leaves_another_roles_lost_page_to_its_owner_first(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down)  # down for both, so the service cannot deliver the job's page from the shared spool either
    service = _alerts(w, tmp_path, clock, SERVICE)
    job = _spooled_p5(w, tmp_path, clock, JOBS)
    (marker,) = _marks(tmp_path)
    body = json.loads(marker.read_text())
    assert body["owner"] == JOBS and body["instance"] == job.instance  # the marker names its role and instance
    assert len(job.instance) == 16 and job.instance != service.instance
    clock.t += OWN
    service.flush_and_check()  # the job's page, overdue: the job's first, not the service's yet
    assert service.flush().lost == 0
    assert service.notify("summary", "m", priority=2) is False  # a new page (`_deliver`) claims nothing either
    assert _marks(tmp_path) == [marker]  # left for the job's role
    with pytest.raises(PageLostError):
        job.flush_and_check()  # the owner raises it
    job.flush_and_check()  # once
    assert _marks(tmp_path) == []


def test_a_process_leaves_another_roles_lost_page_to_its_owner_first_through_the_pager_sweep(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down)
    service = Pager(_alerts(w, tmp_path, clock, SERVICE), tick_s=0.01, flush_every_s=0.01)
    job_alerts = _spooled_p5(w, tmp_path, clock, JOBS)
    clock.t += OWN
    threading.Event().wait(0.2)  # many watchdog sweeps
    service.check()
    assert service.lost == 0 and len(_marks(tmp_path)) == 1
    job = Pager(job_alerts, tick_s=0.01)  # the job's own instance sweeps
    assert _wait(lambda: job.lost == 1)
    with pytest.raises(PageLostError):
        job.check()
    job.close(5)
    service.close(5)
    assert service.lost == 0


def test_a_restarted_process_raises_its_predecessors_page_after_the_grace(tmp_path: Path) -> None:
    """A restarted service is a new instance: it raises its predecessor's lost page at 120 s, not 60 s."""
    clock = Clock()
    w = Wire(tg=down)
    _spooled_p5(w, tmp_path / "flush", clock, SERVICE)  # then the process dies
    restarted = _alerts(w, tmp_path / "flush", clock, SERVICE)  # a new instance of the same role
    clock.t += OWN
    restarted.flush_and_check()  # inside the grace: the predecessor had first claim
    assert len(_marks(tmp_path / "flush")) == 1
    clock.t = Clock().t + ANY
    with pytest.raises(PageLostError):
        restarted.flush_and_check()

    _spooled_p5(w, tmp_path / "pager", clock, SERVICE)
    clock.t += ANY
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
    assert len(_taken(tmp_path)) == 1  # the job's marker was taken, leaving a tombstone for the job
    with pytest.raises(PageLostError):
        job.flush_and_check()  # so the job, which raised it, raises it too
    job.flush_and_check()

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
    """Fail closed: a marker nobody can read, or whose time nobody can read, is a page nobody can prove was sent, so
    the first process to sweep it raises it, whatever its role and with no grace."""
    w, clock = Wire(tg=down), Clock()
    _marker(tmp_path, "c" * 32, body)
    with pytest.raises(PageLostError):
        _alerts(w, tmp_path, clock, SERVICE).flush_and_check()  # no wait: an unreadable time is overdue
    assert _marks(tmp_path) == [] and _taken(tmp_path) == []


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

    # nor behind a sibling of its own role (it would get first claim); only its own instance's copy holds a repeat
    root = tmp_path / "own"
    w2 = Wire(tg=lambda r: httpx.Response(403, json={"ok": False}), po=lambda r: httpx.Response(503))
    a = _alerts(w2, root, clock, SERVICE, pushover=True)
    assert a.fire("unprotected", "stop missing", "m", priority=5)
    assert _alerts(w2, root, clock, SERVICE, pushover=True).fire("unprotected", "again", "m", priority=5)  # posted
    assert len(w2.po_forms()) == 2 and len(_marks(root)) == 2
    assert not a.fire("unprotected", "once more", "m", priority=5)  # held behind its own copy
    assert len(w2.po_forms()) == 2 and len(_marks(root)) == 2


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
    restarted = relay("exec-gateway", offline)
    clock.t += OWN
    jobs.flush_and_check()
    restarted.flush_and_check()  # a new instance: the grace applies to it too
    assert _marks(tmp_path) == [marker] and len(_files(tmp_path, "relay")) == 1
    with pytest.raises(PageLostError):
        gateway.flush_and_check()  # the instance that raised it, first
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
    clock.t += ANY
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


def test_a_page_held_behind_an_unowned_waiting_copy_is_counted_at_exit(tmp_path: Path) -> None:
    """A repeat held behind an earlier unowned copy (from a process with no owner that has exited) relies on that
    copy's marker. The exit check of the process that held it counts that copy too."""
    clock = Clock()

    def wire() -> Wire:
        return Wire(tg=lambda r: httpx.Response(403, json={"ok": False}), po=lambda r: httpx.Response(503))

    w = wire()
    assert _alerts(w, tmp_path, clock, None, pushover=True).fire("unprotected", "stop missing", "m", priority=5)
    clock.t += 2  # that run exits; a role-owned process fires the same alert in the same bucket
    p = Pager(_alerts(w, tmp_path, clock, JOBS, pushover=True), tick_s=0.01)
    p.fire("unprotected", "stop missing", "m", priority=5)
    assert _wait(lambda: not p._open)  # settled: held behind the earlier copy
    assert len(w.po_forms()) == 1 and len(_marks(tmp_path)) == 1
    with pytest.raises(PageLostError):
        p.close(5)

    root = tmp_path / "alerts"
    w2 = wire()
    assert _alerts(w2, root, clock, None, pushover=True).fire("unprotected", "stop missing", "m", priority=5)
    job = _alerts(w2, root, clock, JOBS, pushover=True)
    assert not job.fire("unprotected", "stop missing", "m", priority=5)  # held
    with pytest.raises(PageLostError):
        job.flush_and_check(exiting=True)


# ---- first claim and the grace (review F1, F2) -----------------------------------------------------------------------


def test_the_owner_instance_raises_its_own_page_first_at_60_s(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down)
    job = _spooled_p5(w, tmp_path, clock, JOBS)
    sibling, service = _alerts(w, tmp_path, clock, JOBS), _alerts(w, tmp_path, clock, SERVICE)
    clock.t += alerts_mod.P5_SEND_WITHIN_S - 1
    job.flush_and_check()  # inside 60 s
    clock.t += 2
    sibling.flush_and_check()
    service.flush_and_check()
    with pytest.raises(PageLostError):
        job.flush_and_check()  # at 60 s, by the instance that raised it
    clock.t += ANY
    sibling.flush_and_check()  # claimed and raised once: nobody raises it again
    service.flush_and_check()
    assert _marks(tmp_path) == [] and _taken(tmp_path) == []


def test_a_dead_jobs_lost_page_is_raised_by_another_role_after_the_grace(tmp_path: Path) -> None:
    """Review F1: a job that spooled a priority-5 page and died without its exit check (killed, out of memory, or a
    PageLostError it let propagate). The service on the same root raises it once the grace is over."""
    clock = Clock()
    w = Wire(tg=down)
    job = _spooled_p5(w, tmp_path, clock, JOBS)
    del job  # killed: no close, no exiting=True
    service = Pager(_alerts(w, tmp_path, clock, SERVICE), tick_s=0.01, flush_every_s=0.01)
    clock.t += OWN
    threading.Event().wait(0.1)
    service.check()  # the job's first claim
    assert service.lost == 0
    clock.t += alerts_mod.P5_FALLBACK_GRACE_S
    assert _wait(lambda: service.lost == 1)
    with pytest.raises(PageLostError):
        service.check()
    service.close(5)
    assert _marks(tmp_path) == []

    # the common path: notify raises for an earlier page while the new page is spooled, and the job lets it propagate
    root = tmp_path / "propagated"
    job2 = _alerts(w, root, clock, JOBS)
    assert job2.notify("a", "m", priority=5) is False
    clock.t += OWN
    with pytest.raises(PageLostError):
        job2.notify("b", "m", priority=5)  # raises for page a; page b is spooled and marked; the job dies here
    assert len(_marks(root)) == 1
    svc = _alerts(w, root, clock, SERVICE)
    clock.t += OWN
    svc.flush_and_check()  # page b is inside its owner's first claim
    clock.t += alerts_mod.P5_FALLBACK_GRACE_S
    with pytest.raises(PageLostError):
        svc.flush_and_check()
    assert _marks(root) == []


def test_a_sibling_of_the_same_role_leaves_a_live_instances_page_to_it_until_the_grace(tmp_path: Path) -> None:
    """Review F2: two concurrent jobs of one role. The sibling no longer swallows the live instance's loss."""
    clock = Clock()
    w = Wire(tg=down)
    job1 = _spooled_p5(w, tmp_path, clock, JOBS)
    job2 = _alerts(w, tmp_path, clock, JOBS)
    clock.t += OWN
    job2.flush_and_check()  # job1's page: job1's to raise first
    assert len(_marks(tmp_path)) == 1
    with pytest.raises(PageLostError):
        job1.flush_and_check()
    job1.flush_and_check(exiting=True)  # once
    job2.flush_and_check()


def test_an_owner_whose_page_was_claimed_after_the_grace_still_raises_it(tmp_path: Path) -> None:
    """A live instance that did not sweep within the grace loses first claim, never the page: the process that
    claims it leaves a tombstone, and the owner instance raises the page at its next check or at its exit."""
    clock = Clock()
    w = Wire(tg=down)
    job1 = _spooled_p5(w, tmp_path, clock, JOBS)
    service = _alerts(w, tmp_path, clock, SERVICE)
    clock.t += ANY
    with pytest.raises(PageLostError):
        service.flush_and_check()  # after the grace: anyone
    assert _marks(tmp_path) == [] and len(_taken(tmp_path)) == 1
    with pytest.raises(PageLostError):
        job1.flush_and_check()  # the owner still learns of it
    job1.flush_and_check()  # once
    assert _taken(tmp_path) == []  # the owner removed its tombstone

    # and the exit check counts it too
    root = tmp_path / "exit"
    job2 = _spooled_p5(w, root, clock, JOBS)
    clock.t += ANY
    with pytest.raises(PageLostError):
        _alerts(w, root, clock, JOBS).flush_and_check()  # a sibling, after the grace
    with pytest.raises(PageLostError):
        job2.flush_and_check(exiting=True)

    # a tombstone nobody collects (its owner died) is swept away after a day
    root = tmp_path / "old"
    _spooled_p5(w, root, clock, JOBS)
    clock.t += ANY
    with pytest.raises(PageLostError):
        _alerts(w, root, clock, SERVICE).flush_and_check()
    assert len(_taken(root)) == 1
    clock.t += alerts_mod.TAKEN_KEEP_S + 1
    _alerts(w, root, clock, SERVICE).flush_and_check()
    assert _taken(root) == []


def test_a_backward_clock_step_still_makes_another_instances_marker_overdue(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down)
    _spooled_p5(w, tmp_path, clock, JOBS)
    clock.t -= 3600  # the wall clock steps back an hour: the marker is "raised in the future"
    with pytest.raises(PageLostError):
        _alerts(w, tmp_path, clock, SERVICE).flush_and_check()


def test_another_roles_refused_page_is_raised_by_its_owner_or_after_the_grace_by_anyone(tmp_path: Path) -> None:
    """Review F3: the service's flush meets the job's spooled page and sees it refused. The job raises it within 60 s
    of raising it; if the job is gone, anyone raises it after 120 s."""
    clock = Clock()
    w = Wire(tg=down)
    job = _spooled_p5(w, tmp_path, clock, JOBS)
    w.tg_handler = lambda r: httpx.Response(403, json={"ok": False})
    clock.t += 2
    service = _alerts(w, tmp_path, clock, SERVICE)
    assert service.flush().lost == 0 and len(_marks(tmp_path)) == 1
    clock.t += OWN - 2
    with pytest.raises(PageLostError):
        job.flush_and_check()

    root = tmp_path / "gone"
    w2 = Wire(tg=down)
    _spooled_p5(w2, root, clock, JOBS)  # and the job dies
    w2.tg_handler = lambda r: httpx.Response(403, json={"ok": False})
    svc = _alerts(w2, root, clock, SERVICE)
    assert svc.flush().lost == 0
    clock.t += ANY
    with pytest.raises(PageLostError):
        svc.flush_and_check()


def test_pager_close_and_a_later_flush_and_check_raise_one_page_once(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down)
    a = _alerts(w, tmp_path, clock, SERVICE)
    p = Pager(a, tick_s=0.01)
    p.fire("stop", "stop missing", "m", priority=5)
    assert _wait(lambda: len(_files(tmp_path, "telegram")) == 1 and not p._open)
    with pytest.raises(PageLostError):
        p.close(5)
    clock.t += OWN
    a.flush_and_check()  # the same Alerts, the same page: already raised in this process
    a.flush_and_check(exiting=True)
    assert _marks(tmp_path) == []


def test_an_exit_check_counts_a_page_still_unsent_at_exit_even_if_delivered_later(tmp_path: Path) -> None:
    """Review scenario: the exit check cannot know that another process will deliver the page from the shared spool
    a moment later. It raises (fail closed); a false alarm at exit is the accepted cost."""
    clock = Clock()
    w = Wire(tg=down)
    job = _spooled_p5(w, tmp_path, clock, JOBS)
    with pytest.raises(PageLostError):
        job.flush_and_check(exiting=True)
    w.tg_handler = lambda r: httpx.Response(200, json={"ok": True})
    _alerts(w, tmp_path, clock, SERVICE).flush()
    assert _marks(tmp_path) == []  # delivered after the job raised


# ---- the two mutants the first suite let live --------------------------------------------------------------------------


def test_a_migrated_marker_is_never_seen_half_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock(dt.datetime.now(dt.UTC).timestamp())
    w = Wire(tg=down)
    _flat(tmp_path, "00000000000000000001-e.json", 5)  # core 0.2.0's flat spool, raised now
    migrating, other = _alerts(w, tmp_path, clock, SERVICE), _alerts(w, tmp_path, clock, JOBS)
    monkeypatch.setattr(other, "_migrate", lambda: None)  # the other sweep only reads the markers
    seen: list[list[str]] = []
    real = Path.write_text

    def torn(self: Path, data: str, *args: Any, **kwargs: Any) -> int:
        if self.parent.name == ".p5" and not seen:
            real(self, data[: len(data) // 2], *args, **kwargs)
            seen.append(other._overdue())
        return real(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", torn)
    migrating.flush_and_check()  # migrates the flat page, writing its unowned marker
    monkeypatch.undo()
    assert seen == [[]]  # nothing half-written was there to claim
    assert len(_marks(tmp_path)) == 1


def test_the_exit_check_remembers_every_unsent_page_past_1024(tmp_path: Path) -> None:
    clock = Clock()
    a = _alerts(Wire(tg=down), tmp_path, clock, JOBS)
    pages = [a._new_page("t", "m", 5, f"k{i}", latch=None) for i in range(1100)]
    for i, page in enumerate(pages):
        a._mark(page)
        if i % 2:
            a._unmark(page.id)  # sent: forgotten when the set is pruned
    assert set(a._unsent_mine()) == {p.id for i, p in enumerate(pages) if not i % 2}
    assert len(a._marked) < 1100  # pruned, but only of pages that were sent


# ---- second review: the owning instance always learns of its own page ------------------------------------------------


def _stone(root: Path) -> dict[str, Any]:
    (t,) = _taken(root)
    data: dict[str, Any] = json.loads(t.read_text())
    return data


def test_a_tombstone_outlives_the_sweep_that_made_it(tmp_path: Path) -> None:
    """Review A: a marker raised more than `TAKEN_KEEP_S` ago was renamed to a tombstone and removed in the same
    sweep, so its live, idle owner never raised it. A tombstone ages from when it was taken."""
    clock = Clock()
    w = Wire(tg=down)
    owner = _spooled_p5(w, tmp_path, clock, JOBS)
    clock.t += alerts_mod.TAKEN_KEEP_S + 1  # the owner idles a day; nobody swept meanwhile
    with pytest.raises(PageLostError):
        _alerts(w, tmp_path, clock, SERVICE).flush_and_check()
    assert _stone(tmp_path)["taken"] == clock.t
    _alerts(w, tmp_path, clock, SERVICE).flush_and_check()  # another sweep: young by its claim time, kept
    assert len(_taken(tmp_path)) == 1
    with pytest.raises(PageLostError):
        owner.flush_and_check()


def test_a_claimer_with_a_clock_ahead_leaves_the_tombstone(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down)
    owner = _spooled_p5(w, tmp_path, clock, JOBS)
    ahead = Clock(clock.t + alerts_mod.TAKEN_KEEP_S + 200)  # the claimer's wall clock jumped a day forward
    with pytest.raises(PageLostError):
        _alerts(w, tmp_path, ahead, SERVICE).flush_and_check()
    _alerts(w, tmp_path, clock, SERVICE).flush_and_check()  # a sweep with the right time: the stone is kept
    assert len(_taken(tmp_path)) == 1
    with pytest.raises(PageLostError):
        owner.flush_and_check(exiting=True)


def test_a_tombstone_of_a_marker_with_a_corrupt_time_still_reaches_its_owner(tmp_path: Path) -> None:
    """Review A (3): a valid instance with an unreadable `raised` is claimed at once; its tombstone is kept."""
    clock = Clock()
    w = Wire(tg=down)
    owner = _spooled_p5(w, tmp_path, clock, JOBS)
    (m,) = _marks(tmp_path)
    m.write_text(json.dumps({**json.loads(m.read_text()), "raised": "x"}))
    with pytest.raises(PageLostError):
        _alerts(w, tmp_path, clock, SERVICE).flush_and_check()
    _alerts(w, tmp_path, clock, SERVICE).flush_and_check()
    assert len(_taken(tmp_path)) == 1
    with pytest.raises(PageLostError):
        owner.flush_and_check(exiting=True)


def test_tombstones_age_from_their_claim_time(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down)
    _spooled_p5(w, tmp_path, clock, JOBS)  # and the job dies
    clock.t += ANY
    with pytest.raises(PageLostError):
        _alerts(w, tmp_path, clock, SERVICE).flush_and_check()
    clock.t += alerts_mod.TAKEN_KEEP_S - 1
    _alerts(w, tmp_path, clock, SERVICE).flush_and_check()
    assert len(_taken(tmp_path)) == 1  # a day after it was taken, not after it was raised
    clock.t += 2
    _alerts(w, tmp_path, clock, SERVICE).flush_and_check()
    assert _taken(tmp_path) == []

    # a tombstone with no readable claim time is stamped when first seen, then aged from that
    _marker(tmp_path, "f" * 32, {})
    stone = tmp_path / "spool" / ".p5" / ("f" * 32 + ".json")
    stone.rename(stone.with_suffix(".taken"))
    _alerts(w, tmp_path, clock, SERVICE).flush_and_check()
    assert _stone(tmp_path)["taken"] == clock.t
    clock.t += alerts_mod.TAKEN_KEEP_S + 1
    _alerts(w, tmp_path, clock, SERVICE).flush_and_check()
    assert _taken(tmp_path) == []


def test_the_exit_check_counts_a_page_a_sibling_took_mid_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review exit-check race: a sibling renames the marker to a tombstone between the owner's flush and its count
    of unsent pages. The owner still counts it, once."""
    clock = Clock()
    w = Wire(tg=down)
    owner = _spooled_p5(w, tmp_path, clock, JOBS)
    clock.t += OWN - 2  # the owner's own first claim is not due yet
    sibling = _alerts(w, tmp_path, Clock(Clock().t + ANY), JOBS)  # a sibling whose sweep runs at 120 s
    real = owner.flush

    def flush_then_sibling() -> alerts_mod.Flushed:
        out = real()
        assert sibling._overdue()  # the sibling takes it right now
        return out

    monkeypatch.setattr(owner, "flush", flush_then_sibling)
    with pytest.raises(PageLostError):
        owner.flush_and_check(exiting=True)
    monkeypatch.undo()
    owner.flush_and_check(exiting=True)  # once
    assert _marks(tmp_path) == [] and _taken(tmp_path) == []


def test_a_tombstone_without_an_instance_is_nobodys_to_collect(tmp_path: Path) -> None:
    """A tombstone whose instance cannot be read (corrupt) belongs to no live instance: its claimer raised the page.
    No other process raises it again; it ages away."""
    clock = Clock()
    w = Wire(tg=down)
    d = tmp_path / "spool" / ".p5"
    d.mkdir(parents=True)
    (d / ("a" * 32 + ".taken")).write_text(json.dumps({"raised": clock.t, "owner": JOBS, "taken": clock.t}))
    (d / ("b" * 32 + ".taken")).write_text(json.dumps({"raised": clock.t, "instance": 7, "taken": clock.t}))
    for owner in (JOBS, SERVICE, None):
        _alerts(w, tmp_path, clock, owner).flush_and_check(exiting=True)
    assert len(_taken(tmp_path)) == 2


def _fork_reset(a: Alerts) -> None:
    hook = getattr(alerts_mod, "_after_fork_in_child", None)
    assert hook is not None, "no fork hook"
    a._after_fork()


def test_a_forked_child_never_shares_its_parents_instance_id(tmp_path: Path) -> None:
    """Review 4: an `Alerts` made before `os.fork` gave every child the same instance id, so a sibling took a live
    worker's marker as its own at 60 s and left no tombstone. The child gets a new id and forgets the parent's pages.
    Here the child's copy is simulated: the fork hook's per-instance reset runs on an exact copy."""
    clock = Clock()
    w = Wire(tg=down)
    parent = _spooled_p5(w, tmp_path, clock, JOBS)
    child = _alerts(w, tmp_path, clock, JOBS)
    child.instance, child._marked = parent.instance, set(parent._marked)  # what os.fork copies
    _fork_reset(child)
    assert child.instance != parent.instance and child._marked == set()
    clock.t += OWN
    child.flush_and_check(exiting=True)  # not the child's page, and not yet anyone's
    assert len(_marks(tmp_path)) == 1
    with pytest.raises(PageLostError):
        parent.flush_and_check()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="no os.fork on this platform")
def test_a_real_fork_gives_the_child_a_new_instance_id(tmp_path: Path) -> None:
    clock = Clock()
    a = _spooled_p5(Wire(tg=down), tmp_path, clock, JOBS)
    assert a._marked
    r, wfd = os.pipe()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # fork with threads: the child only reports and exits
        pid = os.fork()
    if pid == 0:  # the child
        try:
            os.write(wfd, f"{a.instance} {len(a._marked)}".encode())
        finally:
            os._exit(0)
    os.close(wfd)
    got = os.read(r, 100).decode().split()
    os.close(r)
    os.waitpid(pid, 0)
    assert got[0] != a.instance and len(got[0]) == 16 and got[1] == "0"
    assert len(a._marked) == 1  # the parent keeps its id and its pages


def test_the_raised_set_keeps_the_most_recent_ids(tmp_path: Path) -> None:
    a = _alerts(Wire(tg=down), tmp_path, Clock(), JOBS)
    for i in range(5000):
        a._note_raised((f"id{i}",))
    recent = {f"id{i}" for i in range(5000 - 1024, 5000)}
    a._collect(recent)
    assert a._take_losses() == set()  # every recent id is still known as raised
    a.flush_and_check()


def test_two_alerts_in_one_process_may_each_raise_one_page(tmp_path: Path) -> None:
    """Accepted (fail closed): two `Alerts` of one role in one process are two instances; the one that did not raise
    the page claims it after the grace, and the one that did raises it from the tombstone."""
    clock = Clock()
    w = Wire(tg=down)
    a = _spooled_p5(w, tmp_path, clock, SERVICE)
    b = _alerts(w, tmp_path, clock, SERVICE)
    clock.t += ANY
    with pytest.raises(PageLostError):
        b.flush_and_check()
    with pytest.raises(PageLostError):
        a.flush_and_check()
