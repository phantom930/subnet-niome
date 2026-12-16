"""Job queue and worker: idempotent enqueue, claims, retries, cancellation, inline drains, the worker lock."""

from __future__ import annotations

import asyncio
import sqlite3
import time

import pytest

from niome_subnet.config import parse_bytes
from niome_subnet.errors import NiomeError, NotReady
from niome_subnet.owner.db import Db
from niome_subnet.owner.jobs import Jobs, RetryLater, Worker

SLOTS = {"prepare": 1, "heavy": 2, "light": 2, "fetch": 2}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def db(tmp_path):
    d = Db(tmp_path / "owner.sqlite")
    yield d
    d.close()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def jobs(db, clock):
    return Jobs(db, clock=clock)


def add_round(db: Db, round_id: str, phase: str) -> None:
    now = time.time()
    db.insert_round({"round_id": round_id, "seq": int(round_id[1:]), "adapter": "mock", "adapter_version": "0",
                     "phase": phase, "created_block": 1, "window_start": 1, "commit_blocks": 10, "fee_rao": 1,
                     "target": "t", "contract_json": "{}", "created_at": now, "updated_at": now})


def worker(jobs: Jobs, tmp_path, handlers: dict, slots: dict = SLOTS) -> Worker:
    return Worker(jobs, handlers, slots=slots, lock_path=tmp_path / "worker.lock")


def test_enqueue_returns_the_live_job_of_a_key(jobs):
    a = jobs.enqueue("r0001", "fetch", hotkey="hkA")
    assert (a["status"], a["attempts"], a["max_attempts"], a["result"]) == ("queued", 0, 2, None)
    assert jobs.enqueue("r0001", "fetch", hotkey="hkA")["id"] == a["id"]
    assert jobs.enqueue("r0001", "fetch", hotkey="hkB")["id"] != a["id"]
    assert jobs.enqueue("r0001", "validate", track="short_read", hotkey="hkA")["id"] != a["id"]
    assert jobs.cancel_round("r0001") == 3
    again = jobs.enqueue("r0001", "fetch", hotkey="hkA")
    assert again["id"] != a["id"] and again["status"] == "queued"


def test_claim_takes_the_oldest_due_job_of_a_pool(jobs, clock):
    f1 = jobs.enqueue("r0001", "fetch", hotkey="hkA")
    f2 = jobs.enqueue("r0001", "fetch", hotkey="hkB")
    v = jobs.enqueue("r0001", "validate", track="short_read", hotkey="hkA")
    assert jobs.claim("heavy") is None
    got = jobs.claim("fetch")
    assert (got["id"], got["status"], got["started_at"]) == (f1["id"], "running", clock.now)
    assert jobs.claim("light")["id"] == v["id"]
    jobs.retry_later(f1["id"], 60, "grace not over")
    assert jobs.claim("fetch")["id"] == f2["id"]  # f1 is not due yet
    assert jobs.claim("fetch") is None
    clock.now += 60
    again = jobs.claim("fetch")
    assert (again["id"], again["attempts"], again["error"]) == (f1["id"], 0, "grace not over")


def test_claim_skips_jobs_of_cancelled_rounds(db, jobs):
    add_round(db, "r0001", "cancelled")
    add_round(db, "r0002", "open")
    jobs.enqueue("r0001", "run", track="short_read", hotkey="hkA")
    b = jobs.enqueue("r0002", "run", track="short_read", hotkey="hkA")
    assert jobs.claim("heavy")["id"] == b["id"]
    assert jobs.claim("heavy") is None


def test_one_prepare_per_track_even_after_a_cancel(jobs):
    s1 = jobs.enqueue("r0001", "prepare", track="short_read")
    s2 = jobs.enqueue("r0002", "prepare", track="short_read")
    l2 = jobs.enqueue("r0002", "prepare", track="long_read")
    assert jobs.claim("prepare")["id"] == s1["id"]
    assert jobs.claim("prepare")["id"] == l2["id"]  # s2 shares the reference bundle with the running s1
    assert jobs.claim("prepare") is None
    jobs.cancel_round("r0001")  # s1's handler keeps executing...
    assert jobs.claim("prepare") is None
    jobs.finish(s1["id"], {"late": True})  # ...until it returns
    assert jobs.get(s1["id"])["status"] == "cancelled" and jobs.get(s1["id"])["result"] is None
    assert jobs.claim("prepare")["id"] == s2["id"]


