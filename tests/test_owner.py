"""Owner side: chain watcher, round service (phases, idempotency, auto-advance,
crash safety) and the public owner API.

Everything runs on the in-memory FakeChain from `conftest.world`.
"""

from __future__ import annotations

import json

import httpx
import pytest

from niome_subnet.core import codec
from niome_subnet.core.chain import Event
from niome_subnet.core.codec import PayRef
from niome_subnet.errors import EXIT_NOT_READY, NiomeError, NotReady
from niome_subnet.owner.api import SIGNATURE_HEADER, SIGNER_HEADER, create_app
from niome_subnet.owner.db import Db
from niome_subnet.owner.service import OwnerService
from niome_subnet.owner.watcher import Watcher
from niome_subnet.tasks.mock import MockAdapter

from .conftest import NETUID, TAO
from .fakechain import fake_ss58

HASH = "ab" * 32
OTHER_NETUID = NETUID + 1


# --------------------------------------------------------------------------- helpers
async def pay(w, wallet, amount: int = TAO, dest: str | None = None) -> PayRef:
    res = await w.chain.transfer(wallet, dest or w.cfg().target, amount, max_spend_rao=amount)
    assert res.ok, res
    return PayRef(res.block, res.xt_index)


async def commit(w, wallet, round_id: str, ref: PayRef, netuid: int = NETUID, commit_hash: str = HASH):
    res = await w.chain.commit(wallet, netuid, codec.encode(round_id, commit_hash, ref))
    assert res.ok, res
    return res


def info_for(payload: str) -> dict:
    return {"fields": [{f"Raw{len(payload)}": "0x" + payload.encode().hex()}]}


def count(db: Db, table: str, where: str = "1=1", params=()) -> int:
    return db.one(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}", params)["n"]


async def open_round(w, svc):
    await svc.create_round("test")
    return await svc.open_round(None, "test")


async def past_deadline(w):
    w.chain.advance(25)
    await w.watcher().tick()


async def scored_round(w, svc) -> dict:
    """One round with miner A paying, committing, being verified, evaluated and scored."""
    A = w.miners["A"]
    w.set_scores({"*": {w.hk(A): {"short_read": 0.9, "long_read": 0.8}}})
    opened = await open_round(w, svc)
    ref = await pay(w, A)
    await commit(w, A, opened["round_id"], ref)
    await past_deadline(w)
    await svc.verify_round(None, "test")
    await svc.evaluate_round(None, "test")
    await svc.score_round(None, "test")
    return {"round_id": opened["round_id"], "ref": ref, "opened": opened}


class FailingAdapter(MockAdapter):
    """Mock adapter whose `score` blows up on one track."""

    def __init__(self, fail_track: str, **kw):
        super().__init__(**kw)
        self.fail_track = fail_track

    def score(self, prepared, track, names, dry_run=False):
        if track == self.fail_track:
            raise RuntimeError(f"scorer crashed on {track}")
        return super().score(prepared, track, names, dry_run=dry_run)


def client_for(app, ip: str = "127.0.0.1") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(ip, 1234)), base_url="http://owner.test")


def make_app(w, **overrides):
    cfg = w.cfg(**overrides)
    return create_app(w.db, cfg, OwnerService(w.db, w.chain, cfg), block_source=w.chain.block)


# =========================================================================== watcher
async def test_watcher_cursor_persists_and_resumes(world):
    w = world
    A = w.miners["A"]
    w.chain.advance(3)
    s1 = await w.watcher().tick()
    head = w.chain.head
    assert (s1["from"], s1["to"]) == (1, head)
    assert w.db.watched_to() == head

    ref = await pay(w, A)
    # A fresh watcher (process restart) resumes after the cursor; start_block is ignored.
    s2 = await w.watcher().tick()
    assert s2["from"] == head + 1 and s2["to"] == ref.block
    assert s2["payments"] == 1
    # The cursor is in the DB file, visible to another connection.
    other = Db(w.cfg().owner_db_path)
    try:
        assert other.watched_to() == ref.block
    finally:
        other.close()

    # Nothing new: a tick processes no block and records nothing twice.
    s3 = await w.watcher().tick()
    assert s3["to"] == s3["from"] - 1 == ref.block
    assert count(w.db, "payments") == 1
    assert count(w.db, "extrinsics") == 1


