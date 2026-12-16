"""miner/submit.py (doc §9.4): resumable submit that never pays twice.

Every scenario runs against FakeChain + the in-process owner API from conftest.
"Transfers" are counted two ways: calls to `FakeChain.transfer` (attempts) and
transfer extrinsics that actually landed on the fake chain.
"""

from __future__ import annotations

import json

import pytest

from niome_subnet.core import codec
from niome_subnet.core.chain import Event, TxResult
from niome_subnet.errors import ChainFailure, ConfigError, Declined, NotReady, Rejected
from niome_subnet.miner.submit import IN_FLIGHT_BLOCKS, MinerService
from niome_subnet.owner.service import OwnerService

from .conftest import NETUID, TAO
from .fakechain import ED, TX_FEE, Crash, fake_ss58

FEE = 1 * TAO  # fee_tao "1.0" in the conftest config


# ----------------------------------------------------------------- helpers
async def open_round(w, **cfg_over) -> dict:
    svc = OwnerService(w.db, w.chain, w.cfg(**cfg_over))
    await svc.create_round("test")
    return await svc.open_round(None, "test")


def transfer_calls(chain) -> list:
    return [c for c in chain.calls if c[0] == "transfer"]


def commit_calls(chain) -> list:
    return [c for c in chain.calls if c[0] == "commit"]


def landed_transfers(chain) -> list:
    return [(b, x) for b, xs in sorted(chain.blocks.items()) for x in xs
            if x.module == "Balances" and x.function.startswith("transfer")]


def bundle(tmp_path, data: bytes = b"weights", name: str = "bundle.tar"):
    p = tmp_path / name
    p.write_bytes(data)
    return p


class Asker:
    def __init__(self, answer: bool):
        self.answer = answer
        self.questions: list[str] = []

    def __call__(self, q: str) -> bool:
        self.questions.append(q)
        return self.answer


def read_state(ms: MinerService, round_id: str) -> dict:
    return json.loads(ms.state_path(round_id).read_text())


# ----------------------------------------------------------------- happy path
async def test_submit_happy_path_writes_state_with_steps(world, tmp_path):
    w = world
    opened = await open_round(w)
    A = w.miners["A"]
    ms = MinerService(w.chain, w.cfg(), A)
    out = await ms.submit(bundle(tmp_path))

    rid = out["round_id"]
    pay, com = out["steps"]["pay"], out["steps"]["commit"]
    assert pay["paid"] and pay["source"] == "paid" and pay["changed"]
    assert com["committed"] and com["changed"]
    assert len(transfer_calls(w.chain)) == 1 and len(landed_transfers(w.chain)) == 1

    st = read_state(ms, rid)
    assert st["steps"] == ["packed", "paid", "committed"]
    assert st["hotkey"] == w.hk(A) and st["coldkey"] == w.ck(A)
    assert st["pay_ref"] == pay["pay_ref"] and "pay_started_block" not in st
    assert st["bundle_hash"] == codec.file_hash(bundle(tmp_path))
    assert st["commit_hash"] == codec.commit_hash(st["bundle_hash"], w.hk(A), st["nonce"])
    assert ms.state_path(rid) == w.cfg().home / "miner" / str(NETUID) / rid / f"{w.hk(A)}.json"

    # The chain holds exactly the payload recorded, and it decodes to this round/payment.
    block, payload = w.chain.commit_store[(NETUID, w.hk(A))]
    assert payload == st["committed"]["payload"] == com["payload"]
    dec = codec.decode(payload)
    assert dec.round_id == rid and str(dec.pay_ref) == st["pay_ref"] and dec.commit_hash == st["commit_hash"]
    # The fee went to the configured target.
    assert w.chain.balances[w.ck(A)] == 100 * TAO - FEE - TX_FEE
    assert landed_transfers(w.chain)[0][1].args == {"dest": w.cfg().target, "value": FEE}
    assert opened["open_block"] <= block <= opened["commit_deadline"]


