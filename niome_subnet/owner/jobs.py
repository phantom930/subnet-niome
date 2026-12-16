"""Owner job queue and worker.

The long steps of a round run as jobs: `prepare(track)`, `baseline(track)`, `fetch(hotkey)`,
`validate(track, hotkey)` and `run(track, hotkey)`. A job is a row of the `jobs` table, so the queue
survives restarts and every owner process (`serve all`, `serve worker`, the CLI) sees it.

Lifecycle (the `status` column)::

    queued           --claim-->         running
    running          --finish-->        done
    running          --fail-->          queued (attempts left; after a backoff) | failed
    running          --RetryLater-->    queued (after its delay; attempts unchanged)
    failed           --retry-->         queued (operator action)
    done | failed    --rerun-->         queued (e.g. a re-fetch)
    queued | running --cancel_round-->  cancelled

Exactly one worker process runs jobs: it holds an exclusive `flock` on the worker lock file, so there are no
leases or heartbeats. A job still `running` when a worker takes the lock belonged to a dead worker and goes
back to `queued`, after the worker's `cleanup` (the adapter's leftover containers) ran. A worker that had
to cancel a job whose thread still runs keeps the lock until its process exits. Handlers are coroutines
(blocking work through `asyncio.to_thread`); every DB write happens on the event loop through `Jobs`.

`enqueue` returns the live job of a key (round, kind, track, hotkey) unless that one was cancelled, so round
steps may enqueue on every call. Jobs of a cancelled round are never claimed. Prepares of one track share
its reference bundle, so a prepare is not claimed while another prepare of that track executes; that
includes one cancelled mid-run, whose `finished_at` stays unset until its handler returns.

`Worker.run` keeps every pool's slots busy until stopped (service mode). `Worker.drain` runs what is due now,
and what the handlers enqueue meanwhile, then returns (inline mode: tests, localnet, `--wait`); each job runs
at most once per call, so a job that failed or asked to retry later is left queued for the next call.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import time
from pathlib import Path
from typing import Awaitable, Callable, Collection, Optional

from ..errors import EXIT_USAGE, NiomeError, NotReady
from .db import Db

log = logging.getLogger(__name__)

KINDS = ("prepare", "baseline", "fetch", "validate", "run")
POOL_OF = {"prepare": "prepare", "baseline": "heavy", "run": "heavy", "validate": "light", "fetch": "fetch"}
QUEUED, RUNNING, DONE, FAILED, CANCELLED = "queued", "running", "done", "failed", "cancelled"
MAX_BACKOFF_S = 900.0
# On stop, how long running jobs may take to finish before they are cancelled (and re-queued at next start).
STOP_GRACE_S = 30.0

Handler = Callable[[dict], Awaitable[dict]]


class RetryLater(Exception):
    """Raised by a handler: back to queued after `delay_s` without counting an attempt."""

    def __init__(self, delay_s: float, error: str = ""):
        super().__init__(error)
        self.delay_s = delay_s
        self.error = error


def _job(row: Optional[dict]) -> Optional[dict]:
    """A job row with its result decoded (`result`, None until done)."""
    if row is None:
        return None
    result_json = row.pop("result_json")
    row["result"] = json.loads(result_json) if result_json is not None else None
    return row


def _marks(values: Collection) -> str:
    return ",".join("?" * len(values))


class Jobs:
    """The queue over the `jobs` table. Call it from the event loop thread only."""

    def __init__(self, db: Db, *, retry_s: float = 30.0, clock: Callable[[], float] = time.time):
        self.db = db
        self.retry_s = retry_s
        self.clock = clock

    def backoff(self, attempts: int) -> float:
        """Seconds before the next try after `attempts` failed ones: doubling from retry_s, capped."""
        return min(self.retry_s * 2 ** (attempts - 1), MAX_BACKOFF_S)

    def enqueue(self, round_id: str, kind: str, *, track: Optional[str] = None, hotkey: Optional[str] = None,
                max_attempts: int = 2) -> dict:
        """Queue a job, or return the live (not cancelled) job of the same key unchanged."""
        key = (round_id, kind, track, hotkey)
        live = "SELECT * FROM jobs WHERE round_id=? AND kind=? AND track IS ? AND hotkey IS ? AND status<>'cancelled'"
        # One statement: two processes enqueueing the same key cannot both insert.
        cur = self.db.x("INSERT INTO jobs(round_id, kind, track, hotkey, status, max_attempts, created_at) "
                        f"SELECT ?,?,?,?,'queued',?,? WHERE NOT EXISTS ({live})",
                        (*key, max_attempts, self.clock(), *key))
        job = _job(self.db.one(live + " ORDER BY id DESC LIMIT 1", key))
        if cur.rowcount:
            log.info("job %s queued: %s round=%s track=%s hotkey=%s", job["id"], kind, round_id, track, hotkey)
        return job

    def claim(self, pool: str, *, round_id: Optional[str] = None, exclude: Collection[int] = (),
              only: Optional[Collection[str]] = None) -> Optional[dict]:
        """Start the oldest due queued job of `pool` (optionally of one round and of the kinds `only`,
        never one in `exclude`)."""
        kinds = [k for k in KINDS if POOL_OF[k] == pool and (only is None or k in only)]
        if not kinds:
            return None
        sql = (f"SELECT j.id FROM jobs j WHERE j.status='queued' AND j.kind IN ({_marks(kinds)}) AND j.not_before<=? "
               "AND NOT EXISTS (SELECT 1 FROM rounds r WHERE r.round_id=j.round_id AND r.phase='cancelled') "
               "AND NOT (j.kind='prepare' AND EXISTS (SELECT 1 FROM jobs p WHERE p.kind='prepare' "
               "AND p.track=j.track AND p.status IN ('running','cancelled') AND p.finished_at IS NULL))")
        now = self.clock()
        params: list = [*kinds, now]
        if round_id is not None:
            sql += " AND j.round_id=?"
            params.append(round_id)
        if exclude:
            sql += f" AND j.id NOT IN ({_marks(exclude)})"
            params += list(exclude)
        row = self.db.one(sql + " ORDER BY j.id LIMIT 1", params)
        if row is None:
            return None
        cur = self.db.x("UPDATE jobs SET status='running', started_at=?, finished_at=NULL "
                        "WHERE id=? AND status='queued'", (now, row["id"]))
        return self.get(row["id"]) if cur.rowcount else None  # 0: cancelled by another process meanwhile

    def finish(self, job_id: int, result: dict) -> None:
        cur = self.db.x("UPDATE jobs SET status='done', result_json=?, error=NULL, finished_at=? "
                        "WHERE id=? AND status='running'", (json.dumps(result, sort_keys=True), self.clock(), job_id))
        if not cur.rowcount:
            self._ended(job_id)

    def fail(self, job_id: int, error: str) -> str:
        """Count a failed attempt: "queued" (retried after a backoff), "failed", or "ignored" (not running)."""
        job = self.get(job_id)
        attempts = job["attempts"] + 1
        now = self.clock()
        if attempts < job["max_attempts"]:
            status = QUEUED
            delay = self.backoff(attempts)
            cur = self.db.x("UPDATE jobs SET status='queued', attempts=?, error=?, not_before=? "
                            "WHERE id=? AND status='running'", (attempts, error, now + delay, job_id))
        else:
            status = FAILED
            cur = self.db.x("UPDATE jobs SET status='failed', attempts=?, error=?, finished_at=? "
                            "WHERE id=? AND status='running'", (attempts, error, now, job_id))
        if not cur.rowcount:
            self._ended(job_id)
            return "ignored"
        return status

    def retry_later(self, job_id: int, delay_s: float, error: str) -> None:
        cur = self.db.x("UPDATE jobs SET status='queued', error=?, not_before=? WHERE id=? AND status='running'",
                        (error or None, self.clock() + delay_s, job_id))
        if not cur.rowcount:
            self._ended(job_id)

    def _ended(self, job_id: int) -> None:
        """The handler of a job cancelled while it ran has returned: it no longer holds its prepare track."""
        self.db.x("UPDATE jobs SET finished_at=? WHERE id=? AND status='cancelled' AND finished_at IS NULL",
                  (self.clock(), job_id))

    def requeue_running(self) -> int:
        """At worker start: the jobs a dead worker was running go back to queued."""
        # The handlers of jobs cancelled while running died with that worker too.
        self.db.x("UPDATE jobs SET finished_at=? WHERE status='cancelled' AND finished_at IS NULL", (self.clock(),))
        return self.db.x("UPDATE jobs SET status='queued' WHERE status='running'").rowcount

    def cancel_round(self, round_id: str) -> int:
        # A running job's handler keeps executing: its finished_at is set when it returns (`_ended`).
        return self.db.x("UPDATE jobs SET status='cancelled', finished_at=CASE status WHEN 'queued' THEN ? END "
                         "WHERE round_id=? AND status IN ('queued','running')", (self.clock(), round_id)).rowcount

    def retry(self, job_id: int) -> dict:
        """Operator action: a failed job runs again with a fresh attempt budget (its error is kept)."""
        job = self._existing(job_id)
        if job["status"] != FAILED:
            raise NiomeError("JOB_NOT_FAILED", f"job {job_id} is {job['status']}; only a failed job can be retried",
                             exit_code=EXIT_USAGE)
        self.db.x("UPDATE jobs SET status='queued', attempts=0, not_before=0 WHERE id=?", (job_id,))
        return self.get(job_id)

    def rerun(self, job_id: int) -> dict:
        """A done or failed job runs again (e.g. a re-fetch): attempts 0, result and error cleared.

        A queued, running or cancelled job is returned unchanged."""
        self._existing(job_id)
        self.db.x("UPDATE jobs SET status='queued', attempts=0, not_before=0, result_json=NULL, error=NULL "
                  "WHERE id=? AND status IN ('done','failed')", (job_id,))
        return self.get(job_id)

    def _existing(self, job_id: int) -> dict:
        job = self.get(job_id)
        if job is None:
            raise NiomeError("JOB_NOT_FOUND", f"job {job_id} not found", exit_code=EXIT_USAGE)
        return job

    def get(self, job_id: int) -> Optional[dict]:
        return _job(self.db.one("SELECT * FROM jobs WHERE id=?", (job_id,)))

    def list(self, round_id: Optional[str] = None, *, kind: Optional[str] = None, status: Optional[str] = None,
             limit: int = 500) -> list[dict]:
        sql, params = "SELECT * FROM jobs WHERE 1=1", []
        for col, value in (("round_id", round_id), ("kind", kind), ("status", status)):
            if value is not None:
                sql += f" AND {col}=?"
                params.append(value)
        return [_job(r) for r in self.db.q(sql + " ORDER BY id LIMIT ?", [*params, limit])]

    def counts(self, round_id: str) -> dict[str, dict[str, int]]:
        """{kind: {status: n}} of a round."""
        out: dict[str, dict[str, int]] = {}
        for r in self.db.q("SELECT kind, status, COUNT(*) AS n FROM jobs WHERE round_id=? GROUP BY kind, status",
                           (round_id,)):
            out.setdefault(r["kind"], {})[r["status"]] = r["n"]
        return out

    def pending(self, round_id: str, kinds: Optional[Collection[str]] = None) -> int:
        """Queued + running jobs of a round (of `kinds` only, when given)."""
        sql, params = "SELECT COUNT(*) AS n FROM jobs WHERE round_id=? AND status IN ('queued','running')", [round_id]
        if kinds is not None:
            sql += f" AND kind IN ({_marks(kinds)})"
            params += list(kinds)
        return self.db.one(sql, params)["n"]


class Worker:
    """Runs queued jobs in slot pools (`slots`: pool -> number of jobs at once); see the module docstring."""

    def __init__(self, jobs: Jobs, handlers: dict[str, Handler], *, slots: dict[str, int], lock_path: Path,
                 cleanup: Optional[Callable[[], object]] = None):
        self.jobs = jobs
        self.handlers = handlers
        self.slots = slots
        self.lock_path = Path(lock_path)
        self.cleanup = cleanup
        self._lock_fd: Optional[int] = None

    def _lock(self) -> bool:
        """Take the worker lock, remove what a stopped worker left running (`cleanup`) and re-queue its jobs.
        False when another worker holds the lock."""
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self._lock_fd = fd
        if self.cleanup is not None:  # a re-queued job must not run next to its orphaned container
            try:
                self.cleanup()
            except Exception as e:  # noqa: BLE001  (e.g. docker is down: its jobs fail and retry later)
                log.warning("worker: removing leftover containers failed: %s", e)
        try:
            n = self.jobs.requeue_running()
        except BaseException:  # e.g. the database stayed locked: do not keep the lock (later drains would get 0)
            self._unlock()
            raise
        if n:
            log.warning("re-queued %d job(s) left running by a stopped worker", n)
        return True

    def _unlock(self, cancelled: Collection[asyncio.Task] = ()) -> None:
        """Release the lock, unless jobs were `cancelled`: their threads still run until this process exits."""
        if cancelled:
            log.warning("worker: %d cancelled job(s) still run; the worker lock is held until this process exits",
                        len(cancelled))
            return
        os.close(self._lock_fd)  # closing the descriptor releases the flock
        self._lock_fd = None

    async def run(self, stop: asyncio.Event, poll: float = 1.0) -> None:
        """Service mode: run jobs until `stop` is set. NotReady WORKER_RUNNING if another worker runs."""
        if not self._lock():
            raise NotReady("WORKER_RUNNING", f"another worker holds {self.lock_path}",
                           hint="only one `owner serve all|worker` process may run jobs")
        log.info("worker started: slots %s", self.slots)
        running: dict[str, set[asyncio.Task]] = {pool: set() for pool in self.slots}
        late: set[asyncio.Task] = set()
        try:
            while not stop.is_set():
                try:
                    self._start(running)
                except Exception:  # noqa: BLE001  (e.g. the database stayed locked: keep the worker alive)
                    log.exception("worker: claiming jobs failed")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=poll)
            tasks = set().union(*running.values())
            if tasks:
                log.info("worker stopping: waiting up to %.0f s for %d job(s)", STOP_GRACE_S, len(tasks))
                _, late = await asyncio.wait(tasks, timeout=STOP_GRACE_S)
                for t in late:
                    t.cancel()  # its row stays running and is re-queued when a worker starts again
                await asyncio.gather(*late, return_exceptions=True)
        finally:
            self._unlock(late)
        log.info("worker stopped")

    async def drain(self, round_id: Optional[str] = None, only: Optional[Collection[str]] = None) -> int:
        """Inline mode: run the due jobs (of `round_id`, or all; of the kinds `only`, or all) and those
        enqueued meanwhile, each at most once.

        Returns the number of jobs run; 0 when another worker holds the lock."""
        if not self._lock():
            return 0
        ran: set[int] = set()
        running: dict[str, set[asyncio.Task]] = {pool: set() for pool in self.slots}
        try:
            while True:
                self._start(running, round_id=round_id, only=only, ran=ran)
                tasks = set().union(*running.values())
                if not tasks:
                    return len(ran)
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            left = set().union(*running.values())
            for t in left:
                t.cancel()  # only when drain itself failed or was cancelled
            self._unlock(left)

    def _start(self, running: dict[str, set[asyncio.Task]], *, round_id: Optional[str] = None,
               only: Optional[Collection[str]] = None, ran: Optional[set[int]] = None) -> None:
        """Claim jobs into every free slot and start them (`ran`: jobs this drain ran, never claimed again)."""
        for pool, n in self.slots.items():
            while len(running[pool]) < n:
                job = self.jobs.claim(pool, round_id=round_id, exclude=ran or (), only=only)
                if job is None:
                    break
                if ran is not None:
                    ran.add(job["id"])
                task = asyncio.create_task(self.run_job(job), name=f"job-{job['id']}")
                running[pool].add(task)
                task.add_done_callback(running[pool].discard)

    async def run_job(self, job: dict) -> None:
        """Run a claimed job's handler and record the outcome."""
        log.info("job %s started: %s round=%s track=%s hotkey=%s", job["id"], job["kind"], job["round_id"],
                 job["track"], job["hotkey"])
        try:
            result = await self.handlers[job["kind"]](job)
        except RetryLater as e:
            log.info("job %s: retry in %.0f s %s", job["id"], e.delay_s, e.error)
            self.jobs.retry_later(job["id"], e.delay_s, e.error)
        except Exception as e:  # noqa: BLE001  (the handler's failure is the job's outcome)
            log.exception("job %s (%s round=%s track=%s hotkey=%s) failed", job["id"], job["kind"],
                          job["round_id"], job["track"], job["hotkey"])
            self.jobs.fail(job["id"], str(e) or type(e).__name__)
        else:
            self.jobs.finish(job["id"], result)
            log.info("job %s done", job["id"])