async def test_watcher_without_start_block_begins_at_finalized_head(world):
    w = world
    A = w.miners["A"]
    old = await pay(w, A)
    w.chain.advance(2)
    cfg = w.cfg()
    wt = Watcher(w.db, w.chain, netuid=cfg.netuid, target=cfg.target)
    s = await wt.tick()
    assert s["from"] == w.chain.head == s["to"]
    assert w.db.payment(old.block, old.xt_index) is None


async def test_watcher_max_blocks_per_tick(world):
    w = world
    w.chain.advance(12)
    cfg = w.cfg()
    wt = Watcher(w.db, w.chain, netuid=cfg.netuid, target=cfg.target, start_block=1, max_blocks_per_tick=5)
    s = await wt.tick()
    assert (s["from"], s["to"]) == (1, 5)
    s = await wt.tick()
    assert (s["from"], s["to"]) == (6, 10)


async def test_watcher_only_processes_finalized_blocks(world):
    w = world
    A = w.miners["A"]
    w.chain.advance(10)
    w.chain.finality_lag = 3
    ref = await pay(w, A)
    s = await w.watcher().tick()
    assert s["to"] == w.chain.head - 3 < ref.block
    assert w.db.watched_to() == w.chain.head - 3
    assert w.db.payment(ref.block, ref.xt_index) is None
    assert w.db.get_extrinsic(ref.block, ref.xt_index) is None

    w.chain.advance(3)
    s = await w.watcher().tick()
    assert s["payments"] == 1
    p = w.db.payment(ref.block, ref.xt_index)
    assert p["from_coldkey"] == w.ck(A) and p["amount"] == TAO and p["used_by"] is None


async def test_watcher_records_commitments_with_owner_at_block(world):
    w = world
    A = w.miners["A"]
    ref = await pay(w, A)
    r1 = await commit(w, A, "r0001", ref)
    new_ck = fake_ss58("cold:new-owner")
    w.chain.set_owner(w.hk(A), new_ck)
    r2 = await commit(w, A, "r0001", ref, commit_hash="cd" * 32)
    s = await w.watcher().tick()
    assert s["commitments"] == 2
    rows = w.db.q("SELECT * FROM chain_commitments ORDER BY block")
    assert [(r["block"], r["xt_index"]) for r in rows] == [(r1.block, r1.xt_index), (r2.block, r2.xt_index)]
    assert rows[0]["hotkey"] == w.hk(A) and rows[0]["netuid"] == NETUID and rows[0]["success"] == 1
    assert rows[0]["payload"] == codec.encode("r0001", HASH, ref)
    assert rows[0]["owner_coldkey"] == w.ck(A)
    assert rows[1]["owner_coldkey"] == new_ck
    # Full history is kept although the chain only stores the latest commitment.
    assert (await w.chain.commitments(NETUID))[w.hk(A)][0] == r2.block


async def test_watcher_ignores_commitments_on_other_netuids(world):
    w = world
    A = w.miners["A"]
    w.chain.create_subnet(OTHER_NETUID, w.chain.wallet("other_owner"))
    w.chain.register(OTHER_NETUID, A)
    ref = await pay(w, A)
    await commit(w, A, "r0001", ref, netuid=OTHER_NETUID)
    s = await w.watcher().tick()
    assert s["commitments"] == 0
    assert count(w.db, "chain_commitments") == 0


async def test_watcher_failed_commitment_recorded_but_not_counted(world):
    w = world
    svc = w.service()
    A = w.miners["A"]
    opened = await open_round(w, svc)
    rid = opened["round_id"]
    ref = await pay(w, A)
    good = await commit(w, A, rid, ref)
    # A later set_commitment that failed on chain, carrying another payload.
    bad_payload = codec.encode(rid, "cd" * 32, ref)
    fb, fx = w.chain.add_extrinsic(w.hk(A), "Commitments", "set_commitment",
                                   {"netuid": NETUID, "info": info_for(bad_payload)}, [], success=False)
    await past_deadline(w)
    row = w.db.one("SELECT * FROM chain_commitments WHERE block=? AND xt_index=?", (fb, fx))
    assert row is not None and row["success"] == 0 and row["payload"] == bad_payload

    seen = w.db.window_commitments(NETUID, opened["open_block"], opened["commit_deadline"])
    assert [(r["block"], r["xt_index"]) for r in seen] == [(good.block, good.xt_index)]
    v = await svc.verify_round(None, "test")
    assert len(v["submissions"]) == 1
    sub = v["submissions"][0]
    assert sub["status"] == "accepted" and sub["block"] == good.block
    assert w.db.commitment(rid, w.hk(A))["commit_hash"] == HASH


