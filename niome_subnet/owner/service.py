"""Owner round service: create → open → verify → evaluate → score → close → publish (doc §3, §5).

Each step is idempotent per (round, phase): calling a step that the round has
already passed is a no-op that reports `changed: false`. Every transition is
written to the DB with its actor, so a crash resumes instead of re-running.
CLI admin commands, `owner serve all` and the tests all call these methods.

Long work runs as jobs (`owner/jobs.py`) that the steps enqueue: preparing each
track (its patient data, from the round seed made then) and its baselines when
evaluation starts, after verify, so no evaluation data exists while miners can still
commit; fetching and validating each bundle after the commit deadline; running each
accepted model. A step whose jobs are not done
raises NotReady and is called again later. With `owner.worker.mode: inline` (or
`wait=True`) a step first runs the due jobs itself; otherwise the worker
(`owner serve worker`, part of `serve all`) runs them.

Bundle rounds (`requires_bundle`): each round has its own encryption key and
task seed (`owner/secrets.py`). Verify checks payments once, then downloads,
decrypts and unpacks each accepted bundle (`owner/intake.py`) and validates
each track's weights. Evaluate first applies the duplicate gates over all
validated models in chain order (`owner/gates.py`), then runs the ones that pass.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from pathlib import Path
from typing import Any, Callable, Collection, Optional

from ..config import Config, rao_to_tao_str
from ..core import codec, payments, rounds
from ..core.chain import Chain, StateUnavailable
from ..core.similarity import save_sketch
from ..core.weights import KING, Contender, decide_king, is_eligible, king_shares, total_score
from ..errors import NiomeError, NotReady, Rejected
from ..tasks.base import PreparedRound, TaskAdapter, load_adapter
from . import gates, intake, publish
from .db import Db
from .jobs import DONE, FAILED, Jobs, RetryLater, Worker
from .secrets import RoundSecrets

log = logging.getLogger(__name__)

# Submission statuses.
PENDING = "pending"
REJECTED = "rejected"
ACCEPTED = "accepted"
EVALUATED = "evaluated"
SCORED = "scored"

PAYLOAD_INVALID = "PAYLOAD_INVALID"
WRONG_ROUND = "WRONG_ROUND"
VALIDATION_FAILED = "VALIDATION_FAILED"


def _submission_key(payload: Optional[str]) -> Optional[tuple[str, str, str]]:
    """(round, commit hash, pay ref) of a payload; commits with the same key name the same submission."""
    try:
        c = codec.decode(payload or "")
    except codec.CodecError:
        return None
    return c.round_id, c.commit_hash, str(c.pay_ref)


def select_submissions(rows: list[dict]) -> list[tuple[dict, list[dict]]]:
    """Pick each hotkey's submission from its commitments in the window.

    A pay ref is bound to the first commit of a hotkey that names it: a later
    commit by the same hotkey with a ref it already committed is ignored, so a
    paid commit cannot be swapped for another bundle for free. Among the
    remaining commits the latest one counts (a new payment is a new submission).
    Undecodable payloads name no ref and still count as the latest commit.

    Returns (submission, re-commits ignored after it) per hotkey, in the
    submission's chain order: earlier submissions claim payments first.
    """
    by_hotkey: dict[str, tuple[Optional[dict], set, list]] = {}
    for row in sorted(rows, key=lambda c: (c["block"], c["xt_index"])):
        sub, refs, ignored = by_hotkey.get(row["hotkey"], (None, set(), []))
        try:
            ref: Optional[str] = str(codec.decode(row["payload"] or "").pay_ref)
        except codec.CodecError:
            ref = None
        if ref is not None and ref in refs:
            ignored.append(row)
        else:
            if ref is not None:
                refs.add(ref)
            sub = row
        by_hotkey[row["hotkey"]] = (sub, refs, ignored)
    out = [(sub, [i for i in ignored if (i["block"], i["xt_index"]) > (sub["block"], sub["xt_index"])])
           for sub, _, ignored in by_hotkey.values() if sub is not None]
    return sorted(out, key=lambda s: (s[0]["block"], s[0]["xt_index"]))


def recommit_note(sub: dict, ignored: list[dict]) -> str:
    """Note the ignored re-commits, except re-commits of the same submission (a repo update or a repeat)."""
    key = _submission_key(sub["payload"])
    others = [c for c in ignored if _submission_key(c["payload"]) != key]
    if not others:
        return ""
    at = ", ".join(f"{c['block']}-{c['xt_index']}" for c in others)
    return (f"; ignored re-commit at {at}: it reuses a pay ref this hotkey already committed "
            f"(the first commit with a pay ref counts)")


def make_adapter(cfg: Config, name: str | None = None, **overrides: Any) -> TaskAdapter:
    """The configured task adapter (or adapter `name`); `overrides` replace settings (e.g. `owner adapter
    test`'s state dir)."""
    settings: dict[str, Any] = dict(
        scores_path=cfg.mock_scores_path, tracks=tuple(cfg.tracks),
        requires_bundle=bool(cfg.get("owner.mock_requires_bundle")),
        configs={t: cfg.resolve_path(p) for t, p in (cfg.get("task.configs") or {}).items()},
        reference_dir=cfg.resolve_path(cfg.get("task.reference_dir")),
        reference_name=cfg.get("task.reference_name"), images=dict(cfg.get("task.images") or {}),
        gpu=bool(cfg.get("task.gpu")), limits=dict(cfg.get("task.limits") or {}),
        near_copy_eps=float(cfg.get("task.near_copy_eps")), state_dir=cfg.owner_workdir / "state",
        scope=f"niome-{cfg.netuid}")
    return load_adapter(name or cfg.adapter_name, **{**settings, **overrides})


class OwnerService:
    def __init__(self, db: Db, chain: Chain, cfg: Config, adapter: Optional[TaskAdapter] = None):
        self.db = db
        self.chain = chain
        self.cfg = cfg
        self.adapter = adapter or make_adapter(cfg)
        self.netuid = cfg.netuid
        self.jobs = Jobs(db, retry_s=float(cfg.get("owner.worker.retry_s")))
        self.secrets = RoundSecrets(db, cfg, chain)

    # ------------------------------------------------------------------ helpers
    def _round(self, round_id: Optional[str]) -> dict:
        r = self.db.round(round_id) if round_id else self.db.current_round()
        if r is None:
            raise NiomeError("ROUND_NOT_FOUND", f"round {round_id or '(current)'} not found", exit_code=2)
        return r

    def _contract(self, r: dict) -> dict:
        return json.loads(r["contract_json"])

    def _transition(self, r: dict, dst: str, actor: str, block: Optional[int], detail: Optional[dict] = None,
                    ops: Optional[Callable[[], None]] = None, **fields: Any) -> None:
        """Move the round to `dst`; `ops` runs in the same DB transaction."""
        rounds.require_transition(r["round_id"], r["phase"], dst)
        with self.db.tx():
            cur = self.db.round(r["round_id"])
            if cur is None or cur["phase"] != r["phase"]:
                raise NotReady("PHASE_CHANGED", f"round {r['round_id']} changed phase concurrently")
            if cur["commit_deadline"] != r["commit_deadline"]:
                raise NotReady("DEADLINE_CHANGED", f"round {r['round_id']}'s commit deadline changed concurrently "
                                                   f"({r['commit_deadline']} -> {cur['commit_deadline']}); re-run")
            if ops is not None:
                ops()
            self.db.update_round(r["round_id"], phase=dst, **fields)
            self.db.log_transition(r["round_id"], r["phase"], dst, block, actor, detail)
        log.info("round %s: %s -> %s (%s)", r["round_id"], r["phase"], dst, actor)

    def _tracks(self, r: dict) -> dict[str, float]:
        """Tracks and shares fixed in the round's contract (a config change mid-round does not apply)."""
        return {t: float(v["share"]) for t, v in self._contract(r)["tracks"].items()}

    def _bundle_round(self, r: dict) -> bool:
        return bool(self._contract(r).get("requires_bundle"))


    def _check_adapter(self, r: dict) -> None:
        a = self.adapter
        if (r["adapter"], r["adapter_version"]) != (a.task_id, a.version):
            raise NiomeError("ADAPTER_MISMATCH",
                             f"round {r['round_id']} was created with {r['adapter']} {r['adapter_version']}, "
                             f"this node runs {a.task_id} {a.version}", exit_code=2,
                             hint="finish the round with the adapter it was created with, or cancel it")

    def _check_track(self, r: dict, track: Optional[str]) -> list[str]:
        """The round's tracks, or just `track` (which must be one of them)."""
        all_tracks = list(self._tracks(r))
        if track is None:
            return all_tracks
        if track not in all_tracks:
            raise NiomeError("UNKNOWN_TRACK", f"round {r['round_id']} has no track {track!r}", exit_code=2,
                             details={"tracks": all_tracks})
        return [track]

    def _noop(self, r: dict, step: str) -> dict:
        return {"round_id": r["round_id"], "step": step, "phase": r["phase"], "changed": False}

    def _workdir(self) -> Path:
        d = self.cfg.owner_workdir
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _prepared(self, r: dict, track: str) -> PreparedRound:
        return self.adapter.load_prepared(r["round_id"], track, self.cfg.owner_workdir,
                                          self._contract(r)["tracks"][track])

    def _weights_dir(self, round_id: str, hotkey: str, commit_hash: str) -> Path:
        """Where intake unpacks a bundle: one read-only `<track>/` dir per track."""
        return self.cfg.owner_workdir / round_id / "submissions" / hotkey / commit_hash

    # ------------------------------------------------------------------ jobs
    def worker(self) -> Worker:
        handlers = {"prepare": self._job_prepare, "baseline": self._job_baseline, "fetch": self._job_fetch,
                    "validate": self._job_validate, "run": self._job_run}
        runner = getattr(self.adapter, "runner", None)  # container steps (uc04); the mock adapter has none
        return Worker(self.jobs, handlers, slots=self.cfg.worker_slots(), lock_path=self._workdir() / "worker.lock",
                      cleanup=runner.remove_leftovers if runner is not None else None)

    async def drain(self, round_id: Optional[str] = None, only: Optional[Collection[str]] = None) -> int:
        """Run the due jobs (of the kinds `only`, or all) here and now (inline mode); 0 when the worker
        process holds the queue."""
        return await self.worker().drain(round_id, only)

    async def _maybe_drain(self, round_id: str, wait: Optional[bool], only: Optional[Collection[str]] = None) -> None:
        """Run the round's due jobs here with `wait=True`, or by default in inline mode."""
        inline = self.cfg.get("owner.worker.mode") == "inline" if wait is None else wait
        if inline:
            await self.drain(round_id, only)

    def _check_jobs(self, round_id: str, kinds: tuple[str, ...], busy_code: str, failed_code: str) -> None:
        """NotReady while jobs of these kinds are queued or running, or when one failed (it needs the operator)."""
        failed = [j["id"] for j in self.jobs.list(round_id, status=FAILED) if j["kind"] in kinds]
        if failed:
            raise NotReady(failed_code, f"round {round_id}: {'/'.join(kinds)} job(s) {failed} failed",
                           hint="see `niome owner eval show JOB`; fix the cause, then `niome owner eval retry JOB` "
                                "(or cancel the round: its payments carry over to the next one)",
                           details={"failed_jobs": failed})
        busy = self.jobs.pending(round_id, kinds)
        if busy:
            raise NotReady(busy_code, f"round {round_id}: {busy} {'/'.join(kinds)} job(s) not finished yet",
                           details={"jobs": self.jobs.counts(round_id)})

    def _job_round(self, job: dict) -> dict:
        r = self._round(job["round_id"])
        self._check_adapter(r)
        return r

    async def _job_prepare(self, job: dict) -> dict:
        r = self._job_round(job)
        rid, t = r["round_id"], job["track"]
        seed = self.secrets.seed_path(rid) if self.db.round_secrets(rid) else None
        prepared = await asyncio.to_thread(self.adapter.prepare_round, rid, t, self._workdir(), seed)
        public = self.adapter.public_contract(prepared)
        with self.db.tx():
            cur = self.db.round(rid)
            if cur is None or cur["phase"] in rounds.TERMINAL:  # cancelled meanwhile
                return {"skipped": cur["phase"] if cur else None}
            contract = json.loads(cur["contract_json"])
            contract["tracks"][t] = {"share": contract["tracks"][t]["share"], "prepared": True, **public}
            self.db.update_round(rid, contract_json=json.dumps(contract, sort_keys=True))
        self.jobs.enqueue(rid, "baseline", track=t)
        return {"eval_manifest": prepared.eval_manifest}

    async def _job_baseline(self, job: dict) -> dict:
        r = self._job_round(job)
        await asyncio.to_thread(self.adapter.run_baselines, self._prepared(r, job["track"]), job["track"])
        return {}

    async def _job_fetch(self, job: dict) -> dict:
        """Download, decrypt and unpack one bundle; then queue the validation of each of its tracks.

        Failures the miner can cause (repo or file missing or not public, wrong file) are retried with backoff and become
        final only after `task.fetch.min_attempts` attempts over `min_span_s` seconds and once the
        repo can no longer change (commit deadline + fetch grace). Owner-side errors fail the job."""
        r = self._job_round(job)
        rid, hk = r["round_id"], job["hotkey"]
        c = self.db.commitment(rid, hk)
        b = self.db.bundle(rid, hk)
        if c is None or c["status"] != ACCEPTED or b is None or b["status"] != "waiting":
            return {"skipped": True}
        watched = self.db.watched_to()  # before the repo: the commits up to here are the ones it saw
        repo = self._bundle_repo(r, c)
        now = time.time()
        first = b["first_attempt_at"] or now
        limit = int(self._contract(r)["bundle_max_bytes"])
        try:
            res = await asyncio.to_thread(
                intake.ingest, repo, round_id=rid, hotkey=hk,
                commit_hash=c["commit_hash"], pubkey=self.secrets.public_key(rid),
                private_key=self.secrets.private_key(rid), bundle_max_bytes=limit,
                cipher_path=self.cfg.owner_bundles_dir / rid / f"{hk}.enc",
                weights_dir=self._weights_dir(rid, hk, c["commit_hash"]))
        except intake.IntakeError as e:
            attempts = int(b["attempts"]) + 1
            row = {"round_id": rid, "hotkey": hk, "repo": repo, "attempts": attempts, "first_attempt_at": first,
                   "last_error": f"{e.code}: {e.message}"}
            f = self.cfg.get("task.fetch")
            # Final only if the repo that failed was the miner's last: no repo update can come after `watched`.
            final = (attempts >= int(f["min_attempts"]) and now - first >= float(f["min_span_s"])
                     and watched >= int(r["commit_deadline"]) + self._grace(r))
            if not final:
                self.db.upsert_bundle(row)
                raise RetryLater(self.jobs.backoff(attempts), row["last_error"])
            with self.db.tx():
                self.db.upsert_bundle({**row, "status": "rejected", "reason": e.code})
                self.db.x("UPDATE commitments SET status=?, reason=?, detail=? WHERE round_id=? AND hotkey=?",
                          (REJECTED, e.code, e.message, rid, hk))
            return {"rejected": e.code}
        with self.db.tx():  # a re-run skips an ok bundle: its validate jobs must exist with it
            self.db.upsert_bundle({"round_id": rid, "hotkey": hk, "repo": repo, "source": res.source,
                                   "status": "ok", "reason": None,
                                   "bundle_hash": res.bundle_hash, "tracks": json.dumps(res.tracks),
                                   "cipher_hash": res.cipher_hash, "size_bytes": res.size_bytes, "fetched_at": now,
                                   "attempts": int(b["attempts"]) + 1, "first_attempt_at": first,
                                   "last_error": None})
            for t in res.tracks:
                if t in self._tracks(r):
                    self.jobs.enqueue(rid, "validate", track=t, hotkey=hk)
        return {"bundle_hash": res.bundle_hash, "tracks": res.tracks}

    def _grace(self, r: dict) -> int:
        return int(self._contract(r).get("fetch_grace_blocks") or 0)

    def _bundle_repo(self, r: dict, c: dict) -> str:
        """The Hugging Face repo of the hotkey's latest commit of this submission: a miner may move its file
        (same bundle, same payment, new repo) until commit deadline + fetch grace."""
        repo = codec.decode(c["payload"]).repo
        key = _submission_key(c["payload"])
        end = int(r["commit_deadline"]) + self._grace(r)
        for row in self.db.q("SELECT payload FROM chain_commitments WHERE netuid=? AND hotkey=? AND success=1 "
                             "AND (block>? OR (block=? AND xt_index>?)) AND block<=? ORDER BY block, xt_index",
                             (self.netuid, c["hotkey"], c["block"], c["block"], c["xt_index"], end)):
            if _submission_key(row["payload"]) == key:
                repo = codec.decode(row["payload"]).repo or repo
        assert repo is not None  # verify rejects bundle-round payloads without a repo
        return repo

    async def _job_validate(self, job: dict) -> dict:
        r = self._job_round(job)
        rid, t, hk = r["round_id"], job["track"], job["hotkey"]
        c = self.db.commitment(rid, hk)
        weights = self._weights_dir(rid, hk, c["commit_hash"]) / t
        v = await asyncio.to_thread(self.adapter.validate_submission, t, weights, salt=self.secrets.salt())
        row = {"round_id": rid, "track": t, "hotkey": hk}
        if not v.ok:
            self.db.upsert_evaluation({**row, "status": "invalid", "gate": VALIDATION_FAILED,
                                       "details_json": json.dumps({"reason": v.reason})})
            return {"ok": False, "reason": v.reason}
        path = self.cfg.owner_sketch_dir / t / rid / f"{hk}.sk"
        path.parent.mkdir(parents=True, exist_ok=True)
        save_sketch(v.sketch, path)
        stock = v.details.get("stock_distance")
        details = {"fingerprint": v.fingerprint, "sketch_path": str(path),
                   "stock_distance": None if stock is None or math.isinf(stock) else stock}
        self.db.upsert_evaluation({**row, "status": "validated", "gate": None, "details_json": json.dumps(details)})
        return {"ok": True, "fingerprint": v.fingerprint}

    async def _job_run(self, job: dict) -> dict:
        r = self._job_round(job)
        rid, t, hk = r["round_id"], job["track"], job["hotkey"]
        c = self.db.commitment(rid, hk)
        if self._bundle_round(r):
            weights = self._weights_dir(rid, hk, c["commit_hash"]) / t
        else:  # no weights: the mock adapter scores by commit hash
            weights = self._workdir() / rid / "submissions" / hk
            weights.mkdir(parents=True, exist_ok=True)
            (weights / "submission.json").write_text(json.dumps(
                {"hotkey": hk, "commit_hash": c["commit_hash"], "round_id": rid}, sort_keys=True))
        out = await asyncio.to_thread(self.adapter.run_submission, self._prepared(r, t), t, hk, weights)
        e = next(iter(self.db.evaluations(rid, hotkey=hk, track=t)), None)
        details = json.loads(e["details_json"]) if e and e["details_json"] else {}
        self.db.upsert_evaluation({"round_id": rid, "track": t, "hotkey": hk, "status": "ran",
                                   "details_json": json.dumps({**details, "output": str(out)})})
        return {"output": str(out)}

    # ------------------------------------------------------------------ create/prepare/open
    async def create_round(self, actor: str = "cli", *, wait: Optional[bool] = None) -> dict:
        cur = self.db.current_round()
        if cur is not None and cur["phase"] not in rounds.TERMINAL:
            raise NotReady("ROUND_ACTIVE", f"round {cur['round_id']} is still {cur['phase']}",
                           hint=f"close or cancel {cur['round_id']} first")
        block = await self.chain.block()
        latest = self.db.latest_round()
        seq = (latest["seq"] + 1) if latest else 1
        round_id = codec.round_id_for(seq)
        if latest is None:
            window_start = block
        elif latest["phase"] == rounds.CLOSED and latest["close_block"] is not None:
            window_start = int(latest["close_block"])
        else:  # cancelled: payments made for it can be reused in the next round
            window_start = int(latest["window_start"])
        a = self.adapter
        bundle = bool(a.requires_bundle)
        fields = "<round_id>|<commit_hash hex>|<pay_block>-<pay_xt>"
        contract: dict[str, Any] = {
            "schema": "niome.round/1", "round_id": round_id, "seq": seq, "netuid": self.netuid,
            "task": {"adapter": a.task_id, "version": a.version, "release": a.release},
            "fee_rao": self.cfg.fee_rao, "fee_tao": rao_to_tao_str(self.cfg.fee_rao),
            "target": self.cfg.target, "target_label": self.cfg.get("target_label"),
            "window_start": window_start, "commit_blocks": int(self.cfg.get("rounds.commit_blocks")),
            "open_block": None, "commit_deadline": None, "requires_bundle": bundle,
            "payload_format": f"n1|{fields}",
            "tracks": {t: {"share": s, "prepared": False} for t, s in self.cfg.tracks.items()},
        }
        if bundle:
            # Bundles live in the miner's public Hugging Face repo; the commit names only the repo.
            contract.update(self.secrets.create(round_id), bundle_max_bytes=self.cfg.bundle_max_bytes,
                            fetch_grace_blocks=int(self.cfg.get("rounds.fetch_grace_blocks")),
                            bundle_transport=codec.TRANSPORT_HF,
                            bundle_path=codec.bundle_path("<round_id>", "<hotkey>", "<commit_hash>"),
                            payload_format=f"n2|{fields}|<namespace>/<repo>")
        now = time.time()
        with self.db.tx():
            self.db.insert_round({
                "round_id": round_id, "seq": seq, "adapter": a.task_id, "adapter_version": a.version,
                "phase": rounds.CREATED, "created_block": block, "window_start": window_start, "open_block": None,
                "commit_deadline": None, "commit_blocks": contract["commit_blocks"], "close_block": None,
                "fee_rao": self.cfg.fee_rao, "target": self.cfg.target,
                "contract_json": json.dumps(contract, sort_keys=True), "created_at": now, "updated_at": now})
            self.db.log_transition(round_id, None, rounds.CREATED, block, actor, {"window_start": window_start})
            # No seed and no prepare jobs here: both are made when evaluation starts (after verify).
        await self._maybe_drain(round_id, wait)
        return {"round_id": round_id, "step": "create", "phase": rounds.CREATED, "changed": True,
                "contract": self._contract(self._round(round_id)), "jobs": self.jobs.counts(round_id)}

    async def prepare_round(self, round_id: Optional[str] = None, actor: str = "cli", *,
                            wait: Optional[bool] = None) -> dict:
        """Make sure each track has its prepare (or, once prepared, baseline) job, re-queue the failed
        ones, and run them in inline mode. Only once the round is verified: no seed and no evaluation
        data exist while miners can still commit."""
        r = self._round(round_id)
        if r["phase"] in rounds.TERMINAL:
            return self._noop(r, "prepare")
        rid = r["round_id"]
        if not rounds.reached(r["phase"], rounds.VERIFIED):
            raise NotReady("NOT_VERIFIED", f"round {rid} is {r['phase']}: the data is prepared once it is verified",
                           hint="`niome owner eval run` makes the seed and prepares the data after verify")
        self._start_prepare(r)
        requeued = []
        for t, v in self._contract(self._round(rid))["tracks"].items():
            job = self.jobs.enqueue(rid, "baseline" if v.get("prepared") else "prepare", track=t)
            if job["status"] == FAILED:
                requeued.append(self.jobs.retry(job["id"]))
        if requeued:
            self.db.audit(actor, "round prepare", {"round_id": rid, "jobs": [j["id"] for j in requeued]})
        await self._maybe_drain(rid, wait)
        return {"round_id": rid, "step": "prepare", "phase": r["phase"], "changed": bool(requeued),
                "requeued": [{"id": j["id"], "kind": j["kind"], "track": j["track"]} for j in requeued],
                "jobs": self.jobs.counts(rid)}

    async def open_round(self, round_id: Optional[str] = None, actor: str = "cli", *,
                         wait: Optional[bool] = None) -> dict:
        """Open a created round. It has no seed and no data yet: evaluate makes them after verify."""
        r = self._round(round_id)
        if rounds.reached(r["phase"], rounds.OPEN) or r["phase"] == rounds.CANCELLED:
            return self._noop(r, "open")
        contract = self._contract(r)
        block = await self.chain.block()
        dl = rounds.Deadlines.at_open(window_start=r["window_start"], open_block=block,
                                      commit_blocks=int(r["commit_blocks"]))
        contract.update(open_block=dl.open_block, commit_deadline=dl.commit_deadline)
        self._transition(r, rounds.OPEN, actor, block, {"commit_deadline": dl.commit_deadline},
                         open_block=dl.open_block, commit_deadline=dl.commit_deadline,
                         contract_json=json.dumps(contract, sort_keys=True))
        return {"round_id": r["round_id"], "step": "open", "phase": rounds.OPEN, "changed": True,
                "open_block": dl.open_block, "commit_deadline": dl.commit_deadline}

    async def extend_round(self, round_id: Optional[str] = None, actor: str = "cli", *,
                           blocks: Optional[int] = None, to_block: Optional[int] = None, reason: str = "",
                           dry_run: bool = False) -> dict:
        """Move the commit deadline of an open round later, while commits are still open.

        Only later, never earlier: miners plan (and pay) against the published deadline. Not
        once the deadline is reached either: a commit that landed after it was already told
        COMMIT_LATE, and verification may be under way. The payment window grows with the
        deadline. Every extension is kept in the contract (`extensions`) and the round log."""
        r = self._round(round_id)
        if r["phase"] != rounds.OPEN:
            raise NotReady("ROUND_NOT_OPEN", f"round {r['round_id']} is {r['phase']}; only an open round can be "
                                             f"extended", details={"round_id": r["round_id"], "phase": r["phase"]})
        if (blocks is None) == (to_block is None):
            raise NiomeError("USAGE", "give exactly one of --blocks N or --to-block B", exit_code=2)
        old = int(r["commit_deadline"])
        new = old + int(blocks) if blocks is not None else int(to_block)  # type: ignore[arg-type]
        if new <= old:
            raise NiomeError("EXTEND_NOT_LATER", f"the new deadline {new} must be after the current one {old}",
                             exit_code=2, hint="a deadline can only move later")
        block = await self.chain.block()
        if block >= old:
            raise NotReady("DEADLINE_REACHED", f"round {r['round_id']}'s commit deadline {old} is reached "
                                               f"(block {block}); it can no longer be extended",
                           hint="verify and close it, or cancel it so payments carry over to the next round",
                           details={"block": block, "commit_deadline": old})
        ext = {"from": old, "to": new, "blocks": new - old, "at_block": block, "actor": actor, "reason": reason}
        out = {"round_id": r["round_id"], "step": "extend", "phase": r["phase"], "block": block,
               "old_commit_deadline": old, "commit_deadline": new, "blocks_added": new - old,
               "commit_blocks": new - int(r["open_block"]), "blocks_left": new - block}
        if dry_run:
            return {**out, "changed": False, "dry_run": True}
        contract = self._contract(r)
        contract["commit_deadline"] = new
        contract["commit_blocks"] = new - int(r["open_block"])
        contract.setdefault("extensions", []).append(ext)
        with self.db.tx():
            cur = self.db.round(r["round_id"])
            if cur is None or cur["phase"] != rounds.OPEN or int(cur["commit_deadline"]) != old:
                raise NotReady("ROUND_CHANGED", f"round {r['round_id']} changed concurrently; re-run")
            self.db.update_round(r["round_id"], commit_deadline=new, commit_blocks=new - int(r["open_block"]),
                                 contract_json=json.dumps(contract, sort_keys=True))
            self.db.log_transition(r["round_id"], rounds.OPEN, rounds.OPEN, block, actor, {"extend": ext})
        log.info("round %s: commit deadline %d -> %d (%s)", r["round_id"], old, new, actor)
        return {**out, "changed": True}

    def _held_payments(self, r: dict) -> list[tuple[codec.PayRef, str]]:
        """Payments this round's submissions hold, as (pay ref, claimant)."""
        held = []
        for c in self.db.commitments(r["round_id"]):
            if not c["pay_ref"]:
                continue
            ref, claimant = codec.PayRef.parse(c["pay_ref"]), f"{r['round_id']}:{c['hotkey']}"
            p = self.db.payment(ref.block, ref.xt_index)
            if p is not None and p["used_by"] == claimant:  # not a claim another submission holds
                held.append((ref, claimant))
        return held

    async def cancel_round(self, round_id: Optional[str] = None, actor: str = "cli", reason: str = "", *,
                           dry_run: bool = False) -> dict:
        """Cancel a round that is not scored yet (a scored round has fixed the shares: close it).

        The payments its submissions hold are released, and the next round keeps this round's
        payment window, so those fees count again there. Its queued jobs are dropped. A cancelled
        round cannot be reopened."""
        r = self._round(round_id)
        if r["phase"] in rounds.TERMINAL:
            if r["phase"] == rounds.CANCELLED and self._key_pending(r["round_id"]) and not dry_run:
                self.secrets.destroy(r["round_id"])  # the first cancel failed to
            return self._noop(r, "cancel")
        rounds.require_transition(r["round_id"], r["phase"], rounds.CANCELLED)
        block = await self.chain.block()
        out = {"round_id": r["round_id"], "step": "cancel", "block": block, "from_phase": r["phase"],
               "payments_released": len(self._held_payments(r))}
        if dry_run:
            return {**out, "phase": r["phase"], "changed": False, "dry_run": True}

        def release() -> None:
            held = self._held_payments(r)  # read again inside the transaction
            for ref, claimant in held:
                self.db.release_payment(ref.block, ref.xt_index, claimant)
            out["payments_released"] = len(held)

        self._transition(r, rounds.CANCELLED, actor, block, {"reason": reason}, ops=release, close_block=block)
        out["jobs_cancelled"] = self.jobs.cancel_round(r["round_id"])
        if self._key_pending(r["round_id"]):
            self.secrets.destroy(r["round_id"])  # mirrored ciphertexts of this round stay sealed
        return {**out, "phase": rounds.CANCELLED, "changed": True, "close_block": block}

    # ------------------------------------------------------------------ verify
    async def _readiness(self, r: dict) -> tuple[int, int]:
        fin = await self.chain.finalized_block()
        watched = self.db.watched_to()
        return fin, watched

    async def verify_round(self, round_id: Optional[str] = None, actor: str = "cli", dry_run: bool = False, *,
                           wait: Optional[bool] = None) -> dict:
        """Verify each submission's payment (once), then, in bundle rounds, take in each accepted bundle."""
        r = self._round(round_id)
        if r["phase"] != rounds.OPEN:
            if rounds.reached(r["phase"], rounds.VERIFIED) or r["phase"] == rounds.CANCELLED:
                return self._noop(r, "verify")
            rounds.require_transition(r["round_id"], r["phase"], rounds.VERIFIED)
        rid, deadline = r["round_id"], int(r["commit_deadline"])
        fin, watched = await self._readiness(r)
        if fin < deadline or watched < deadline:
            raise NotReady("WAITING_FOR_FINALIZATION",
                           f"commit deadline {deadline} not yet finalized and watched "
                           f"(finalized {fin}, watched {watched})",
                           details={"commit_deadline": deadline, "finalized": fin, "watched_to": watched})
        claimed: Optional[set] = set() if dry_run else None
        results = []
        for row, ignored in self._selected(r):  # in chain order: earlier submissions claim payments first
            if not dry_run and self.db.commitment(rid, row["hotkey"]) is not None:
                continue  # verified by an earlier call (bundle rounds wait for intake between calls)
            results.append(await self._verify_one(r, row, watched, dry_claims=claimed,
                                                  note=recommit_note(row, ignored)))
        if dry_run:
            counts = {s: sum(1 for x in results if x["status"] == s) for s in (ACCEPTED, REJECTED)}
            return {"round_id": rid, "step": "verify", "phase": r["phase"], "changed": False,
                    "dry_run": True, "submissions": results, **counts}
        if self._bundle_round(r):
            for c in self.db.commitments(rid, ACCEPTED):
                if self.db.bundle(rid, c["hotkey"]) is None:
                    self.db.upsert_bundle({"round_id": rid, "hotkey": c["hotkey"], "commit_hash": c["commit_hash"],
                                           "status": "waiting"})
                self.jobs.enqueue(rid, "fetch", hotkey=c["hotkey"], max_attempts=3)
            await self._maybe_drain(rid, wait, only=("fetch", "validate"))
            self._check_jobs(rid, ("fetch", "validate"), "VERIFYING", "INTAKE_FAILED")
        subs = [self._summary(c) for c in self.db.commitments(rid)]
        counts = {s: sum(1 for x in subs if x["status"] == s) for s in (ACCEPTED, REJECTED)}
        self._transition(r, rounds.VERIFIED, actor, fin, counts)
        return {"round_id": rid, "step": "verify", "phase": rounds.VERIFIED, "changed": True,
                "submissions": subs, **counts}

    def _selected(self, r: dict) -> list[tuple[dict, list[dict]]]:
        """Each hotkey's submission in the commit window, with the re-commits ignored after it."""
        if r["open_block"] is None:
            return []
        return select_submissions(self.db.window_commitments(self.netuid, int(r["open_block"]),
                                                             int(r["commit_deadline"])))

    async def _verify_one(self, r: dict, row: dict, watched: int, dry_claims: Optional[set] = None,
                          note: str = "") -> dict:
        """Verify one commitment. With dry_claims (a set), nothing is written: claims go to the set."""
        record = (lambda b, st, rs, d: self._record(b, st, rs, d + note, write=dry_claims is None))
        round_id, hotkey = r["round_id"], row["hotkey"]
        base = {"round_id": round_id, "hotkey": hotkey, "block": row["block"], "xt_index": row["xt_index"],
                "owner_coldkey": row["owner_coldkey"], "payload": row["payload"], "commit_hash": None,
                "pay_ref": None}
        try:
            c = codec.decode(row["payload"] or "")
        except codec.CodecError as e:
            return record(base, REJECTED, PAYLOAD_INVALID, str(e))
        base.update(commit_hash=c.commit_hash, pay_ref=str(c.pay_ref))
        if c.round_id != round_id:
            return record(base, REJECTED, WRONG_ROUND, f"payload names {c.round_id}, round is {round_id}")
        bad_format = self._format_problem(r, c)
        if bad_format:
            return record(base, REJECTED, PAYLOAD_INVALID, bad_format)
        ref = c.pay_ref
        owner = await self._owner_at_pay(hotkey, ref.block, row["owner_coldkey"])
        claimant = f"{round_id}:{hotkey}"
        pay = self.db.payment(ref.block, ref.xt_index)
        used_by = pay["used_by"] if pay else None
        if dry_claims is not None and used_by is None and (ref.block, ref.xt_index) in dry_claims:
            used_by = "(earlier commit in this dry run)"
        verdict = payments.verify(
            ref, record=self.db.get_extrinsic(ref.block, ref.xt_index), owner_coldkey=owner,
            target=r["target"], fee_rao=int(r["fee_rao"]), window_start=int(r["window_start"]),
            commit_deadline=int(r["commit_deadline"]), watched_to=watched,
            used_by=used_by, claimant=claimant)
        if not verdict.ok:
            if dry_claims is None:  # a reverify may reject a submission that held this claim
                self.db.release_payment(ref.block, ref.xt_index, claimant)
            return record(base, REJECTED, verdict.reason, verdict.detail)
        if dry_claims is not None:
            dry_claims.add((ref.block, ref.xt_index))
        elif not self.db.claim_payment(ref.block, ref.xt_index, claimant):
            return record(base, REJECTED, payments.ALREADY_USED, f"payment {ref} already used")
        return record(base, ACCEPTED, None, "payment verified")

    def _format_problem(self, r: dict, c: codec.Commitment) -> str:
        """Bundle rounds take n2 payloads (with the Hugging Face repo of the bundle), other rounds n1."""
        if self._bundle_round(r) and c.repo is None:
            return f"round {r['round_id']} takes bundles: the payload must be n2 with the Hugging Face repo"
        if not self._bundle_round(r) and c.repo is not None:
            return f"round {r['round_id']} takes no bundle: the payload must be n1 (no repo)"
        return ""

    # ------------------------------------------------------------------ precheck
    async def precheck(self, round_id: str, hotkey: str, payload: str) -> dict:
        """What verify would say if `hotkey` committed `payload` now, given the commits so far.

        Read-only. Uses the watcher's records plus the chain for what the watcher
        has not reached yet: finalized payment blocks and the latest on-chain
        commitment of each hotkey. `retry` marks a result that can change by
        waiting (the payment block is not finalized yet). In bundle rounds a
        re-commit of the same submission with a new repo (the miner moved its
        file) is accepted until commit deadline + fetch grace.
        """
        r = self._round(round_id)
        block = await self.chain.block()
        fin = await self.chain.finalized_block()
        watched = self.db.watched_to()
        out = {"round_id": r["round_id"], "hotkey": hotkey, "payload": payload, "block": block,
               "finalized": fin, "watched_to": watched}

        def res(ok: bool, reason: Optional[str] = None, detail: str = "", retry: bool = False) -> dict:
            return {**out, "ok": ok, "reason": reason, "detail": detail, "retry": retry}

        if r["phase"] != rounds.OPEN or r["open_block"] is None or block < int(r["open_block"]):
            return res(False, "ROUND_NOT_OPEN", f"round {r['round_id']} is {r['phase']}")
        deadline = int(r["commit_deadline"])
        # A commit sent now lands at block + 1 at the earliest; after the deadline only repo updates count.
        late = block >= deadline
        if late and (not self._bundle_round(r) or block >= deadline + self._grace(r)):
            return res(False, "DEADLINE_PASSED", f"block {block}: the commit deadline {deadline} has passed")
        try:
            c = codec.decode(payload)
        except codec.CodecError as e:
            return res(False, PAYLOAD_INVALID, str(e))
        if c.round_id != r["round_id"]:
            return res(False, WRONG_ROUND, f"payload names {c.round_id}, round is {r['round_id']}")
        bad_format = self._format_problem(r, c)
        if bad_format:
            return res(False, PAYLOAD_INVALID, bad_format)
        ref = c.pay_ref
        if ref.block > block:
            return res(False, payments.NOT_FOUND, f"pay block {ref.block} is ahead of the chain head {block}")

        # Commits so far: the watcher's history, plus on-chain commitments it has not reached.
        rows = self.db.window_commitments(self.netuid, int(r["open_block"]), deadline)
        seen = {(x["hotkey"], x["block"]) for x in rows}
        for hk, (b, p) in (await self.chain.commitments(self.netuid)).items():
            if watched < b and int(r["open_block"]) <= b <= deadline and (hk, b) not in seen:
                rows.append({"hotkey": hk, "block": b, "xt_index": 0, "payload": p, "owner_coldkey": None})
        mine = {"hotkey": hotkey, "block": block + 1, "xt_index": 1 << 30, "payload": payload,
                "owner_coldkey": None}
        selected = select_submissions(rows + [mine])
        for sub, ignored in selected:
            if sub["hotkey"] != hotkey:
                continue
            if any(i is mine for i in ignored):
                if sub["payload"] == payload:
                    return res(True, None, f"already committed at block {sub['block']}")
                if c.repo is not None and _submission_key(sub["payload"]) == _submission_key(payload):
                    return res(True, None, f"repo update of the submission committed at block {sub['block']}")
                return res(False, "PAY_REF_ALREADY_COMMITTED",
                           f"this hotkey already committed with payment {ref} at block {sub['block']}; a re-commit "
                           f"with the same payment is ignored and the first commit stays the submission")
        if late:
            return res(False, "DEADLINE_PASSED", f"block {block}: the commit deadline {deadline} has passed; "
                                                 f"only a repo update of a submission is still accepted")

        record = self.db.get_extrinsic(ref.block, ref.xt_index)
        if record is None and watched < ref.block <= fin:
            record = await self._classify_at(ref, r["target"])
        owner_now = await self.chain.hotkey_owner(hotkey)
        owner = await self._owner_at_pay(hotkey, ref.block, owner_now)
        pay = self.db.payment(ref.block, ref.xt_index)
        used_by = pay["used_by"] if pay else None
        if not used_by:  # an earlier submission of another hotkey in this round that would claim it
            for sub, _ in selected:
                if sub is mine or sub["hotkey"] == hotkey:
                    continue
                try:
                    other = codec.decode(sub["payload"] or "")
                except codec.CodecError:
                    continue
                if other.pay_ref != ref or other.round_id != r["round_id"]:
                    continue
                o_owner = await self._owner_at_pay(sub["hotkey"], ref.block, sub["owner_coldkey"])
                v = payments.verify(ref, record=record, owner_coldkey=o_owner, target=r["target"],
                                    fee_rao=int(r["fee_rao"]), window_start=int(r["window_start"]),
                                    commit_deadline=deadline, watched_to=max(watched, fin), used_by=None,
                                    claimant=f"{r['round_id']}:{sub['hotkey']}")
                if v.ok:
                    used_by = f"{r['round_id']}:{sub['hotkey']} (commit at block {sub['block']})"
                    break
        verdict = payments.verify(
            ref, record=record, owner_coldkey=owner, target=r["target"], fee_rao=int(r["fee_rao"]),
            window_start=int(r["window_start"]), commit_deadline=deadline, watched_to=max(watched, fin),
            used_by=used_by, claimant=f"{r['round_id']}:{hotkey}")
        if not verdict.ok:
            return res(False, verdict.reason, verdict.detail, retry=verdict.reason == payments.NOT_FINALIZED)
        return res(True, None, "payment verified against the commits so far")

    async def _classify_at(self, ref: codec.PayRef, target: str) -> Optional[payments.ExtrinsicRecord]:
        """Classify a finalized extrinsic the watcher has not recorded yet (precheck only)."""
        try:
            xs = await self.chain.block_extrinsics(ref.block)
        except StateUnavailable:
            return None
        x = next((x for x in xs if x.index == ref.xt_index), None)
        return payments.classify(ref.block, x, target) if x is not None else None

    async def _owner_at_pay(self, hotkey: str, pay_block: int, owner_at_commit: Optional[str]) -> Optional[str]:
        try:
            owner = await self.chain.hotkey_owner(hotkey, block=pay_block)
        except StateUnavailable:
            log.info("owner of %s at pay block %d pruned; using the owner recorded at commit", hotkey, pay_block)
            return owner_at_commit
        # Hotkey not yet created at the pay block (paid before registering): use the commit-time owner.
        return owner or owner_at_commit

    def _record(self, base: dict, status: str, reason: Optional[str], detail: str, write: bool = True) -> dict:
        row = {**base, "status": status, "reason": reason, "detail": detail}
        if write:
            self.db.upsert_commitment(row)
        return self._summary(row)

    @staticmethod
    def _summary(row: dict) -> dict:
        return {k: row[k] for k in ("hotkey", "block", "xt_index", "pay_ref", "status", "reason", "detail")}

    async def reverify(self, round_id: Optional[str], hotkey: str, actor: str = "cli", dry_run: bool = False, *,
                       wait: Optional[bool] = None) -> dict:
        """Verify one submission's payment again; in a bundle round, also fetch a rejected bundle again.

        Only while the round is verified and, in bundle rounds, before evaluate has gated the models."""
        r = self._round(round_id)
        if r["phase"] != rounds.VERIFIED:
            raise NotReady("WRONG_PHASE", f"reverify needs a verified round; {r['round_id']} is {r['phase']}")
        rid = r["round_id"]
        bundle = self._bundle_round(r)
        if bundle and any(e["status"] not in ("validated", "invalid") for e in self.db.evaluations(rid)):
            raise NotReady("WRONG_PHASE", f"round {rid} is being evaluated (its models are gated); "
                                          f"a submission can no longer be verified again")
        existing = self.db.commitment(rid, hotkey)
        if existing is None:
            raise NiomeError("SUBMISSION_NOT_FOUND", f"no submission from {hotkey} in {rid}", exit_code=2)
        row = self.db.one("SELECT * FROM chain_commitments WHERE block=? AND xt_index=?",
                          (existing["block"], existing["xt_index"]))
        if row is None:
            raise NiomeError("SUBMISSION_NOT_FOUND", "watcher record for the commit is missing", exit_code=1)
        _, watched = await self._readiness(r)
        note = next((recommit_note(sub, ign) for sub, ign in self._selected(r) if sub["hotkey"] == hotkey), "")
        if dry_run:
            # The submission's own claim (if any) must not count against it.
            res = await self._verify_one(r, row, watched, dry_claims=set(), note=note)
            if res["status"] == REJECTED and res["reason"] == payments.ALREADY_USED and existing["status"] != REJECTED:
                res = {**res, "status": ACCEPTED, "reason": None,
                       "detail": "payment verified (already claimed by it)" + note}
            return {"round_id": rid, "step": "reverify", "dry_run": True, **res}
        self.db.audit(actor, "submissions reverify", {"round_id": rid, "hotkey": hotkey})
        res = await self._verify_one(r, row, watched, note=note)
        b = self.db.bundle(rid, hotkey) if bundle else None
        if res["status"] == ACCEPTED and bundle and (b is None or b["status"] != "ok"):
            self.db.upsert_bundle({"round_id": rid, "hotkey": hotkey, "commit_hash": existing["commit_hash"],
                                   "status": "waiting", "reason": None, "attempts": 0, "first_attempt_at": None,
                                   "last_error": None})
            job = self.jobs.enqueue(rid, "fetch", hotkey=hotkey, max_attempts=3)
            if job["status"] in (DONE, FAILED):
                self.jobs.rerun(job["id"])
            await self._maybe_drain(rid, wait)
            res = {**self._summary(self.db.commitment(rid, hotkey)), "bundle": self.db.bundle(rid, hotkey)["status"]}
        return {"round_id": rid, "step": "reverify", **res}

    # ------------------------------------------------------------------ evaluate / score
    async def evaluate_round(self, round_id: Optional[str] = None, actor: str = "cli",
                             track: Optional[str] = None, hotkey: Optional[str] = None,
                             dry_run: bool = False, *, wait: Optional[bool] = None) -> dict:
        """Make the round seed and prepare each track's data (first call), gate the validated models (bundle
        rounds), then run every model that passed, per track once its baselines are done. `--track/--hotkey` runs just those (no phase change)."""
        r = self._round(round_id)
        if r["phase"] != rounds.VERIFIED:
            if rounds.reached(r["phase"], rounds.EVALUATED) or r["phase"] == rounds.CANCELLED:
                return self._noop(r, "evaluate")
            rounds.require_transition(r["round_id"], r["phase"], rounds.EVALUATED)
        self._check_adapter(r)
        rid = r["round_id"]
        tracks = self._check_track(r, track)
        bundle = self._bundle_round(r)
        accepted = [c["hotkey"] for c in self.db.commitments(rid, ACCEPTED)]
        hotkeys = [h for h in accepted if hotkey is None or h == hotkey]
        if dry_run:
            if bundle:
                todo = [(e["track"], e["hotkey"]) for e in self.db.evaluations(rid)
                        if e["status"] in ("validated", PENDING) and e["hotkey"] in hotkeys and e["track"] in tracks]
            else:
                todo = [(t, h) for t in tracks for h in hotkeys]
            return {"round_id": rid, "step": "evaluate", "phase": r["phase"], "changed": False, "dry_run": True,
                    "would_run": [{"track": t, "hotkey": h} for t, h in todo]}
        self._start_prepare(r)  # the seed, then each track's prepare job: evaluation starts here
        await self._maybe_drain(rid, wait)  # the prepares, and e.g. a reverify's re-fetch
        if bundle:
            self._check_jobs(rid, ("fetch", "validate"), "VERIFYING", "INTAKE_FAILED")
            await self._apply_gates(r, accepted)
        else:
            for t in tracks:
                for h in hotkeys:
                    if not self.db.evaluations(rid, hotkey=h, track=t):
                        self.db.upsert_evaluation({"round_id": rid, "track": t, "hotkey": h, "status": PENDING})
        self._check_jobs(rid, ("prepare",), "PREPARING", "PREPARE_FAILED")
        baselines = {t: self.jobs.enqueue(rid, "baseline", track=t)["id"] for t in tracks}
        await self._maybe_drain(rid, wait)  # the baselines first: a track's runs are queued once its baseline is done
        waiting = []
        for t in tracks:
            base = self.jobs.get(baselines[t])
            if base["status"] == FAILED:
                raise NotReady("BASELINE_FAILED", f"round {rid}: the {t} baselines failed (job {base['id']})",
                               hint="see `niome owner eval show JOB`; fix the cause, then `niome owner round "
                                    "prepare` or `niome owner eval retry JOB`", details={"job": base["id"]})
            if base["status"] != DONE:
                waiting.append(t)
                continue
            for e in self.db.evaluations(rid, track=t):
                if e["status"] == PENDING and e["hotkey"] in hotkeys:
                    self.jobs.enqueue(rid, "run", track=t, hotkey=e["hotkey"])
        await self._maybe_drain(rid, wait)
        ran = [{"track": e["track"], "hotkey": e["hotkey"]} for e in self.db.evaluations(rid)
               if e["status"] == "ran" and e["track"] in tracks and e["hotkey"] in hotkeys]
        if track or hotkey:  # partial run (`owner eval run --track/--hotkey`): no phase change
            return {"round_id": rid, "step": "evaluate", "phase": r["phase"], "changed": bool(ran), "ran": ran,
                    "jobs": self.jobs.counts(rid)}
        if waiting:
            raise NotReady("BASELINE_RUNNING", f"round {rid}: the baselines of {waiting} are still running",
                           details={"tracks": waiting, "jobs": self.jobs.counts(rid)})
        self._check_jobs(rid, ("run",), "EVALUATING", "RUN_FAILED")
        block = await self.chain.block()

        def mark() -> None:
            for h in accepted:
                self.db.x("UPDATE commitments SET status=? WHERE round_id=? AND hotkey=?", (EVALUATED, rid, h))

        self._transition(r, rounds.EVALUATED, actor, block, {"runs": len(ran)}, ops=mark)
        return {"round_id": rid, "step": "evaluate", "phase": rounds.EVALUATED, "changed": True, "ran": ran}

    def _start_prepare(self, r: dict) -> None:
        """Make the round seed (bundle rounds; its hash goes into the contract), then queue each unprepared
        track's prepare job. The seed exists only from here on: never while miners can commit."""
        rid = r["round_id"]
        if self.db.round_secrets(rid) is not None:
            digest = self.secrets.create_seed(rid)
            with self.db.tx():
                contract = json.loads(self.db.round(rid)["contract_json"])
                if contract.get("seed_sha256") != digest:
                    contract["seed_sha256"] = digest
                    self.db.update_round(rid, contract_json=json.dumps(contract, sort_keys=True))
        for t, v in self._contract(self._round(rid))["tracks"].items():
            if not v.get("prepared"):
                self.jobs.enqueue(rid, "prepare", track=t)

    async def _apply_gates(self, r: dict, accepted: list[str]) -> None:
        """Decide every still undecided (validated) model of the round: the duplicate gates and the cap.

        Runs once over all of them in chain order, so a later copy loses to the earlier original. DB
        reads and writes stay on the event loop; loading sketches and comparing runs in a thread."""
        rid = r["round_id"]
        order = {h: i for i, h in enumerate(accepted)}  # commitments() is in chain order
        rows = sorted((e for e in self.db.evaluations(rid) if e["status"] == "validated" and e["hotkey"] in order),
                      key=lambda e: (order[e["hotkey"]], e["track"]))
        if not rows:
            return
        details = {(e["hotkey"], e["track"]): json.loads(e["details_json"]) for e in rows}
        priors = {t: self.db.prior_fingerprints(t, rid) for t in self._tracks(r)}
        eps, cap = float(self.cfg.get("task.near_copy_eps")), int(self.cfg.get("rounds.max_evaluated"))

        def decide() -> list[gates.Decision]:
            cands = [gates.Candidate(hotkey=h, track=t, fingerprint=d["fingerprint"],
                                     stock_distance=math.inf if d["stock_distance"] is None else d["stock_distance"],
                                     sketch=gates.cached_sketch(d["sketch_path"]))
                     for (h, t), d in details.items()]
            prior = {t: [gates.Prior(round_id=p["round_id"], hotkey=p["hotkey"], fingerprint=p["fingerprint"],
                                     sketch=gates.cached_sketch(p["sketch_path"])) for p in ps]
                     for t, ps in priors.items()}
            return gates.apply_gates(cands, prior, round_id=rid, eps=eps, max_evaluated=cap)

        decisions = await asyncio.to_thread(decide)
        with self.db.tx():
            for d in decisions:
                det = details[(d.hotkey, d.track)]
                self.db.upsert_evaluation({"round_id": rid, "track": d.track, "hotkey": d.hotkey,
                                           "status": PENDING if d.gate is None else REJECTED, "gate": d.gate,
                                           "details_json": json.dumps({**det, **d.details})})
                if d.gate is None:  # later rounds compare against the models that were evaluated
                    self.db.put_fingerprint({"round_id": rid, "track": d.track, "hotkey": d.hotkey,
                                             "fingerprint": det["fingerprint"], "sketch_path": det["sketch_path"]})
        log.info("round %s: gated %d model(s), %d rejected", rid, len(decisions),
                 sum(1 for d in decisions if d.gate is not None))

    async def score_round(self, round_id: Optional[str] = None, actor: str = "cli", dry_run: bool = False,
                          track: Optional[str] = None) -> dict:
        r = self._round(round_id)
        if r["phase"] != rounds.EVALUATED:
            if rounds.reached(r["phase"], rounds.SCORED) or r["phase"] == rounds.CANCELLED:
                return self._noop(r, "score")
            rounds.require_transition(r["round_id"], r["phase"], rounds.SCORED)
        round_id = r["round_id"]
        self._check_adapter(r)
        track_shares = self._tracks(r)
        tracks = self._check_track(r, track)
        evaluated = {c["hotkey"]: c for c in self.db.commitments(round_id) if c["status"] in (EVALUATED, SCORED)}
        decisions = []
        rows: list[dict] = []  # evaluation rows, written with the phase change
        stock: dict[str, float] = {}  # track -> stock DeepVariant final (the reward reference)
        finals: dict[str, dict[str, float]] = {hk: {} for hk in evaluated}
        gates: dict[str, dict[str, Optional[str]]] = {hk: {} for hk in evaluated}
        for t in tracks:
            prepared = self._prepared(r, t)
            ran = {e["hotkey"] for e in self.db.evaluations(round_id, track=t) if e["status"] in ("ran", "scored")}
            baselines = self.adapter.baselines(t)
            names = baselines + sorted(h for h in evaluated if h in ran)
            scored = await asyncio.to_thread(self.adapter.score, prepared, t, names, dry_run=dry_run)
            results = {res.name: res for res in scored}
            if baselines and baselines[0] in results:
                stock[t] = float(results[baselines[0]].final)
            listing = []
            for hk in sorted(evaluated):
                res = results.get(hk)
                if res is None:
                    if hk in ran:
                        rows.append({"round_id": round_id, "track": t, "hotkey": hk, "status": "not_submitted"})
                    continue
                rows.append({
                    "round_id": round_id, "track": t, "hotkey": hk, "status": "scored", "final": res.final,
                    "ci_low": res.ci95[0], "ci_high": res.ci95[1], "gate": res.gate,
                    "reward_over_baseline": res.reward_over_baseline, "details_json": json.dumps(res.details)})
                finals[hk][t] = res.final
                gates[hk][t] = res.gate
                listing.append({"hotkey": hk, "final": res.final, "gate": res.gate})
            decisions.append({"track": t, "stock_final": stock.get(t), "contenders": listing,
                              "baselines": {b: results[b].to_dict() for b in baselines if b in results}})
        if track is not None:  # partial: store this track's results only; no king, vector or phase change
            if not dry_run and rows:
                with self.db.tx():
                    for row in rows:
                        self.db.upsert_evaluation(row)
            return {"round_id": round_id, "step": "score", "phase": r["phase"], "changed": bool(rows) and not dry_run,
                    "dry_run": dry_run, "track": track, "decisions": decisions}
        contenders = []
        for hk, c in sorted(evaluated.items()):
            if is_eligible(gates[hk], finals[hk], stock, track_shares):
                contenders.append(Contender(hotkey=hk, final=total_score(finals[hk], track_shares),
                                            commit_block=c["block"], commit_xt=c["xt_index"],
                                            finals=dict(finals[hk]), round_id=round_id))
        d = decide_king(contenders, self.db.champions().get(KING), round_id=round_id, round_seq=int(r["seq"]),
                        mu=float(self.cfg.get("weights.mu")))
        king = d.winner
        decisions.append({**d.to_dict(), "stock_total": total_score(stock, track_shares) if stock else None,
                          "track_shares": dict(track_shares)})
        vec = king_shares(king, self.cfg.owner_hotkey)
        if dry_run:
            return {"round_id": round_id, "step": "score", "phase": r["phase"], "changed": False, "dry_run": True,
                    "shares": vec, "decisions": decisions}
        block = await self.chain.block()

        def commit_scores() -> None:
            for row in rows:
                self.db.upsert_evaluation(row)
            self.db.set_champion(KING, king)
            self.db.put_policy_vector(round_id, int(r["seq"]), vec, decisions, block)
            for hk in evaluated:
                self.db.x("UPDATE commitments SET status=? WHERE round_id=? AND hotkey=?", (SCORED, round_id, hk))

        self._transition(r, rounds.SCORED, actor, block, {"shares": vec}, ops=commit_scores)
        return {"round_id": round_id, "step": "score", "phase": rounds.SCORED, "changed": True,
                "shares": vec, "decisions": decisions}

    async def close_round(self, round_id: Optional[str] = None, actor: str = "cli") -> dict:
        r = self._round(round_id)
        if r["phase"] in rounds.TERMINAL:
            return self._noop(r, "close")
        rounds.require_transition(r["round_id"], r["phase"], rounds.CLOSED)
        block = await self.chain.block()
        self._transition(r, rounds.CLOSED, actor, block, None, close_block=block)
        return {"round_id": r["round_id"], "step": "close", "phase": rounds.CLOSED, "changed": True,
                "close_block": block}

    async def publish_round(self, round_id: Optional[str] = None, actor: str = "cli") -> dict:
        """Publish a closed round's seed, constants (and destroy its round key)."""
        r = self._round(round_id)
        self._check_adapter(r)
        out = publish.publish_round(self.db, self.cfg, self.adapter, self.secrets, r, block=await self.chain.block())
        if out["changed"]:
            self.db.audit(actor, "publish", {"round_id": r["round_id"]})
        return {"step": "publish", **out}

    # ------------------------------------------------------------------ auto-advance
    async def advance(self, actor: str = "auto") -> list[dict]:
        """Drive the current round as far as the chain and the jobs allow (used by `serve all`)."""
        done: list[dict] = []
        r = self.db.current_round()
        if r is not None:
            done += await self._drive(r["round_id"], actor)
            r = self.db.round(r["round_id"])
        if self.cfg.get("rounds.auto_create") and (r is None or r["phase"] in rounds.TERMINAL):
            created = await self.create_round(actor)
            done.append(created)
            done += await self._drive(created["round_id"], actor)
        return done

    async def _drive(self, round_id: str, actor: str) -> list[dict]:
        done: list[dict] = []
        steps = [(rounds.CREATED, self.open_round), (rounds.OPEN, self.verify_round),
                 (rounds.VERIFIED, self.evaluate_round), (rounds.EVALUATED, self.score_round),
                 (rounds.SCORED, self.close_round), (rounds.CLOSED, self.publish_round)]
        for phase, fn in steps:
            r = self.db.round(round_id)
            if r["phase"] != phase:
                continue
            if phase == rounds.CLOSED and (not self.cfg.get("rounds.auto_publish")
                                           or (r["published_at"] and not self._key_pending(round_id))):
                continue
            try:
                done.append(await fn(round_id, actor))
            except NotReady:
                break
        return done

    def _key_pending(self, round_id: str) -> bool:
        """The round's private key is still on disk though it should be destroyed after publication."""
        s = self.db.round_secrets(round_id)
        return bool(s and s["key_destroyed_at"] is None and self.cfg.get("rounds.destroy_keys_after_publish"))

    # ------------------------------------------------------------------ queries
    def round_view(self, round_id: Optional[str] = None, *, block: Optional[int] = None) -> dict:
        r = self._round(round_id)
        contract = self._contract(r)
        counts = {row["status"]: row["n"] for row in self.db.q(
            "SELECT status, COUNT(*) AS n FROM commitments WHERE round_id=? GROUP BY status", (r["round_id"],))}
        if not counts and r["phase"] == rounds.OPEN:
            # Not verified yet: count what the watcher saw in the commit window (as submissions() lists it).
            pending = len(self._selected(r))
            if pending:
                counts = {PENDING: pending}
        view = {"round_id": r["round_id"], "seq": r["seq"], "phase": r["phase"],
                "adapter": r["adapter"], "adapter_version": r["adapter_version"],
                "created_block": r["created_block"], "window_start": r["window_start"],
                "open_block": r["open_block"], "commit_deadline": r["commit_deadline"],
                "close_block": r["close_block"], "fee_rao": r["fee_rao"], "fee_tao": rao_to_tao_str(r["fee_rao"]),
                "target": r["target"], "submissions": counts, "contract": contract,
                "extensions": contract.get("extensions", []), "published_at": r["published_at"]}
        if block is not None:
            view["block"] = block
            view["commit_phase"] = rounds.commit_phase(r["phase"], r["open_block"], r["commit_deadline"], block)
        pv = self.db.policy_vector(r["round_id"])
        if pv:
            view["shares"] = json.loads(pv["shares_json"])
        return view

    def round_list(self, limit: int = 50) -> list[dict]:
        return [{"round_id": r["round_id"], "seq": r["seq"], "phase": r["phase"], "open_block": r["open_block"],
                 "commit_deadline": r["commit_deadline"], "close_block": r["close_block"],
                 "fee_tao": rao_to_tao_str(r["fee_rao"])} for r in self.db.rounds(limit)]

    def submission_view(self, round_id: Optional[str], hotkey: str) -> dict:
        r = self._round(round_id)
        row = self.db.commitment(r["round_id"], hotkey)
        out: dict[str, Any] = {"round_id": r["round_id"], "hotkey": hotkey, "round_phase": r["phase"]}
        if row is None:
            # Not verified yet: show what the watcher saw in the commit window.
            seen = [(c, ign) for c, ign in self._selected(r) if c["hotkey"] == hotkey]
            if seen:
                c, ignored = seen[0]
                out.update(status=PENDING, block=c["block"], xt_index=c["xt_index"], payload=c["payload"],
                           reason=None,
                           detail="committed; verification runs after the commit deadline" + recommit_note(c, ignored))
            else:
                out.update(status="none", reason=None, detail="no commitment seen in this round")
            out["evaluations"] = []
            return out
        out.update({k: row[k] for k in ("status", "reason", "detail", "block", "xt_index", "commit_hash",
                                         "pay_ref", "payload")})
        b = self.db.bundle(r["round_id"], hotkey)
        if b is not None:
            out["bundle"] = {k: b[k] for k in ("status", "reason", "attempts", "last_error", "size_bytes",
                                               "fetched_at", "repo", "source")}
        evs = []
        for e in self.db.evaluations(r["round_id"], hotkey=hotkey):
            evs.append({"track": e["track"], "status": e["status"], "final": e["final"],
                        "ci95": [e["ci_low"], e["ci_high"]] if e["ci_low"] is not None else None,
                        "gate": e["gate"], "reward_over_baseline": e["reward_over_baseline"]})
        out["evaluations"] = evs
        king = self.db.champions().get(KING)
        out["is_king"] = king is not None and king.hotkey == hotkey
        return out

    def submissions(self, round_id: Optional[str]) -> dict:
        r = self._round(round_id)
        rows = self.db.commitments(r["round_id"])
        if not rows and r["open_block"] is not None and r["phase"] == rounds.OPEN:
            rows = [{"hotkey": c["hotkey"], "block": c["block"], "xt_index": c["xt_index"], "status": PENDING,
                     "reason": None, "pay_ref": None, "commit_hash": None}
                    for c, _ in self._selected(r)]
        return {"round_id": r["round_id"], "phase": r["phase"],
                "submissions": [{k: row.get(k) for k in ("hotkey", "block", "xt_index", "status", "reason",
                                                          "pay_ref", "commit_hash")} for row in rows]}

    def jobs_view(self, round_id: Optional[str] = None, *, kind: Optional[str] = None,
                  status: Optional[str] = None) -> dict:
        r = self._round(round_id)
        return {"round_id": r["round_id"], "counts": self.jobs.counts(r["round_id"]),
                "jobs": self.jobs.list(r["round_id"], kind=kind, status=status)}

    def job_view(self, job_id: int) -> dict:
        job = self.jobs.get(job_id)
        if job is None:
            raise NiomeError("JOB_NOT_FOUND", f"no job {job_id}", exit_code=2)
        return job

    def retry_job(self, job_id: int, actor: str = "cli") -> dict:
        job = self.jobs.retry(job_id)
        self.db.audit(actor, "eval retry", {"job": job_id})
        return job

    def keys_view(self, round_id: Optional[str] = None) -> dict:
        """The public part of a round's secrets: its encryption key, the key's signature, the seed's hash."""
        r = self._round(round_id)
        s = self.db.round_secrets(r["round_id"])
        if s is None:
            raise NiomeError("KEYS_NOT_FOUND", f"round {r['round_id']} has no round key (it takes no bundles)",
                             exit_code=2)
        return {"round_id": r["round_id"], "pubkey": s["enc_pubkey"], "signature": s["signature"],
                "signer": s["signer"], "seed_sha256": s["seed_sha256"], "key_destroyed_at": s["key_destroyed_at"]}

    def payments_view(self, *, coldkey: Optional[str] = None, unused: bool = False,
                      round_id: Optional[str] = None) -> dict:
        start = end = None
        if round_id:
            r = self._round(round_id)
            start = int(r["window_start"])
            end = int(r["commit_deadline"]) if r["commit_deadline"] is not None else None
        rows = self.db.payments(coldkey=coldkey, unused=unused, start=start, end=end)
        # Hotkeys whose commitments (seen by the watcher) point at each payment, so a
        # miner with several hotkeys under one coldkey does not reuse a claimed ref.
        refs: dict[str, list[str]] = {}
        if rows:
            lo = min(p["block"] for p in rows)
            for c in self.db.q("SELECT hotkey, payload FROM chain_commitments WHERE netuid=? AND success=1 "
                               "AND block>=?", (self.netuid, lo)):
                try:
                    ref = str(codec.decode(c["payload"] or "").pay_ref)
                except codec.CodecError:
                    continue
                refs.setdefault(ref, [])
                if c["hotkey"] not in refs[ref]:
                    refs[ref].append(c["hotkey"])
        return {"payments": [{"ref": f"{p['block']}-{p['xt_index']}", "block": p["block"],
                              "xt_index": p["xt_index"], "from_coldkey": p["from_coldkey"],
                              "amount_rao": p["amount"], "amount_tao": rao_to_tao_str(p["amount"]),
                              "used_by": p["used_by"],
                              "referenced_by": sorted(refs.get(f"{p['block']}-{p['xt_index']}", []))}
                             for p in rows],
                "watched_to": self.db.watched_to()}

    def payment_view(self, ref_text: str) -> dict:
        try:
            ref = codec.PayRef.parse(ref_text)
        except codec.CodecError as e:
            raise Rejected("BAD_REF", str(e), exit_code=2) from None
        rec = self.db.get_extrinsic(ref.block, ref.xt_index)
        pay = self.db.payment(ref.block, ref.xt_index)
        if rec is None and pay is None:
            raise NiomeError("PAYMENT_NOT_FOUND", f"no recorded extrinsic at {ref}", exit_code=4,
                             details={"watched_to": self.db.watched_to()})
        return {"ref": str(ref), "extrinsic": rec.to_dict() if rec else None,
                "payment": {"from_coldkey": pay["from_coldkey"], "amount_rao": pay["amount"],
                            "amount_tao": rao_to_tao_str(pay["amount"]), "used_by": pay["used_by"]} if pay else None,
                "qualifies": bool(rec and rec.qualifies)}