def test_fail_backs_off_then_fails_and_retry_requeues(jobs, clock):
    j = jobs.enqueue("r0001", "run", track="short_read", hotkey="hkA", max_attempts=3)
    jobs.claim("heavy")
    assert jobs.fail(j["id"], "boom 1") == "queued"
    row = jobs.get(j["id"])
    assert (row["status"], row["attempts"], row["not_before"], row["error"]) == ("queued", 1, clock.now + 30, "boom 1")
    clock.now += 30
    jobs.claim("heavy")
    assert jobs.fail(j["id"], "boom 2") == "queued"
    assert jobs.get(j["id"])["not_before"] == clock.now + 60
    clock.now += 60
    jobs.claim("heavy")
    assert jobs.fail(j["id"], "boom 3") == "failed"
    assert jobs.claim("heavy") is None

    with pytest.raises(NiomeError) as e:
        jobs.retry(999)
    assert e.value.code == "JOB_NOT_FOUND" and e.value.exit_code == 2
    again = jobs.retry(j["id"])
    assert (again["status"], again["attempts"], again["not_before"], again["error"]) == ("queued", 0, 0, "boom 3")
    with pytest.raises(NiomeError) as e:
        jobs.retry(j["id"])
    assert e.value.code == "JOB_NOT_FAILED" and e.value.exit_code == 2


def test_outcomes_of_cancelled_jobs_are_ignored(jobs):
    a = jobs.enqueue("r0001", "fetch", hotkey="hkA")
    b = jobs.enqueue("r0001", "fetch", hotkey="hkB")
    jobs.claim("fetch")
    jobs.claim("fetch")
    assert jobs.cancel_round("r0001") == 2
    jobs.finish(a["id"], {"ok": True})
    assert jobs.fail(b["id"], "late") == "ignored"
    jobs.retry_later(b["id"], 0, "late")
    assert [jobs.get(x["id"])["status"] for x in (a, b)] == ["cancelled", "cancelled"]
    assert jobs.pending("r0001") == 0


def test_rerun_counts_list_and_pending(jobs):
    a = jobs.enqueue("r0001", "fetch", hotkey="hkA")
    b = jobs.enqueue("r0001", "validate", track="short_read", hotkey="hkA")
    jobs.claim("fetch")
    jobs.finish(a["id"], {"bundle_hash": "ab"})
    assert jobs.get(a["id"])["result"] == {"bundle_hash": "ab"}
    assert jobs.counts("r0001") == {"fetch": {"done": 1}, "validate": {"queued": 1}}
    assert jobs.pending("r0001") == 1 and jobs.pending("r0001", ["fetch"]) == 0
    assert [j["id"] for j in jobs.list("r0001", kind="fetch", status="done")] == [a["id"]]
    again = jobs.rerun(a["id"])
    assert (again["status"], again["attempts"], again["result"], again["error"]) == ("queued", 0, None, None)
    assert jobs.rerun(b["id"]) == jobs.get(b["id"])  # queued: unchanged


async def test_drain_runs_follow_on_jobs_and_each_job_once(db, clock, tmp_path):
    jobs = Jobs(db, retry_s=0, clock=clock)  # failures and RetryLater(0) are due again at once
    calls = []

    async def fetch(job):
        calls.append(("fetch", job["hotkey"]))
        jobs.enqueue(job["round_id"], "validate", track="short_read", hotkey=job["hotkey"])
        return {}

    async def validate(job):
        calls.append(("validate", job["hotkey"]))
        if job["hotkey"] == "hkA":
            raise RetryLater(0, "not yet")
        jobs.enqueue(job["round_id"], "run", track="short_read", hotkey=job["hotkey"], max_attempts=3)
        return {}

    async def run(job):
        calls.append(("run", job["hotkey"]))
        raise RuntimeError("container failed")

    jobs.enqueue("r0001", "fetch", hotkey="hkA")
    jobs.enqueue("r0001", "fetch", hotkey="hkB")
    other = jobs.enqueue("r0002", "fetch", hotkey="hkC")
    w = worker(jobs, tmp_path, {"fetch": fetch, "validate": validate, "run": run})
    assert await w.drain("r0001") == 5
    assert sorted(calls) == [("fetch", "hkA"), ("fetch", "hkB"), ("run", "hkB"), ("validate", "hkA"),
                             ("validate", "hkB")]
    assert jobs.counts("r0001") == {"fetch": {"done": 2}, "validate": {"done": 1, "queued": 1}, "run": {"queued": 1}}
    assert jobs.get(other["id"])["status"] == "queued"  # another round's job

    calls.clear()
    assert await w.drain("r0001") == 2  # the two re-queued jobs, once each again
    assert sorted(calls) == [("run", "hkB"), ("validate", "hkA")]
    run_job = jobs.list("r0001", kind="run")[0]
    assert (run_job["attempts"], run_job["error"]) == (2, "container failed")


async def test_drain_honours_pool_slots(jobs, tmp_path):
    active = peak = 0

    async def run(job):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return {}

    for hk in "abcde":
        jobs.enqueue("r0001", "run", track="short_read", hotkey=hk)
    assert await worker(jobs, tmp_path, {"run": run}).drain() == 5
    assert peak == SLOTS["heavy"]