async def test_watcher_ignores_transfers_to_other_addresses(world):
    w = world
    A = w.miners["A"]
    elsewhere = fake_ss58("someone-else")
    await pay(w, A, dest=elsewhere)
    await pay(w, A, dest=w.ck(w.miners["B"]))
    s = await w.watcher().tick()
    assert s["payments"] == 0
    assert count(w.db, "extrinsics") == 0 and count(w.db, "payments") == 0


async def test_watcher_records_non_qualifying_target_extrinsics_without_payment(world):
    w = world
    ck = w.ck(w.miners["A"])
    target = w.cfg().target
    fb, fx = w.chain.add_extrinsic(ck, "Balances", "transfer_keep_alive", {"dest": target, "value": TAO}, [],
                                   success=False)
    bb, bx = w.chain.add_extrinsic(ck, "Utility", "batch", {"calls": []},
                                   [Event("Balances", "Transfer", {"from": ck, "to": target, "amount": TAO})])
    s = await w.watcher().tick()
    assert s["payments"] == 0
    failed = w.db.get_extrinsic(fb, fx)
    assert failed is not None and failed.success is False and not failed.qualifies
    batch = w.db.get_extrinsic(bb, bx)
    assert batch is not None and batch.module == "Utility" and batch.amount_rao == TAO and not batch.qualifies
    assert count(w.db, "payments") == 0


async def test_watcher_records_pruned_blocks_as_gaps_and_moves_on(world):
    w = world
    A = w.miners["A"]
    w.chain.prune_depth = 5
    lost = await pay(w, A)  # block 2: will be pruned before the first tick
    w.chain.advance(20)
    kept = await pay(w, A)
    head = w.chain.head
    s = await w.watcher().tick()
    oldest = head - 5
    assert s["gaps"] == oldest - 1  # blocks 1 .. oldest-1 are gone
    assert s["to"] == head and w.db.watched_to() == head
    gaps = [r["block"] for r in w.db.q("SELECT block FROM watcher_gaps ORDER BY block")]
    assert gaps == list(range(1, oldest))
    assert all(r["reason"] for r in w.db.q("SELECT reason FROM watcher_gaps"))
    assert w.db.payment(lost.block, lost.xt_index) is None
    assert w.db.payment(kept.block, kept.xt_index) is not None
    assert s["payments"] == 1


# =========================================================================== service: phases
async def test_verify_before_open_is_not_ready(world):
    svc = world.service()
    await svc.create_round("test")
    with pytest.raises(NotReady) as ei:
        await svc.verify_round(None, "test")
    assert ei.value.exit_code == EXIT_NOT_READY == 3
    assert ei.value.code == "WRONG_PHASE"
    assert world.db.current_round()["phase"] == "created"


async def test_later_steps_before_their_phase_are_not_ready(world):
    w = world
    svc = w.service()
    await open_round(w, svc)
    for step in (svc.evaluate_round, svc.score_round, svc.close_round):
        with pytest.raises(NotReady) as ei:
            await step(None, "test")
        assert ei.value.exit_code == 3 and ei.value.code == "WRONG_PHASE"
    await past_deadline(w)
    await svc.verify_round(None, "test")
    with pytest.raises(NotReady) as ei:
        await svc.score_round(None, "test")
    assert ei.value.exit_code == 3
    assert w.db.current_round()["phase"] == "verified"
    # Only the legal transitions were logged.
    rid = w.db.current_round()["round_id"]
    assert [t["to_phase"] for t in w.db.transitions(rid)] == ["created", "open", "verified"]


async def test_verify_waits_for_finalized_and_watched_deadline(world):
    w = world
    svc = w.service()
    opened = await open_round(w, svc)
    # Before the deadline.
    with pytest.raises(NotReady) as ei:
        await svc.verify_round(None, "test")
    assert ei.value.code == "WAITING_FOR_FINALIZATION" and ei.value.exit_code == 3
    # Head past the deadline but the deadline block not yet finalized.
    w.chain.finality_lag = 10
    w.chain.advance(25)
    await w.watcher().tick()
    assert await w.chain.finalized_block() < opened["commit_deadline"]
    with pytest.raises(NotReady):
        await svc.verify_round(None, "test")
    # Finalized, but the watcher has not caught up.
    w.chain.finality_lag = 0
    with pytest.raises(NotReady) as ei:
        await svc.verify_round(None, "test")
    assert ei.value.details["watched_to"] < opened["commit_deadline"]
    await w.watcher().tick()
    v = await svc.verify_round(None, "test")
    assert v["changed"] and v["phase"] == "verified"


