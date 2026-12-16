"""Bundle rounds end to end on the fake chain with the mock adapter in bundle mode.

Miners encrypt a bundle to the round key, upload it to their Hugging Face repo (FakeHub) and commit an n2
payload naming the repo; verify takes the
bundles in (fetch + validate jobs, run inline), evaluate gates them and runs the ones that pass, close
publishes the round.
"""

from __future__ import annotations

import pytest

from niome_subnet.core import codec
from niome_subnet.core.codec import PayRef
from niome_subnet.errors import NotReady
from niome_subnet.owner.service import OwnerService
from niome_subnet.tasks.mock import MOCK_STOCK_FILES

from .bundles import FakeHub, build_bundle, encrypt_for
from .conftest import NETUID, TAO

TRACKS = ("long_read", "short_read")


@pytest.fixture
def hub():
    h = FakeHub().install()
    yield h
    h.uninstall()


def bundle_cfg(w, **extra):
    return w.cfg(**{"owner.mock_requires_bundle": True, "rounds.fetch_grace_blocks": 5,
                    "task.fetch.min_attempts": 2, "task.fetch.min_span_s": 0, **extra})


async def pay(w, wallet) -> PayRef:
    res = await w.chain.transfer(wallet, w.cfg().target, TAO, max_spend_rao=TAO)
    assert res.ok, res
    return PayRef(res.block, res.xt_index)


async def submit(w, svc, hub, tmp_path, wallet, rid, *, content=b"weights-A", repo=None, ref=None):
    """Build, encrypt, upload and commit a bundle; returns (repo, ref, commit_hash)."""
    hk = w.hk(wallet)
    tar, _, _, commit_hash = build_bundle(tmp_path, hk, TRACKS, content=content)
    enc = encrypt_for(tar, rid, svc.secrets.public_key(rid))
    repo = repo or f"{wallet.name.lower()}/niome"
    hub.put_bundle(repo, rid, hk, commit_hash, enc.read_bytes())
    ref = ref or await pay(w, wallet)
    res = await w.chain.commit(wallet, NETUID, codec.encode(rid, commit_hash, ref, repo))
    assert res.ok, res
    return repo, ref, commit_hash


def move(hub, repo, to) -> str:
    """The miner moves its files to the repo `to`, and the old repo goes private."""
    for path, data in hub.head_files(repo).items():
        hub.put(to, path, data)
    hub.private.add(repo)
    return to


async def past(w, blocks: int = 25):
    w.chain.advance(blocks)
    await w.watcher().tick()


async def just_past_deadline(w, rid):
    """A few blocks past the commit deadline: finalized, and still within the fetch grace (5 blocks)."""
    await past(w, w.db.round(rid)["commit_deadline"] - w.chain.head + 2)


async def opened(svc) -> str:
    await svc.create_round("test")
    return (await svc.open_round(None, "test"))["round_id"]