async def test_submit_twice_same_bundle_is_a_noop(world, tmp_path):
    w = world
    await open_round(w)
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    f = bundle(tmp_path)
    first = await ms.submit(f)
    again = await MinerService(w.chain, w.cfg(), w.miners["A"]).submit(f)
    assert again["steps"]["pay"]["source"] == "state" and not again["steps"]["pay"]["changed"]
    assert again["steps"]["commit"]["committed"] and not again["steps"]["commit"]["changed"]
    assert again["commit_hash"] == first["commit_hash"]
    assert len(transfer_calls(w.chain)) == 1 and len(commit_calls(w.chain)) == 1


async def test_full_verification_accepts_the_submitted_payment(world, tmp_path):
    w = world
    await open_round(w)
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    await ms.submit(bundle(tmp_path))
    w.chain.advance(25)
    await w.watcher().tick()
    v = await w.service().verify_round(None, "test")
    (sub,) = v["submissions"]
    assert sub["status"] == "accepted", sub


# ----------------------------------------------------------------- crash/resume
async def test_crash_after_transfer_waits_for_watcher_then_recovers(world, tmp_path):
    w = world
    await open_round(w)
    A = w.miners["A"]
    f = bundle(tmp_path)
    w.chain.crash_after = {"transfer"}
    with pytest.raises(Crash):
        await MinerService(w.chain, w.cfg(), A).submit(f)
    assert len(landed_transfers(w.chain)) == 1  # the transfer did land

    ms = MinerService(w.chain, w.cfg(), A)
    rid = (await ms.contract())["round_id"]
    st = read_state(ms, rid)
    assert st.get("pay_started_block") is not None and not st.get("pay_ref")

    # The watcher has not seen it yet: do not pay again, ask to wait.
    with pytest.raises(NotReady) as ei:
        await ms.submit(f)
    assert ei.value.code == "PAYMENT_IN_FLIGHT" and ei.value.exit_code == 3
    assert len(transfer_calls(w.chain)) == 1 and not commit_calls(w.chain)

    await w.watcher().tick()
    out = await ms.submit(f)
    pay = out["steps"]["pay"]
    assert pay["source"] == "recovered"
    b, x = landed_transfers(w.chain)[0]
    assert pay["pay_ref"] == f"{b}-{x.index}"
    assert out["steps"]["commit"]["committed"]
    assert len(transfer_calls(w.chain)) == 1
    st = read_state(ms, rid)
    assert st["steps"] == ["packed", "paid", "committed"] and "pay_started_block" not in st

    # And the recovered payment verifies.
    w.chain.advance(25)
    await w.watcher().tick()
    v = await w.service().verify_round(None, "test")
    assert v["submissions"][0]["status"] == "accepted", v


async def test_crash_after_commit_resumes_without_paying_again(world, tmp_path):
    w = world
    await open_round(w)
    A = w.miners["A"]
    f = bundle(tmp_path)
    w.chain.crash_after = {"commit"}
    with pytest.raises(Crash):
        await MinerService(w.chain, w.cfg(), A).submit(f)
    landed_payload = w.chain.commit_store[(NETUID, w.hk(A))][1]

    ms = MinerService(w.chain, w.cfg(), A)
    out = await ms.submit(f)
    assert out["steps"]["pay"]["source"] == "state"
    assert out["steps"]["commit"]["committed"]
    # Same nonce/bundle -> same payload as the one that landed before the crash.
    assert out["steps"]["commit"]["payload"] == landed_payload
    assert w.chain.commit_store[(NETUID, w.hk(A))][1] == landed_payload
    assert len(transfer_calls(w.chain)) == 1
    # The commit that landed before the crash is found on chain: it is not sent again.
    assert out["steps"]["commit"]["source"] == "chain" and len(commit_calls(w.chain)) == 1
    assert read_state(ms, out["round_id"])["steps"] == ["packed", "paid", "committed"]