async def test_unknown_round_is_not_found(world):
    svc = world.service()
    with pytest.raises(NiomeError) as ei:
        await svc.open_round("r0099", "test")
    assert ei.value.code == "ROUND_NOT_FOUND" and ei.value.exit_code == 2


async def test_create_round_refused_while_active(world):
    w = world
    svc = w.service()
    await svc.create_round("test")
    for _ in range(2):
        with pytest.raises(NotReady) as ei:
            await svc.create_round("test")
        assert ei.value.code == "ROUND_ACTIVE" and ei.value.exit_code == 3
        await svc.open_round(None, "test")
    assert count(w.db, "rounds") == 1


async def test_window_start_is_previous_close_block(world):
    w = world
    svc = w.service()
    A, B = w.miners["A"], w.miners["B"]
    first = await svc.create_round("test")
    assert first["contract"]["window_start"] == w.chain.head
    await svc.open_round(None, "test")
    await past_deadline(w)
    await svc.verify_round(None, "test")
    # A pays during round 1 but does not use the payment there.
    early = await pay(w, A)
    w.chain.advance(1)  # the close lands after the payment block
    await svc.evaluate_round(None, "test")
    await svc.score_round(None, "test")
    closed = await svc.close_round(None, "test")
    w.chain.advance(2)
    late = await pay(w, B)

    second = await svc.create_round("test")
    assert second["round_id"] == "r0002"
    assert second["contract"]["window_start"] == closed["close_block"]
    assert w.db.round("r0002")["window_start"] == closed["close_block"]
    # Behaviour: a payment made before the previous close is outside the window.
    await svc.open_round(None, "test")
    await commit(w, A, "r0002", early)
    await commit(w, B, "r0002", late)
    await past_deadline(w)
    v = await svc.verify_round(None, "test")
    by = {s["hotkey"]: s for s in v["submissions"]}
    assert by[w.hk(A)]["reason"] == "PAYMENT_OUTSIDE_WINDOW"
    assert by[w.hk(B)]["status"] == "accepted"


async def test_window_start_after_cancel_keeps_cancelled_window(world):
    w = world
    svc = w.service()
    first = await svc.create_round("test")
    w.chain.advance(4)
    await svc.cancel_round(None, "test", reason="x")
    second = await svc.create_round("test")
    assert second["contract"]["window_start"] == first["contract"]["window_start"]


# =========================================================================== service: idempotency
async def test_each_step_twice_is_a_noop(world):
    w = world
    svc = w.service()
    A = w.miners["A"]
    w.set_scores({"*": {w.hk(A): {"short_read": 0.9, "long_read": 0.8}}})
    await svc.create_round("test")
    o1 = await svc.open_round(None, "test")
    w.chain.advance(1)
    o2 = await svc.open_round(None, "test")
    assert o1["changed"] and not o2["changed"]
    rid = o1["round_id"]
    assert w.db.round(rid)["open_block"] == o1["open_block"]

    ref = await pay(w, A)
    await commit(w, A, rid, ref)
    await past_deadline(w)

    v1 = await svc.verify_round(None, "test")
    v2 = await svc.verify_round(None, "test")
    assert v1["changed"] and not v2["changed"] and v2["phase"] == "verified"
    assert count(w.db, "commitments") == 1
    assert w.db.payment(ref.block, ref.xt_index)["used_by"] == f"{rid}:{w.hk(A)}"

    e1 = await svc.evaluate_round(None, "test")
    evals_after = w.db.q("SELECT * FROM evaluations ORDER BY track, hotkey")
    e2 = await svc.evaluate_round(None, "test")
    assert e1["changed"] and not e2["changed"]
    assert w.db.q("SELECT * FROM evaluations ORDER BY track, hotkey") == evals_after

    s1 = await svc.score_round(None, "test")
    pv = w.db.policy_vector(rid)
    evals_scored = w.db.q("SELECT * FROM evaluations ORDER BY track, hotkey")
    s2 = await svc.score_round(None, "test")
    assert s1["changed"] and not s2["changed"]
    assert count(w.db, "policy_vectors") == 1
    assert w.db.policy_vector(rid) == pv
    assert w.db.q("SELECT * FROM evaluations ORDER BY track, hotkey") == evals_scored

    c1 = await svc.close_round(None, "test")
    w.chain.advance(3)
    c2 = await svc.close_round(None, "test")
    assert c1["changed"] and not c2["changed"]
    assert w.db.round(rid)["close_block"] == c1["close_block"]

    # Earlier steps on a closed round are also no-ops.
    for step in (svc.open_round, svc.verify_round, svc.evaluate_round, svc.score_round):
        assert (await step(rid, "test"))["changed"] is False
    assert [t["to_phase"] for t in w.db.transitions(rid)] == [
        "created", "open", "verified", "evaluated", "scored", "closed"]
    assert count(w.db, "commitments") == 1 and count(w.db, "rounds") == 1