async def test_bundle_round_end_to_end(world, hub, tmp_path):
    w = world
    svc = OwnerService(w.db, w.chain, bundle_cfg(w))
    A, B, C = w.miners["A"], w.miners["B"], w.miners["C"]
    rid = await opened(svc)
    contract = svc.round_view(rid)["contract"]
    assert contract["requires_bundle"] and contract["payload_format"].endswith("|<namespace>/<repo>")
    assert contract["bundle_transport"] == "hf"
    assert contract["bundle_path"] == "niome/<round_id>/<hotkey>/<commit_hash>.enc"
    assert contract["encryption"]["pubkey"] == svc.secrets.public_key(rid).hex()

    await submit(w, svc, hub, tmp_path, A, rid, content=b"weights-A")
    await submit(w, svc, hub, tmp_path, B, rid, content=MOCK_STOCK_FILES)  # the stock model
    await submit(w, svc, hub, tmp_path, C, rid, content=b"weights-A")      # A's weights, committed later
    await past(w)

    v = await svc.verify_round(rid, "test")
    assert v["phase"] == "verified" and v["accepted"] == 3
    assert {b["status"] for b in w.db.bundles(rid)} == {"ok"}
    assert all(e["status"] == "validated" for e in w.db.evaluations(rid))

    e = await svc.evaluate_round(rid, "test")
    assert e["phase"] == "evaluated"
    gates = {(x["hotkey"], x["track"]): (x["status"], x["gate"]) for x in w.db.evaluations(rid)}
    for t in TRACKS:
        assert gates[(w.hk(A), t)] == ("ran", None)
        assert gates[(w.hk(B), t)] == ("rejected", "DUPLICATE_STOCK")
        assert gates[(w.hk(C), t)] == ("rejected", "DUPLICATE_EARLIER")
    assert sorted((r["track"], r["hotkey"]) for r in e["ran"]) == [(t, w.hk(A)) for t in TRACKS]

    w.set_scores({"*": {w.hk(A): {"short_read": 0.8, "long_read": 0.7}}})  # above stock on both tracks
    s = await svc.score_round(rid, "test")
    assert s["shares"] == {w.hk(A): 1.0}
    await svc.close_round(rid, "test")
    p = await svc.publish_round(rid, "test")
    assert p["published"] and p["changed"]
    assert w.db.round_secrets(rid)["key_destroyed_at"] is not None
    with pytest.raises(NotReady):
        svc.secrets.private_key(rid)

    # The next round: a copy of A's (now scored) model is a duplicate of an earlier round.
    rid2 = await opened(svc)
    await submit(w, svc, hub, tmp_path, B, rid2, content=b"weights-A")
    await past(w)
    await svc.verify_round(rid2, "test")
    await svc.evaluate_round(rid2, "test")
    assert {e["gate"] for e in w.db.evaluations(rid2)} == {"DUPLICATE_EARLIER"}


async def test_unreachable_bundle_is_retried_then_rejected_after_grace(world, hub, tmp_path):
    w = world
    svc = OwnerService(w.db, w.chain, bundle_cfg(w))
    A = w.miners["A"]
    rid = await opened(svc)
    repo, ref, _ = await submit(w, svc, hub, tmp_path, A, rid)
    hub.private.add(repo)  # the owner reads anonymously
    await just_past_deadline(w, rid)

    for attempts in (1, 2):  # enough attempts, but the repo may still change (fetch grace)
        with pytest.raises(NotReady) as ei:
            await svc.verify_round(rid, "test")
        assert ei.value.code == "VERIFYING"
        b = w.db.bundle(rid, w.hk(A))
        assert b["status"] == "waiting" and b["attempts"] == attempts
        assert b["last_error"].startswith("BUNDLE_UNREACHABLE")

    await past(w, 10)  # past commit deadline + fetch grace
    v = await svc.verify_round(rid, "test")
    assert v["phase"] == "verified" and v["rejected"] == 1
    sub = w.db.commitment(rid, w.hk(A))
    assert (sub["status"], sub["reason"]) == ("rejected", "BUNDLE_UNREACHABLE")
    assert w.db.payment(ref.block, ref.xt_index)["used_by"] == f"{rid}:{w.hk(A)}"  # the fee is spent


async def test_repo_update_within_grace_is_fetched(world, hub, tmp_path):
    w = world
    svc = OwnerService(w.db, w.chain, bundle_cfg(w))
    A = w.miners["A"]
    rid = await opened(svc)
    repo, ref, commit_hash = await submit(w, svc, hub, tmp_path, A, rid)
    moved = move(hub, repo, "minera/mirror")
    await just_past_deadline(w, rid)
    update = codec.encode(rid, commit_hash, ref, moved)
    pre = await svc.precheck(rid, w.hk(A), update)
    assert pre["ok"], pre
    assert (await w.chain.commit(A, NETUID, update)).ok
    await w.watcher().tick()

    v = await svc.verify_round(rid, "test")
    assert v["accepted"] == 1
    b = w.db.bundle(rid, w.hk(A))
    assert b["repo"] == moved and b["source"].startswith(f"hf://{moved}@")
    assert [r for r, _ in hub.downloads] == [moved]