async def test_one_worker_at_a_time(jobs, tmp_path):
    started, release = asyncio.Event(), asyncio.Event()

    async def run(job):
        started.set()
        await release.wait()
        return {"ok": True}

    async def fetch(job):
        return {}

    first = jobs.enqueue("r0001", "run", track="short_read", hotkey="a")
    stop = asyncio.Event()
    service = worker(jobs, tmp_path, {"run": run}, slots={"heavy": 1})  # never claims fetch jobs
    task = asyncio.create_task(service.run(stop, poll=0.01))
    await asyncio.wait_for(started.wait(), 5)

    other = worker(jobs, tmp_path, {"fetch": fetch})
    jobs.enqueue("r0001", "fetch", hotkey="a")
    assert await other.drain() == 0  # the lock is held: the due fetch job is not run
    with pytest.raises(NotReady) as e:
        await other.run(asyncio.Event())
    assert e.value.code == "WORKER_RUNNING"

    release.set()
    stop.set()
    await asyncio.wait_for(task, 5)
    assert jobs.get(first["id"])["result"] == {"ok": True}
    assert await other.drain() == 1  # the lock was released


async def test_a_new_worker_requeues_jobs_left_running(jobs, tmp_path, monkeypatch):
    j = jobs.enqueue("r0001", "baseline", track="short_read")
    jobs.claim("heavy")  # its worker died while running it

    async def baseline(job):
        return {"ran": True}

    def locked():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(jobs, "requeue_running", locked)
    with pytest.raises(sqlite3.OperationalError):
        await worker(jobs, tmp_path, {"baseline": baseline}).drain()
    monkeypatch.undo()  # the failed start released the lock
    events = []
    w = Worker(jobs, {"baseline": baseline}, slots=SLOTS, lock_path=tmp_path / "worker.lock",
               cleanup=lambda: events.append(("cleanup", jobs.get(j["id"])["status"])))
    assert await w.drain() == 1
    # The dead worker's containers are removed before its job runs again.
    assert events == [("cleanup", "running")] and jobs.get(j["id"])["status"] == "done"


async def test_a_failing_cleanup_does_not_stop_the_worker(jobs, tmp_path):
    def docker_down():
        raise RuntimeError("DOCKER_UNAVAILABLE")

    async def fetch(job):
        return {}

    jobs.enqueue("r0001", "fetch", hotkey="a")
    w = Worker(jobs, {"fetch": fetch}, slots=SLOTS, lock_path=tmp_path / "worker.lock", cleanup=docker_down)
    assert await w.drain() == 1  # jobs that need docker fail and retry on their own


async def test_drain_runs_only_the_given_kinds(jobs, tmp_path):
    async def prepare(job):
        jobs.enqueue(job["round_id"], "baseline", track=job["track"])
        return {}

    jobs.enqueue("r0001", "prepare", track="short_read")
    assert await worker(jobs, tmp_path, {"prepare": prepare}).drain("r0001", only=("prepare",)) == 1
    assert jobs.counts("r0001") == {"prepare": {"done": 1}, "baseline": {"queued": 1}}


async def test_the_tracks_prepare_in_parallel_with_the_default_slots(jobs, tmp_path):
    from niome_subnet.config import DEFAULTS
    slots = {**SLOTS, "prepare": DEFAULTS["owner"]["worker"]["prepare_slots"]}
    running, peak = set(), 0
    both = asyncio.Event()

    async def prepare(job):
        nonlocal peak
        running.add(job["track"])
        peak = max(peak, len(running))
        if len(running) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 2)  # each waits for the other: a serial worker times out
        running.discard(job["track"])
        return {}

    jobs.enqueue("r0001", "prepare", track="short_read")
    jobs.enqueue("r0001", "prepare", track="long_read")
    assert await worker(jobs, tmp_path, {"prepare": prepare}, slots).drain("r0001") == 2
    assert peak == 2 and jobs.counts("r0001") == {"prepare": {"done": 2}}


async def test_a_cancelled_drain_keeps_the_lock_while_its_jobs_may_still_run(jobs, tmp_path):
    started = asyncio.Event()

    async def run(job):
        started.set()
        await asyncio.sleep(60)  # e.g. a container step in a thread, which a cancel does not stop

    jobs.enqueue("r0001", "run", track="short_read", hotkey="a")
    w = worker(jobs, tmp_path, {"run": run})
    task = asyncio.create_task(w.drain())
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await worker(jobs, tmp_path, {"run": run}).drain() == 0  # held until this process exits
    w._unlock()


@pytest.mark.parametrize("size,expected", [("16g", 16 << 30), ("16GB", 16 << 30), ("16GiB", 16 << 30),
                                           ("512m", 512 << 20), ("512MB", 512 << 20), ("1024", 1024), (4096, 4096)])
def test_worker_memory_sizes_parse_as_docker_does(size, expected):
    assert parse_bytes(size) == expected


def test_backoff_doubles_up_to_the_cap(jobs):
    jobs.retry_s = 60
    assert [jobs.backoff(n) for n in (1, 2, 3, 4, 5)] == [60, 120, 240, 480, 900]