# =========================================================================== service: auto advance
async def test_advance_without_auto_create_does_nothing_on_empty_db(world):
    svc = world.service()
    assert await svc.advance() == []
    assert count(world.db, "rounds") == 0


async def test_advance_drives_round_to_close_and_creates_next(world):
    w = world
    cfg = w.cfg(**{"rounds.auto_create": True})
    svc = OwnerService(w.db, w.chain, cfg)
    A = w.miners["A"]
    w.set_scores({"*": {w.hk(A): {"short_read": 0.9, "long_read": 0.8}}})

    done = await svc.advance()
    assert [(d["step"], d["round_id"]) for d in done] == [("create", "r0001"), ("open", "r0001")]
    assert w.db.round("r0001")["phase"] == "open"

    # Deadline not reached: advance stops without error or changes.
    assert await svc.advance() == []
    assert w.db.round("r0001")["phase"] == "open"

    ref = await pay(w, A)
    await commit(w, A, "r0001", ref)
    await past_deadline(w)
    done = await svc.advance()
    assert [(d["step"], d["round_id"]) for d in done] == [
        ("verify", "r0001"), ("evaluate", "r0001"), ("score", "r0001"), ("close", "r0001"),
        ("publish", "r0001"), ("create", "r0002"), ("open", "r0002")]
    assert done[2]["shares"] == {w.hk(A): 1.0}
    r1, r2 = w.db.round("r0001"), w.db.round("r0002")
    assert r1["phase"] == "closed" and r2["phase"] == "open"
    assert r2["window_start"] == r1["close_block"]
    assert all(t["actor"] == "auto" for t in w.db.transitions("r0001"))


async def test_advance_without_auto_create_stops_after_close(world):
    w = world
    svc = w.service()
    await open_round(w, svc)
    await past_deadline(w)
    done = await svc.advance()
    assert [d["step"] for d in done] == ["verify", "evaluate", "score", "close", "publish"]
    assert count(w.db, "rounds") == 1
    assert await svc.advance() == []


# =========================================================================== service: crash safety
async def _evaluated_round(w, adapter) -> tuple[OwnerService, str]:
    svc = OwnerService(w.db, w.chain, w.cfg(), adapter=adapter)
    A, B = w.miners["A"], w.miners["B"]
    w.set_scores({"*": {w.hk(A): {"short_read": 0.9, "long_read": 0.8},
                        w.hk(B): {"short_read": 0.7, "long_read": 0.95}}})
    opened = await open_round(w, svc)
    rid = opened["round_id"]
    for m in (A, B):
        await commit(w, m, rid, await pay(w, m))
    await past_deadline(w)
    await svc.verify_round(None, "test")
    await svc.evaluate_round(None, "test")
    return svc, rid


def _assert_nothing_scored(w, rid):
    assert w.db.round(rid)["phase"] == "evaluated"
    assert w.db.policy_vector(rid) is None
    assert w.db.champions() == {}
    assert {c["status"] for c in w.db.commitments(rid)} == {"evaluated"}
    assert {e["status"] for e in w.db.evaluations(rid)} == {"ran"}
    assert all(e["final"] is None for e in w.db.evaluations(rid))
    assert [t["to_phase"] for t in w.db.transitions(rid)][-1] == "evaluated"


async def _retry_scores_cleanly(w, rid):
    good = OwnerService(w.db, w.chain, w.cfg())
    s = await good.score_round(None, "test")
    assert s["changed"]
    assert s["shares"] == {w.hk(w.miners["A"]): 1.0}  # A total 0.85 beats B 0.825
    assert count(w.db, "policy_vectors") == 1
    assert {e["status"] for e in w.db.evaluations(rid)} == {"scored"}