async def test_state_file_lost_after_paying_reuses_unused_payment(world, tmp_path):
    w = world
    await open_round(w)
    A = w.miners["A"]
    f = bundle(tmp_path)
    ms = MinerService(w.chain, w.cfg(), A)
    paid = await ms.pay()
    ref = paid["pay_ref"]
    await w.watcher().tick()
    ms.state_path(paid["round_id"]).unlink()

    ask = Asker(True)
    out = await MinerService(w.chain, w.cfg(), A, ask=ask).submit(f)
    assert len(ask.questions) == 1 and ref in ask.questions[0]
    assert out["steps"]["pay"]["source"] == "reused" and out["steps"]["pay"]["pay_ref"] == ref
    assert out["steps"]["commit"]["committed"]
    assert len(transfer_calls(w.chain)) == 1
    assert codec.decode(w.chain.commit_store[(NETUID, w.hk(A))][1]).pay_ref == codec.PayRef.parse(ref)


async def test_state_file_lost_after_commit_reuses_own_referenced_payment(world, tmp_path):
    """The payment is referenced by this hotkey's own commitment: still reusable by it."""
    w = world
    await open_round(w)
    A = w.miners["A"]
    f = bundle(tmp_path)
    ms = MinerService(w.chain, w.cfg(), A)
    first = await ms.submit(f)
    await w.watcher().tick()
    ms.state_path(first["round_id"]).unlink()

    ms2 = MinerService(w.chain, w.cfg(), A, ask=Asker(True))
    # The lost state held the nonce, so the commit hash changes: a re-commit with the same
    # payment would be ignored by the owner, and the first commit stays the submission.
    with pytest.raises(Rejected) as ei:
        await ms2.submit(f)
    assert ei.value.code == "PAY_REF_ALREADY_COMMITTED"
    st = read_state(ms2, first["round_id"])
    assert st["pay_source"] == "reused" and st["pay_ref"] == first["steps"]["pay"]["pay_ref"]
    assert len(transfer_calls(w.chain)) == 1 and len(commit_calls(w.chain)) == 1


async def test_state_file_lost_declined_reuse_pays_fresh(world, tmp_path):
    w = world
    await open_round(w)
    A = w.miners["A"]
    ms = MinerService(w.chain, w.cfg(), A)
    paid = await ms.pay()
    await w.watcher().tick()
    ms.state_path(paid["round_id"]).unlink()
    ask = Asker(False)
    out = await MinerService(w.chain, w.cfg(), A, ask=ask).pay()
    assert ask.questions and out["source"] == "paid" and out["pay_ref"] != paid["pay_ref"]
    assert len(landed_transfers(w.chain)) == 2


async def test_unused_payment_smaller_than_fee_is_not_offered(world, tmp_path):
    w = world
    await open_round(w)
    A = w.miners["A"]
    ck, target = w.ck(A), w.cfg().target
    w.chain.add_extrinsic(ck, "Balances", "transfer_keep_alive", {"dest": target, "value": 5},
                          [Event("Balances", "Transfer", {"from": ck, "to": target, "amount": 5})])
    await w.watcher().tick()
    ask = Asker(True)
    out = await MinerService(w.chain, w.cfg(), A, ask=ask).pay()
    assert not ask.questions
    assert out["source"] == "paid" and len(transfer_calls(w.chain)) == 1


async def test_transfer_known_failure_clears_marker_and_rerun_pays(world, tmp_path):
    w = world
    await open_round(w)
    A = w.miners["A"]
    f = bundle(tmp_path)
    w.chain.fail_next["transfer"] = ("TX_FAILED", "dropped by the pool")
    ms = MinerService(w.chain, w.cfg(), A)
    with pytest.raises(ChainFailure) as ei:
        await ms.submit(f)
    assert ei.value.code == "TX_FAILED" and ei.value.exit_code == 5
    rid = (await ms.contract())["round_id"]
    st = read_state(ms, rid)
    assert "pay_started_block" not in st and not st.get("pay_ref")
    assert not landed_transfers(w.chain)

    # No marker -> no in-flight wait: the rerun pays straight away.
    out = await MinerService(w.chain, w.cfg(), A).submit(f)
    assert out["steps"]["pay"]["source"] == "paid" and out["steps"]["commit"]["committed"]
    assert len(transfer_calls(w.chain)) == 2 and len(landed_transfers(w.chain)) == 1


async def test_transfer_rejected_balance_maps_to_rejected(world, tmp_path):
    w = world
    await open_round(w)
    w.chain.fail_next["transfer"] = ("INSUFFICIENT_BALANCE", "balance too low")
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    with pytest.raises(Rejected) as ei:
        await ms.pay()
    assert ei.value.code == "INSUFFICIENT_BALANCE"
    st = read_state(ms, (await ms.contract())["round_id"])
    assert "pay_started_block" not in st