async def test_precheck_and_verify_refuse_n1_in_a_bundle_round(world, hub, tmp_path):
    w = world
    svc = OwnerService(w.db, w.chain, bundle_cfg(w))
    A = w.miners["A"]
    rid = await opened(svc)
    ref = await pay(w, A)
    n1 = codec.encode(rid, "ab" * 32, ref)
    pre = await svc.precheck(rid, w.hk(A), n1)
    assert not pre["ok"] and pre["reason"] == "PAYLOAD_INVALID"
    assert (await w.chain.commit(A, NETUID, n1)).ok
    await past(w)
    v = await svc.verify_round(rid, "test")
    assert v["rejected"] == 1 and w.db.commitment(rid, w.hk(A))["reason"] == "PAYLOAD_INVALID"
    # A rejected payment claim is released, as for any payload error.
    assert w.db.payment(ref.block, ref.xt_index)["used_by"] is None


async def test_service_mode_makes_the_seed_and_prepares_when_evaluation_starts(world):
    w = world
    svc = OwnerService(w.db, w.chain, bundle_cfg(w, **{"owner.worker.mode": "service"}))
    created = await svc.create_round("test")
    assert created["jobs"] == {}  # no data while miners can commit
    rid = created["round_id"]
    assert "seed_sha256" not in created["contract"]
    assert w.db.round_secrets(rid)["seed_sha256"] is None
    assert (await svc.open_round(None, "test"))["phase"] == "open"
    with pytest.raises(NotReady) as ei:
        await svc.prepare_round(rid, "test")
    assert ei.value.code == "NOT_VERIFIED"
    await past(w)
    assert (await svc.verify_round(rid, "test"))["phase"] == "verified"
    assert svc.jobs.counts(rid) == {}  # verify neither seeds nor prepares
    assert w.db.round_secrets(rid)["seed_sha256"] is None
    with pytest.raises(NotReady) as ei:
        await svc.evaluate_round(rid, "test")
    assert ei.value.code == "PREPARING"
    seed = w.db.round_secrets(rid)["seed_sha256"]
    assert seed is not None and svc._contract(svc._round(rid))["seed_sha256"] == seed
    assert svc.secrets.seed_path(rid).is_file()
    assert await svc.drain() == 4  # prepare + baseline per track
    assert (await svc.evaluate_round(rid, "test"))["phase"] == "evaluated"
    assert w.db.round_secrets(rid)["seed_sha256"] == seed  # made once
    assert all(t["prepared"] for t in svc._contract(svc._round(rid))["tracks"].values())


async def test_a_repo_update_the_watcher_has_not_seen_keeps_the_bundle_waiting(world, hub, tmp_path):
    w = world
    svc = OwnerService(w.db, w.chain, bundle_cfg(w))
    A = w.miners["A"]
    rid = await opened(svc)
    repo, ref, commit_hash = await submit(w, svc, hub, tmp_path, A, rid)
    moved = move(hub, repo, "minera/mirror")
    await just_past_deadline(w, rid)
    for _ in (1, 2):
        with pytest.raises(NotReady):
            await svc.verify_round(rid, "test")
    update = codec.encode(rid, commit_hash, ref, moved)
    assert (await w.chain.commit(A, NETUID, update)).ok  # within the grace
    w.chain.advance(10)  # the head passes deadline + grace before the watcher records the update
    with pytest.raises(NotReady) as ei:  # so the failed repo may not be the last one: not final
        await svc.verify_round(rid, "test")
    assert ei.value.code == "VERIFYING" and w.db.bundle(rid, w.hk(A))["status"] == "waiting"
    await w.watcher().tick()
    assert (await svc.verify_round(rid, "test"))["accepted"] == 1
    assert w.db.bundle(rid, w.hk(A))["repo"] == moved


class Crash(BaseException):
    """The process dying at a given point."""


async def test_a_crash_after_the_fetch_keeps_its_validate_jobs(world, hub, tmp_path, monkeypatch):
    w = world
    svc = OwnerService(w.db, w.chain, bundle_cfg(w))
    A = w.miners["A"]
    rid = await opened(svc)
    await submit(w, svc, hub, tmp_path, A, rid)
    await past(w)
    enqueue, validates = svc.jobs.enqueue, []

    def crash_at_second_validate(round_id, kind, **kw):
        if kind == "validate":
            validates.append(kw)
            if len(validates) == 2:
                raise Crash()
        return enqueue(round_id, kind, **kw)

    monkeypatch.setattr(svc.jobs, "enqueue", crash_at_second_validate)
    with pytest.raises(NotReady):
        await svc.verify_round(rid, "test")
    monkeypatch.undo()
    assert w.db.bundle(rid, w.hk(A))["status"] == "waiting"  # rolled back with the validate job
    restarted = OwnerService(w.db, w.chain, bundle_cfg(w))  # re-queues the fetch left running
    assert (await restarted.verify_round(rid, "test"))["phase"] == "verified"
    assert sorted(e["track"] for e in w.db.evaluations(rid)) == sorted(TRACKS)