async def test_score_crash_on_first_track_stores_nothing(world):
    w = world
    cfg = w.cfg()
    adapter = FailingAdapter(list(cfg.tracks)[0], scores_path=cfg.mock_scores_path, tracks=tuple(cfg.tracks))
    svc, rid = await _evaluated_round(w, adapter)
    with pytest.raises(RuntimeError):
        await svc.score_round(None, "test")
    _assert_nothing_scored(w, rid)
    await _retry_scores_cleanly(w, rid)


async def test_score_crash_on_later_track_stores_nothing(world):
    w = world
    cfg = w.cfg()
    adapter = FailingAdapter(list(cfg.tracks)[-1], scores_path=cfg.mock_scores_path, tracks=tuple(cfg.tracks))
    svc, rid = await _evaluated_round(w, adapter)
    with pytest.raises(RuntimeError):
        await svc.score_round(None, "test")
    _assert_nothing_scored(w, rid)


async def test_score_crash_on_later_track_recovers_on_retry(world):
    w = world
    cfg = w.cfg()
    adapter = FailingAdapter(list(cfg.tracks)[-1], scores_path=cfg.mock_scores_path, tracks=tuple(cfg.tracks))
    svc, rid = await _evaluated_round(w, adapter)
    with pytest.raises(RuntimeError):
        await svc.score_round(None, "test")
    # Whatever leaked, the phase, the vector and the champions did not move.
    assert w.db.round(rid)["phase"] == "evaluated"
    assert w.db.policy_vector(rid) is None and w.db.champions() == {}
    await _retry_scores_cleanly(w, rid)


async def test_failure_inside_transition_rolls_back_ops(world, monkeypatch):
    """The champion/vector/status writes and the phase change share one transaction."""
    w = world
    cfg = w.cfg()
    svc, rid = await _evaluated_round(w, MockAdapter(scores_path=cfg.mock_scores_path, tracks=tuple(cfg.tracks)))

    def boom(*a, **k):
        raise RuntimeError("db write failed")

    monkeypatch.setattr(w.db, "log_transition", boom)
    with pytest.raises(RuntimeError):
        await svc.score_round(None, "test")
    monkeypatch.undo()
    assert w.db.round(rid)["phase"] == "evaluated"
    assert w.db.policy_vector(rid) is None
    assert w.db.champions() == {}
    assert {c["status"] for c in w.db.commitments(rid)} == {"evaluated"}


# =========================================================================== API
async def test_api_health_and_round_routes(world):
    w = world
    svc = w.service()
    app = make_app(w)
    async with client_for(app) as c:
        r = await c.get("/v1/health")
        assert r.status_code == 200
        assert r.json() == {"schema": "niome.health/1", "ok": True, "netuid": NETUID, "watched_to": -1,
                            "latest_seq": None}

        r = await c.get("/v1/rounds")
        assert r.status_code == 200 and r.json() == {"schema": "niome.round.list/1", "rounds": []}

        r = await c.get("/v1/rounds/current")
        assert r.status_code == 404 and r.json()["error"]["code"] == "ROUND_NOT_FOUND"

        r = await c.get("/v1/rounds/r0001")
        assert r.status_code == 404 and r.json()["error"]["code"] == "ROUND_NOT_FOUND"

        opened = await open_round(w, svc)
        await w.watcher().tick()
        r = await c.get("/v1/rounds/current")
        assert r.status_code == 200
        body = r.json()
        assert body["schema"] == "niome.round/1"
        assert body["round_id"] == "r0001" and body["phase"] == "open"
        assert body["open_block"] == opened["open_block"] and body["commit_deadline"] == opened["commit_deadline"]
        assert body["commit_phase"] == "open:commit" and body["block"] == w.chain.head
        assert body["watched_to"] == w.chain.head
        assert body["fee_rao"] == TAO and body["fee_tao"] and body["target"] == w.cfg().target
        assert body["contract"]["commit_deadline"] == opened["commit_deadline"]
        assert set(body["contract"]["tracks"]) == {"short_read", "long_read"}
        assert body["submissions"] == {}

        r2 = await c.get("/v1/rounds/r0001")
        assert r2.status_code == 200
        assert {k: v for k, v in r2.json().items() if k != "block"} == \
            {k: v for k, v in body.items() if k != "block"}

        w.chain.advance(25)
        assert (await c.get("/v1/rounds/current")).json()["commit_phase"] == "open:deadline_passed"

        r = await c.get("/v1/rounds")
        rounds = r.json()["rounds"]
        assert len(rounds) == 1
        assert set(rounds[0]) == {"round_id", "seq", "phase", "open_block", "commit_deadline", "close_block",
                                  "fee_tao"}
        assert (await c.get("/v1/health")).json()["watched_to"] == w.db.watched_to()