def _unknown_outcome(chain, *, land: bool):
    """Make the next transfer report an unknown outcome (e.g. lost connection)."""
    orig = chain.transfer
    state = {"armed": True}

    async def transfer(wallet, dest, amount_rao, *, max_spend_rao):
        if not state["armed"]:
            return await orig(wallet, dest, amount_rao, max_spend_rao=max_spend_rao)
        state["armed"] = False
        if land:
            await orig(wallet, dest, amount_rao, max_spend_rao=max_spend_rao)
        else:
            chain.calls.append(("transfer", (wallet, dest, amount_rao)))
        return TxResult(ok=False, error_code="TIMEOUT", message="connection lost", outcome_unknown=True)

    chain.transfer = transfer


async def test_transfer_outcome_unknown_keeps_marker_then_recovers(world, tmp_path):
    w = world
    await open_round(w)
    A = w.miners["A"]
    f = bundle(tmp_path)
    _unknown_outcome(w.chain, land=True)
    ms = MinerService(w.chain, w.cfg(), A)
    with pytest.raises(ChainFailure):
        await ms.submit(f)
    rid = (await ms.contract())["round_id"]
    assert read_state(ms, rid).get("pay_started_block") is not None

    with pytest.raises(NotReady) as ei:
        await ms.submit(f)
    assert ei.value.code == "PAYMENT_IN_FLIGHT"

    await w.watcher().tick()
    out = await ms.submit(f)
    assert out["steps"]["pay"]["source"] == "recovered" and out["steps"]["commit"]["committed"]
    assert len(transfer_calls(w.chain)) == 1 and len(landed_transfers(w.chain)) == 1


async def test_transfer_outcome_unknown_never_landed_pays_after_era(world, tmp_path):
    w = world
    await open_round(w, **{"rounds.commit_blocks": 400})
    A = w.miners["A"]
    f = bundle(tmp_path)
    _unknown_outcome(w.chain, land=False)
    ms = MinerService(w.chain, w.cfg(), A)
    with pytest.raises(ChainFailure):
        await ms.submit(f)
    rid = (await ms.contract())["round_id"]
    started = read_state(ms, rid)["pay_started_block"]

    # Watcher caught up, but still inside the era: keep waiting.
    w.chain.advance(IN_FLIGHT_BLOCKS - 5)
    await w.watcher().tick()
    with pytest.raises(NotReady) as ei:
        await ms.submit(f)
    assert ei.value.code == "PAYMENT_IN_FLIGHT"

    w.chain.advance(10)
    await w.watcher().tick()
    assert w.db.watched_to() >= started + IN_FLIGHT_BLOCKS
    out = await ms.submit(f)
    assert out["steps"]["pay"]["source"] == "paid" and out["steps"]["commit"]["committed"]
    assert len(transfer_calls(w.chain)) == 2 and len(landed_transfers(w.chain)) == 1


async def test_in_flight_recovery_ignores_payment_below_fee(world, tmp_path):
    w = world
    await open_round(w)
    A = w.miners["A"]
    f = bundle(tmp_path)
    _unknown_outcome(w.chain, land=False)
    ms = MinerService(w.chain, w.cfg(), A)
    with pytest.raises(ChainFailure):
        await ms.submit(f)
    # Meanwhile a tiny transfer from the same coldkey to the target lands.
    ck, target = w.ck(A), w.cfg().target
    w.chain.add_extrinsic(ck, "Balances", "transfer_keep_alive", {"dest": target, "value": 5},
                          [Event("Balances", "Transfer", {"from": ck, "to": target, "amount": 5})])
    await w.watcher().tick()
    # The 5-rao transfer is not a fee payment: it must not be "recovered" as one.
    with pytest.raises(NotReady):
        await ms.submit(f)