async def test_advance_destroys_a_published_round_key_it_failed_to_destroy(world, hub, tmp_path, monkeypatch):
    w = world
    svc = OwnerService(w.db, w.chain, bundle_cfg(w, **{"rounds.auto_create": False}))
    rid = await opened(svc)
    await submit(w, svc, hub, tmp_path, w.miners["A"], rid)
    await past(w)
    destroy = svc.secrets.destroy

    def fails_once(round_id):
        monkeypatch.setattr(svc.secrets, "destroy", destroy)
        raise PermissionError("keys_dir")

    monkeypatch.setattr(svc.secrets, "destroy", fails_once)
    with pytest.raises(PermissionError):
        await svc.advance()
    assert w.db.round(rid)["published_at"] is not None and w.db.round_secrets(rid)["key_destroyed_at"] is None
    await svc.advance()
    assert w.db.round_secrets(rid)["key_destroyed_at"] is not None


async def test_cancel_destroys_the_round_key(world, monkeypatch):
    w = world
    svc = OwnerService(w.db, w.chain, bundle_cfg(w))
    rid = await opened(svc)
    destroy = svc.secrets.destroy

    def fails_once(round_id):
        monkeypatch.setattr(svc.secrets, "destroy", destroy)
        raise PermissionError("keys_dir")

    monkeypatch.setattr(svc.secrets, "destroy", fails_once)
    with pytest.raises(PermissionError):
        await svc.cancel_round(rid, "test", reason="test")
    assert w.db.round(rid)["phase"] == "cancelled" and w.db.round_secrets(rid)["key_destroyed_at"] is None
    assert (await svc.cancel_round(rid, "test"))["changed"] is False  # cancelling again destroys it
    assert w.db.round_secrets(rid)["key_destroyed_at"] is not None
    with pytest.raises(NotReady) as ei:
        svc.secrets.private_key(rid)
    assert ei.value.code == "KEY_DESTROYED"


async def test_evaluate_wait_runs_the_baselines_and_then_the_models(world, hub, tmp_path):
    w = world
    svc = OwnerService(w.db, w.chain, bundle_cfg(w, **{"owner.worker.mode": "service"}))
    await svc.create_round("test", wait=True)
    rid = (await svc.open_round(None, "test"))["round_id"]
    await submit(w, svc, hub, tmp_path, w.miners["A"], rid)
    await past(w)
    await svc.verify_round(rid, "test", wait=True)
    for j in svc.jobs.list(rid, kind="baseline"):
        svc.jobs.rerun(j["id"])
    assert (await svc.evaluate_round(rid, "test", wait=True))["phase"] == "evaluated"  # in one call


async def test_evaluate_wait_runs_a_due_refetch_first(world, hub, tmp_path):
    w = world
    svc = OwnerService(w.db, w.chain, bundle_cfg(w, **{"owner.worker.mode": "service", "owner.worker.retry_s": 0}))
    await svc.create_round("test", wait=True)
    rid = (await svc.open_round(None, "test"))["round_id"]
    repo, _, _ = await submit(w, svc, hub, tmp_path, w.miners["A"], rid)
    hub.private.add(repo)
    await past(w)  # past the commit deadline + fetch grace
    with pytest.raises(NotReady):
        await svc.verify_round(rid, "test", wait=True)
    assert (await svc.verify_round(rid, "test", wait=True))["rejected"] == 1
    hk = w.hk(w.miners["A"])
    await svc.reverify(rid, hk, "test", wait=True)  # its re-fetch fails once more: queued again
    assert w.db.bundle(rid, hk)["status"] == "waiting"
    hub.private.discard(repo)  # the miner made the repo public
    assert (await svc.evaluate_round(rid, "test", wait=True))["phase"] == "evaluated"
    assert {e["status"] for e in w.db.evaluations(rid)} == {"ran"}