async def test_api_rounds_list_limit_and_order(world):
    w = world
    svc = w.service()
    for _ in range(3):
        await svc.create_round("test")
        await svc.cancel_round(None, "test")
    async with client_for(make_app(w)) as c:
        rounds = (await c.get("/v1/rounds")).json()["rounds"]
        assert [r["round_id"] for r in rounds] == ["r0003", "r0002", "r0001"]
        assert [r["phase"] for r in rounds] == ["cancelled"] * 3
        rounds = (await c.get("/v1/rounds", params={"limit": 1})).json()["rounds"]
        assert [r["round_id"] for r in rounds] == ["r0003"]


async def test_api_submission_status_through_the_round(world):
    w = world
    svc = w.service()
    A = w.miners["A"]
    w.set_scores({"*": {w.hk(A): {"short_read": 0.9}}})
    async with client_for(make_app(w)) as c:
        r = await c.get(f"/v1/submissions/r0001/{w.hk(A)}")
        assert r.status_code == 404 and r.json()["error"]["code"] == "ROUND_NOT_FOUND"

        opened = await open_round(w, svc)
        rid = opened["round_id"]
        url = f"/v1/submissions/{rid}/{w.hk(A)}"
        r = await c.get(url)
        assert r.status_code == 200
        assert r.json() == {"schema": "niome.submission/1", "round_id": rid, "hotkey": w.hk(A),
                            "round_phase": "open", "status": "none", "reason": None,
                            "detail": "no commitment seen in this round", "evaluations": []}

        ref = await pay(w, A)
        cm = await commit(w, A, rid, ref)
        await w.watcher().tick()
        body = (await c.get(url)).json()
        assert body["status"] == "pending" and body["block"] == cm.block and body["xt_index"] == cm.xt_index
        assert body["payload"] == codec.encode(rid, HASH, ref)

        await past_deadline(w)
        await svc.verify_round(None, "test")
        body = (await c.get(url)).json()
        assert body["status"] == "accepted" and body["pay_ref"] == str(ref) and body["commit_hash"] == HASH
        assert body["round_phase"] == "verified"

        await svc.evaluate_round(None, "test")
        await svc.score_round(None, "test")
        body = (await c.get(url)).json()
        assert body["status"] == "scored"
        assert body["is_king"] is False  # long_read not submitted: not eligible
        evs = {e["track"]: e for e in body["evaluations"]}
        assert evs["short_read"]["status"] == "scored" and evs["short_read"]["final"] == pytest.approx(0.9)
        assert evs["short_read"]["ci95"] == [pytest.approx(0.87), pytest.approx(0.93)]
        assert evs["long_read"]["status"] == "not_submitted" and evs["long_read"]["ci95"] is None

        # Another hotkey that never committed.
        other = (await c.get(f"/v1/submissions/{rid}/{w.hk(w.miners['C'])}")).json()
        assert other["status"] == "none"


async def test_api_weights_latest_serves_stored_bytes_and_signature(world):
    w = world
    async with client_for(make_app(w)) as c:
        r = await c.get("/v1/weights/latest")
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "NO_VECTOR"
        assert SIGNATURE_HEADER not in r.headers

        pub = await w.setter().publish()
        assert pub["published"]
        r = await c.get("/v1/weights/latest")
        assert r.status_code == 200
        stored = w.db.latest_published()
        assert r.content == bytes(stored["vector_json"])
        assert r.headers["content-type"].startswith("application/json")
        sig = r.headers[SIGNATURE_HEADER]
        assert sig == stored["signature"] and sig.startswith("0x")
        assert r.headers[SIGNER_HEADER] == w.cfg().owner_hotkey
        assert w.chain.verify(w.cfg().owner_hotkey, r.content, bytes.fromhex(sig[2:]))
        doc = json.loads(r.content)
        assert doc["seq"] == 1 and doc["netuid"] == NETUID
        assert doc["weights"][0]["hotkey"] == w.cfg().owner_hotkey and doc["weights"][0]["weight"] == 1.0
        assert (await c.get("/v1/health")).json()["latest_seq"] == 1

        # A new vector replaces the served one.
        await scored_round(w, w.service())
        pub2 = await w.setter().publish()
        assert pub2["seq"] == 2
        r2 = await c.get("/v1/weights/latest")
        assert r2.content == bytes(w.db.latest_published()["vector_json"]) != r.content
        assert json.loads(r2.content)["seq"] == 2
        assert w.chain.verify(w.cfg().owner_hotkey, r2.content, bytes.fromhex(r2.headers[SIGNATURE_HEADER][2:]))