async def test_declined_confirmation_leaves_no_marker(world, tmp_path):
    w = world
    await open_round(w)
    A = w.miners["A"]
    seen = []

    def confirm(kind, plan, ctx):
        seen.append((kind, ctx))
        raise Declined()

    ms = MinerService(w.chain, w.cfg(), A, confirm=confirm)
    with pytest.raises(Declined):
        await ms.submit(bundle(tmp_path))
    assert seen[0][0] == "pay" and seen[0][1]["amount_rao"] == FEE and seen[0][1]["target"] == w.cfg().target
    assert not transfer_calls(w.chain)
    st = read_state(ms, (await ms.contract())["round_id"])
    assert "pay_started_block" not in st
    out = await MinerService(w.chain, w.cfg(), A).submit(bundle(tmp_path))
    assert out["steps"]["pay"]["source"] == "paid"


# ----------------------------------------------------------------- balance
async def test_insufficient_balance_rejected_with_unstake_hint(world, tmp_path):
    w = world
    await open_round(w)
    poor = w.chain.wallet("poor")
    w.chain.register(NETUID, poor)
    w.chain.fund(w.ck(poor), FEE + TX_FEE + ED - 1)
    ms = MinerService(w.chain, w.cfg(), poor)
    with pytest.raises(Rejected) as ei:
        await ms.submit(bundle(tmp_path))
    e = ei.value
    assert e.code == "INSUFFICIENT_BALANCE" and e.exit_code == 4
    assert "unstake" in (e.hint or "").lower()
    assert e.details["needed_rao"] == FEE + TX_FEE + ED
    assert not transfer_calls(w.chain)
    st = read_state(ms, (await ms.contract())["round_id"])
    assert "pay_started_block" not in st


async def test_exact_balance_is_enough(world, tmp_path):
    w = world
    await open_round(w)
    rich_enough = w.chain.wallet("exact")
    w.chain.register(NETUID, rich_enough)
    w.chain.fund(w.ck(rich_enough), FEE + TX_FEE + ED)
    out = await MinerService(w.chain, w.cfg(), rich_enough).submit(bundle(tmp_path))
    assert out["steps"]["pay"]["paid"] and out["steps"]["commit"]["committed"]
    assert w.chain.balances[w.ck(rich_enough)] == ED


# ----------------------------------------------------------------- round / deadline
async def test_commit_refused_when_deadline_too_close(world, tmp_path):
    w = world
    opened = await open_round(w)
    A = w.miners["A"]
    ms = MinerService(w.chain, w.cfg(), A)
    await ms.pay()
    margin = int(w.cfg().get("rounds.commit_margin_blocks"))
    w.chain.head = opened["commit_deadline"] - margin + 1  # margin - 1 blocks left
    w.chain.blocks.setdefault(w.chain.head, [])
    with pytest.raises(NotReady) as ei:
        await ms.commit(bundle(tmp_path))
    assert ei.value.code == "DEADLINE_TOO_CLOSE" and ei.value.exit_code == 3
    assert not commit_calls(w.chain)
    assert len(transfer_calls(w.chain)) == 1


async def test_commit_allowed_with_exactly_margin_left(world, tmp_path):
    w = world
    opened = await open_round(w)
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    await ms.pay()
    margin = int(w.cfg().get("rounds.commit_margin_blocks"))
    w.chain.advance(opened["commit_deadline"] - margin - w.chain.head)
    out = await ms.commit(bundle(tmp_path))
    assert out["committed"] and out["commit_block"] <= opened["commit_deadline"]


async def test_pay_refused_after_deadline_passed(world, tmp_path):
    w = world
    opened = await open_round(w)
    w.chain.advance(opened["commit_deadline"] - w.chain.head + 3)
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    with pytest.raises(NotReady) as ei:
        await ms.submit(bundle(tmp_path))
    assert ei.value.code == "DEADLINE_TOO_CLOSE"
    assert not w.chain.calls


async def test_round_created_but_not_open(world, tmp_path):
    w = world
    await w.service().create_round("test")
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    with pytest.raises(NotReady) as ei:
        await ms.submit(bundle(tmp_path))
    assert ei.value.code == "ROUND_NOT_OPEN" and ei.value.exit_code == 3
    assert not w.chain.calls


