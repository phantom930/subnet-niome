"""One full round on the fake chain: pay, commit, watch, verify, evaluate, score, set, copy."""

from __future__ import annotations

import pytest

from niome_subnet.core import codec
from niome_subnet.errors import Rejected
from niome_subnet.miner.submit import MinerService
from niome_subnet.validator.copier import Copier

from .conftest import NETUID


async def test_full_round(world, tmp_path):
    w = world
    svc = w.service()
    await svc.create_round("test")
    opened = await svc.open_round(None, "test")
    assert opened["commit_deadline"] == opened["open_block"] + 20

    bundle = tmp_path / "bundle.tar"
    bundle.write_bytes(b"weights")
    A, B, C = (w.miners[k] for k in "ABC")
    w.set_scores({"*": {w.hk(A): {"short_read": 0.9, "long_read": 0.8}}})

    # A pays and commits.
    ma = MinerService(w.chain, w.cfg(), A)
    out = await ma.submit(bundle)
    assert out["steps"]["pay"]["paid"] and out["steps"]["commit"]["committed"]
    await w.watcher().tick()
    a_ref = out["steps"]["pay"]["pay_ref"]

    # B tries A's payment; C a reference that is no transfer at all. The owner precheck
    # refuses both before anything is signed.
    mb = MinerService(w.chain, w.cfg(), B)
    with pytest.raises(Rejected) as eb:
        await mb.commit(bundle, pay_ref=a_ref)
    assert eb.value.code == "PAYMENT_WRONG_SENDER"
    mc = MinerService(w.chain, w.cfg(), C)
    bad_ref = f"{opened['open_block'] + 1}-9"
    with pytest.raises(Rejected) as ec:
        await mc.commit(bundle, pay_ref=bad_ref)
    assert ec.value.code == "PAYMENT_NOT_FOUND"
    assert not w.chain.commit_store.get((NETUID, w.hk(B))) and not w.chain.commit_store.get((NETUID, w.hk(C)))

    # A client that skips the precheck commits anyway: verify still rejects both.
    for m, ref in ((B, a_ref), (C, bad_ref)):
        hk = w.hk(m)
        payload = codec.encode(opened["round_id"], codec.commit_hash(codec.file_hash(bundle), hk, "00" * 16),
                               codec.PayRef.parse(ref))
        assert (await w.chain.commit(m, NETUID, payload)).ok

    w.chain.advance(25)
    await w.watcher().tick()
    v = await svc.verify_round(None, "test")
    by = {s["hotkey"]: s for s in v["submissions"]}
    assert by[w.hk(A)]["status"] == "accepted"
    assert by[w.hk(B)]["reason"] == "PAYMENT_WRONG_SENDER"
    assert by[w.hk(C)]["reason"] == "PAYMENT_NOT_FOUND"

    await svc.evaluate_round(None, "test")
    s = await svc.score_round(None, "test")
    assert s["shares"] == {w.hk(A): 1.0}
    await svc.close_round(None, "test")

    setter = w.setter()
    pub = await setter.publish()
    assert pub["published"] and pub["seq"] == 1
    w.chain.advance(101)
    res = await setter.set_on_chain()
    assert res["set"], res
    row = await w.chain.weights_row(NETUID, 0)
    uid_a = (await w.chain.metagraph(NETUID)).by_hotkey(w.hk(A)).uid
    assert row == {uid_a: 1.0}

    reissue = await setter.publish()  # the loop re-issues every tempo
    assert reissue["published"] and reissue["seq"] == 1 and not reissue["changed"]

    cp = Copier(w.chain, w.cfg(), w.validator)
    r = await cp.once()
    assert r["source"] == "api" and r["set"], r
    d = await cp.diff()
    assert d["same"], d

    status = await ma.status()
    assert status["owner"]["status"] == "scored"
    status_b = await mb.status()
    assert status_b["owner"]["reason"] == "PAYMENT_WRONG_SENDER"