async def test_api_payments_filters(world):
    w = world
    svc = w.service()
    A, B = w.miners["A"], w.miners["B"]
    w.set_scores({"*": {w.hk(A): {"short_read": 0.9, "long_read": 0.8}}})
    opened = await open_round(w, svc)
    rid = opened["round_id"]
    a1 = await pay(w, A)
    a2 = await pay(w, A)
    b1 = await pay(w, B, amount=TAO // 2)
    await commit(w, A, rid, a1)
    await commit(w, B, rid, a1)  # B points at A's payment
    await w.watcher().tick()

    async with client_for(make_app(w)) as c:
        body = (await c.get("/v1/payments")).json()
        assert body["schema"] == "niome.payments/1" and body["watched_to"] == w.db.watched_to()
        assert [p["ref"] for p in body["payments"]] == [str(a1), str(a2), str(b1)]
        p = body["payments"][0]
        assert p == {"ref": str(a1), "block": a1.block, "xt_index": a1.xt_index, "from_coldkey": w.ck(A),
                     "amount_rao": TAO, "amount_tao": p["amount_tao"], "used_by": None,
                     "referenced_by": sorted([w.hk(A), w.hk(B)])}
        assert body["payments"][1]["referenced_by"] == []
        assert body["payments"][2]["amount_rao"] == TAO // 2

        body = (await c.get("/v1/payments", params={"coldkey": w.ck(B)})).json()
        assert [p["ref"] for p in body["payments"]] == [str(b1)]
        body = (await c.get("/v1/payments", params={"coldkey": fake_ss58("nobody")})).json()
        assert body["payments"] == []

        await past_deadline(w)
        await svc.verify_round(None, "test")
        body = (await c.get("/v1/payments", params={"unused": 1})).json()
        assert [p["ref"] for p in body["payments"]] == [str(a2), str(b1)]
        body = (await c.get("/v1/payments", params={"coldkey": w.ck(A), "unused": 1})).json()
        assert [p["ref"] for p in body["payments"]] == [str(a2)]
        used = (await c.get("/v1/payments", params={"coldkey": w.ck(A)})).json()["payments"][0]
        assert used["used_by"] == f"{rid}:{w.hk(A)}"

        # Round filter: [window_start, commit_deadline] of that round.
        await svc.evaluate_round(None, "test")
        await svc.score_round(None, "test")
        await svc.close_round(None, "test")
        w.chain.advance(1)
        await svc.create_round("test")
        a3 = await pay(w, A)
        await w.watcher().tick()
        r1 = (await c.get("/v1/payments", params={"round": rid})).json()
        assert [p["ref"] for p in r1["payments"]] == [str(a1), str(a2), str(b1)]
        r2 = (await c.get("/v1/payments", params={"round": "r0002"})).json()
        assert [p["ref"] for p in r2["payments"]] == [str(a3)]

        r = await c.get("/v1/payments", params={"round": "r0042"})
        assert r.status_code == 404 and r.json()["error"]["code"] == "ROUND_NOT_FOUND"


async def test_api_rate_limit_per_ip(world):
    w = world
    app = make_app(w, **{"owner.rate_limit_per_minute": 3})
    async with client_for(app, "10.0.0.1") as c1, client_for(app, "10.0.0.2") as c2:
        codes = [(await c1.get("/v1/health")).status_code for _ in range(3)]
        assert codes == [200, 200, 200]
        r = await c1.get("/v1/health")
        assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"
        # Every route counts against the same budget.
        assert (await c1.get("/v1/weights/latest")).status_code == 429
        # Another client IP has its own budget.
        assert (await c2.get("/v1/health")).status_code == 200


async def test_api_rate_limit_zero_means_unlimited(world):
    app = make_app(world, **{"owner.rate_limit_per_minute": 0})
    async with client_for(app) as c:
        for _ in range(30):
            assert (await c.get("/v1/health")).status_code == 200