async def test_no_round_at_all_is_not_ready(world, tmp_path):
    w = world
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    with pytest.raises(NotReady) as ei:
        await ms.submit(bundle(tmp_path))
    assert ei.value.code == "ROUND_NOT_FOUND"
    assert not w.chain.calls


async def test_commit_without_payment_is_not_ready(world, tmp_path):
    w = world
    await open_round(w)
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    with pytest.raises(NotReady) as ei:
        await ms.commit(bundle(tmp_path))
    assert ei.value.code == "NOT_PAID"
    assert not w.chain.calls


async def test_commit_with_bad_manual_ref(world, tmp_path):
    w = world
    await open_round(w)
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    with pytest.raises(ConfigError) as ei:
        await ms.commit(bundle(tmp_path), pay_ref="not-a-ref")
    assert ei.value.code == "BAD_REF"
    assert not w.chain.calls


async def test_missing_bundle_file(world, tmp_path):
    w = world
    await open_round(w)
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    with pytest.raises(ConfigError) as ei:
        await ms.submit(tmp_path / "nope.tar")
    assert ei.value.code == "BUNDLE_NOT_FOUND"
    assert not w.chain.calls


# ----------------------------------------------------------------- dry run
async def test_dry_run_writes_nothing(world, tmp_path):
    w = world
    await open_round(w)
    A = w.miners["A"]
    ms = MinerService(w.chain, w.cfg(), A, dry_run=True)
    before = dict(w.chain.balances)
    out = await ms.submit(bundle(tmp_path))
    assert out["dry_run"]
    assert out["steps"]["pay"]["dry_run"] and not out["steps"]["pay"]["paid"]
    assert out["steps"]["pay"]["needed_rao"] == FEE + TX_FEE + ED
    assert "skipped" in out["steps"]["commit"]
    assert not w.chain.calls and w.chain.balances == before
    assert not ms.state_path(out["round_id"]).exists()
    assert not (w.cfg().home / "miner").exists()


async def test_dry_run_after_paying_previews_commit_without_writing(world, tmp_path):
    w = world
    await open_round(w)
    A = w.miners["A"]
    f = bundle(tmp_path)
    real = MinerService(w.chain, w.cfg(), A)
    paid = await real.pay()
    path = real.state_path(paid["round_id"])
    snapshot = path.read_text()

    out = await MinerService(w.chain, w.cfg(), A, dry_run=True).submit(f)
    com = out["steps"]["commit"]
    assert com["dry_run"] and not com["committed"] and com["payload"].startswith("n1|")
    assert path.read_text() == snapshot
    assert len(transfer_calls(w.chain)) == 1 and not commit_calls(w.chain)


async def test_dry_run_with_reusable_payment_does_not_record_it(world, tmp_path):
    w = world
    await open_round(w)
    A = w.miners["A"]
    real = MinerService(w.chain, w.cfg(), A)
    paid = await real.pay()
    await w.watcher().tick()
    real.state_path(paid["round_id"]).unlink()

    out = await MinerService(w.chain, w.cfg(), A, dry_run=True, ask=Asker(True)).submit(bundle(tmp_path))
    assert out["steps"]["pay"]["would_reuse"] == paid["pay_ref"]
    assert not real.state_path(paid["round_id"]).exists()
    assert len(transfer_calls(w.chain)) == 1 and not commit_calls(w.chain)


# ----------------------------------------------------------------- target
async def test_target_mismatch_rejected_before_any_write(world, tmp_path):
    w = world
    await open_round(w)
    evil = fake_ss58("someone-else")
    ms = MinerService(w.chain, w.cfg(target=evil), w.miners["A"])
    with pytest.raises(Rejected) as ei:
        await ms.submit(bundle(tmp_path))
    assert ei.value.code == "TARGET_MISMATCH" and ei.value.exit_code == 4
    assert not w.chain.calls
    assert not (w.cfg().home / "miner").exists()


# ----------------------------------------------------------------- sibling hotkeys
async def test_sibling_hotkey_does_not_reuse_payment_referenced_on_chain(world, tmp_path):
    """Owner API path: the sibling runs from another machine (no local state files)."""
    w = world
    await open_round(w)
    A = w.miners["A"]
    A2 = w.chain.wallet("minerA", "second")
    assert w.ck(A2) == w.ck(A) and w.hk(A2) != w.hk(A)
    w.chain.register(NETUID, A2)
    f = bundle(tmp_path)

    a = await MinerService(w.chain, w.cfg(), A).submit(f)
    await w.watcher().tick()  # sees the payment and A's commitment referencing it

    ask = Asker(True)
    b = await MinerService(w.chain, w.cfg(home=str(tmp_path / "other")), A2, ask=ask).submit(f)
    assert not ask.questions
    assert b["steps"]["pay"]["source"] == "paid"
    assert b["steps"]["pay"]["pay_ref"] != a["steps"]["pay"]["pay_ref"]
    assert len(landed_transfers(w.chain)) == 2

    w.chain.advance(25)
    await w.watcher().tick()
    v = await w.service().verify_round(None, "test")
    assert {s["status"] for s in v["submissions"]} == {"accepted"}, v


async def test_sibling_hotkey_does_not_reuse_payment_in_local_state(world, tmp_path):
    """Local path: the watcher saw A's payment but not yet a commitment for it."""
    w = world
    await open_round(w)
    A = w.miners["A"]
    A2 = w.chain.wallet("minerA", "second")
    w.chain.register(NETUID, A2)
    a = await MinerService(w.chain, w.cfg(), A).pay()
    await w.watcher().tick()

    ask = Asker(True)
    b = await MinerService(w.chain, w.cfg(), A2, ask=ask).pay()
    assert not ask.questions
    assert b["source"] == "paid" and b["pay_ref"] != a["pay_ref"]


# ----------------------------------------------------------------- bundle change
async def test_changing_bundle_after_commit_with_same_payment_is_refused(world, tmp_path):
    """The owner binds a pay ref to the first commit naming it: no free bundle swap."""
    w = world
    await open_round(w)
    A = w.miners["A"]
    f = bundle(tmp_path, b"v1")
    first = await MinerService(w.chain, w.cfg(), A).submit(f)
    f.write_bytes(b"v2")
    with pytest.raises(Rejected) as ei:
        await MinerService(w.chain, w.cfg(), A).submit(f)
    assert ei.value.code == "PAY_REF_ALREADY_COMMITTED"
    assert ei.value.details["committed_hash"] == first["commit_hash"]
    assert len(transfer_calls(w.chain)) == 1 and len(commit_calls(w.chain)) == 1
    dec = codec.decode(w.chain.commit_store[(NETUID, w.hk(A))][1])
    assert dec.commit_hash == first["commit_hash"]

    # Back to the committed bundle: its nonce is kept, so this is a no-op, not a refusal.
    f.write_bytes(b"v1")
    again = await MinerService(w.chain, w.cfg(), A).submit(f)
    assert again["commit_hash"] == first["commit_hash"]
    assert not again["steps"]["commit"]["changed"] and len(commit_calls(w.chain)) == 1


async def test_recommit_refused_from_chain_when_state_has_no_commit(world, tmp_path):
    """Another machine committed with this payment: the chain's commitment is checked too."""
    w = world
    await open_round(w)
    A = w.miners["A"]
    f = bundle(tmp_path, b"v1")
    first = await MinerService(w.chain, w.cfg(), A).submit(f)
    f.write_bytes(b"v2")
    other = MinerService(w.chain, w.cfg(home=str(tmp_path / "other")), A)
    with pytest.raises(Rejected) as ei:
        await other.commit(f, pay_ref=first["steps"]["pay"]["pay_ref"])
    assert ei.value.code == "PAY_REF_ALREADY_COMMITTED"
    assert len(commit_calls(w.chain)) == 1


async def test_changing_bundle_with_a_new_payment_commits(world, tmp_path):
    w = world
    opened = await open_round(w)
    A = w.miners["A"]
    f = bundle(tmp_path, b"v1")
    first = await MinerService(w.chain, w.cfg(), A).submit(f)
    res = await w.chain.transfer(A, w.cfg().target, FEE, max_spend_rao=10 * FEE)
    new_ref = f"{res.block}-{res.xt_index}"
    f.write_bytes(b"v2")
    out = await MinerService(w.chain, w.cfg(), A).commit(f, pay_ref=new_ref)
    assert out["changed"] and out["pay_ref"] == new_ref and out["commit_hash"] != first["commit_hash"]

    w.chain.advance(opened["commit_deadline"] - w.chain.head + 1)
    await w.watcher().tick()
    v = await w.service().verify_round(None, "test")
    (sub,) = v["submissions"]
    assert sub["status"] == "accepted" and sub["pay_ref"] == new_ref


# ----------------------------------------------------------------- status
async def test_status_merges_local_state_and_owner_view(world, tmp_path):
    w = world
    opened = await open_round(w)
    A = w.miners["A"]
    ms = MinerService(w.chain, w.cfg(), A)

    s0 = await ms.status()
    assert s0["local"] is None and s0["owner"]["status"] == "none"
    assert s0["round_phase"] == "open" and s0["commit_deadline"] == opened["commit_deadline"]

    out = await ms.submit(bundle(tmp_path))
    await w.watcher().tick()
    s1 = await ms.status()
    assert s1["hotkey"] == w.hk(A) and s1["round_id"] == out["round_id"]
    assert s1["local"]["steps"] == ["packed", "paid", "committed"]
    assert s1["local"]["pay_ref"] == out["steps"]["pay"]["pay_ref"]
    assert s1["owner"]["status"] == "pending"
    assert s1["owner"]["payload"] == out["steps"]["commit"]["payload"]


async def test_state_file_of_another_hotkey_is_refused(world, tmp_path):
    w = world
    await open_round(w)
    A, B = w.miners["A"], w.miners["B"]
    ma = MinerService(w.chain, w.cfg(), A)
    paid = await ma.pay()
    mb = MinerService(w.chain, w.cfg(), B)
    mb.state_path(paid["round_id"]).parent.mkdir(parents=True, exist_ok=True)
    mb.state_path(paid["round_id"]).write_text(ma.state_path(paid["round_id"]).read_text())
    with pytest.raises(ConfigError) as ei:
        await mb.pay()
    assert ei.value.code == "STATE_MISMATCH"
    assert len(transfer_calls(w.chain)) == 1


# ----------------------------------------------------------------- owner precheck
async def test_precheck_rate_limited_is_retried_within_the_wait(world, tmp_path, monkeypatch):
    w = world
    await open_round(w)
    A = w.miners["A"]
    ms = MinerService(w.chain, w.cfg(**{"miner.precheck_wait_seconds": 5}), A)
    real = ms.api.precheck
    seen = []

    async def flaky(*a):
        seen.append(a)
        if len(seen) == 1:
            raise ChainFailure("RATE_LIMITED", "owner API: too many prechecks")
        return await real(*a)
    monkeypatch.setattr(ms.api, "precheck", flaky)
    out = await ms.submit(bundle(tmp_path))
    assert out["steps"]["commit"]["committed"] and len(seen) == 2


async def test_precheck_unreachable_refuses_the_commit(world, tmp_path, monkeypatch):
    w = world
    await open_round(w)
    A = w.miners["A"]
    ms = MinerService(w.chain, w.cfg(), A)

    async def down(*a):
        raise ChainFailure("API_UNREACHABLE", "owner API unreachable")
    monkeypatch.setattr(ms.api, "precheck", down)
    with pytest.raises(ChainFailure) as ei:
        await ms.submit(bundle(tmp_path))
    assert ei.value.code == "API_UNREACHABLE"
    assert commit_calls(w.chain) == [] and len(transfer_calls(w.chain)) == 1  # paid, not committed


async def test_precheck_refuses_another_coldkeys_payment(world, tmp_path):
    w = world
    await open_round(w)
    A, B = w.miners["A"], w.miners["B"]
    a = await MinerService(w.chain, w.cfg(), A).submit(bundle(tmp_path))
    with pytest.raises(Rejected) as ei:
        await MinerService(w.chain, w.cfg(), B).commit(bundle(tmp_path), pay_ref=a["steps"]["pay"]["pay_ref"])
    assert ei.value.code == "PAYMENT_WRONG_SENDER"
    assert len(commit_calls(w.chain)) == 1
