"""Payment verification: core/payments.classify()+verify() and OwnerService.verify_round on the FakeChain.

Covers every rejection reason in `core.payments.REASONS`, plus PAYLOAD_INVALID and
WRONG_ROUND from the owner service, the commit-selection rule, the pruned-state
owner fallback, payment reuse across rounds and cancel releasing payments.
"""

from __future__ import annotations

import pytest

from niome_subnet.core import codec, payments
from niome_subnet.core.chain import Event, Extrinsic
from niome_subnet.core.codec import PayRef
from niome_subnet.core.payments import ExtrinsicRecord, classify
from niome_subnet.errors import NotReady
from niome_subnet.owner import service as service_mod

from .conftest import NETUID, TAO
from .fakechain import fake_ss58

HASH = "ab" * 32
HASH2 = "cd" * 32
MAX_SPEND = 10**12


# ----------------------------------------------------------------------------- helpers
async def start_round(w):
    svc = w.service()
    await svc.create_round("test")
    opened = await svc.open_round(None, "test")
    return svc, opened


async def pay(w, wallet, amount: int = TAO, dest: str | None = None) -> PayRef:
    res = await w.chain.transfer(wallet, dest or w.cfg().target, amount, max_spend_rao=MAX_SPEND)
    assert res.ok, res
    return PayRef(res.block, res.xt_index)


async def commit(w, wallet, round_id: str, ref: PayRef | str, *, payload: str | None = None,
                 commit_hash: str = HASH):
    if payload is None:
        ref = ref if isinstance(ref, PayRef) else PayRef.parse(ref)
        payload = codec.encode(round_id, commit_hash, ref)
    res = await w.chain.commit(wallet, NETUID, payload)
    assert res.ok, res
    return res


def raw_commit(w, signer: str, payload: str) -> tuple[int, int]:
    """A set_commitment from any signer (e.g. a hotkey the chain has no owner for)."""
    info = {"fields": [{f"Raw{len(payload)}": "0x" + payload.encode().hex()}]}
    return w.chain.add_extrinsic(signer, "Commitments", "set_commitment", {"netuid": NETUID, "info": info},
                                 [Event("Commitments", "Commitment", {"netuid": NETUID, "who": signer})])


def advance_to(w, block: int) -> None:
    """Advance so that the head is `block` (the next write lands at block + 1)."""
    assert w.chain.head <= block, (w.chain.head, block)
    w.chain.advance(block - w.chain.head)


async def finish_verify(w, svc, opened, round_id: str | None = None) -> dict:
    """Move past the deadline, let the watcher catch up, verify. Returns submissions by hotkey."""
    if w.chain.head <= opened["commit_deadline"]:
        advance_to(w, opened["commit_deadline"] + 1)
    await w.watcher().tick()
    v = await svc.verify_round(round_id, "test")
    by = {s["hotkey"]: s for s in v["submissions"]}
    assert len(by) == len(v["submissions"]), "one submission per hotkey"
    return by


def transfer_x(signer: str, dest: str, amount: int, *, frm: str | None = None, index: int = 1,
               function: str = "transfer_keep_alive", success: bool = True) -> Extrinsic:
    evs = [Event("Balances", "Transfer", {"from": frm or signer, "to": dest, "amount": amount})] if success else []
    evs.append(Event("System", "ExtrinsicSuccess" if success else "ExtrinsicFailed", {}))
    return Extrinsic(index=index, signer=signer, module="Balances", function=function,
                     args={"dest": dest, "value": amount}, events=evs)


TARGET = fake_ss58("target")
PAYER = fake_ss58("payer")
OTHER = fake_ss58("other")


def good_record(**kw) -> ExtrinsicRecord:
    base = dict(block=100, xt_index=1, signer=PAYER, module="Balances", function="transfer_keep_alive",
                success=True, dest=TARGET, amount_rao=TAO)
    base.update(kw)
    return ExtrinsicRecord(**base)


def run_verify(record=None, *, ref=PayRef(100, 1), owner=PAYER, fee=TAO, window=(50, 120), watched=200,
               used_by=None, claimant="r0001:hk", use_default_record=True):
    if record is None and use_default_record:
        record = good_record(block=ref.block, xt_index=ref.xt_index)
    return payments.verify(ref, record=record, owner_coldkey=owner, target=TARGET, fee_rao=fee,
                           window_start=window[0], commit_deadline=window[1], watched_to=watched,
                           used_by=used_by, claimant=claimant)


# ----------------------------------------------------------------------------- classify (pure)
def test_classify_plain_transfer_to_target():
    rec = classify(100, transfer_x(PAYER, TARGET, 3 * TAO), TARGET)
    assert rec is not None
    assert (rec.block, rec.xt_index, rec.signer, rec.dest, rec.amount_rao) == (100, 1, PAYER, TARGET, 3 * TAO)
    assert rec.is_top_level_transfer and rec.success and rec.qualifies


def test_classify_transfer_allow_death_and_multiaddress_dest_qualify():
    x = transfer_x(PAYER, TARGET, TAO, function="transfer_allow_death")
    x.args["dest"] = {"Id": TARGET}
    x.events[0].attrs["to"] = {"Id": TARGET}
    rec = classify(5, x, TARGET)
    assert rec is not None and rec.dest == TARGET and rec.amount_rao == TAO and rec.qualifies


def test_classify_ignores_unrelated_and_unsigned_extrinsics():
    assert classify(1, transfer_x(PAYER, OTHER, TAO), TARGET) is None
    unsigned = transfer_x(PAYER, TARGET, TAO)
    unsigned.signer = None
    assert classify(1, unsigned, TARGET) is None
    ts = Extrinsic(index=0, signer=None, module="Timestamp", function="set", args={},
                   events=[Event("System", "ExtrinsicSuccess", {})])
    assert classify(1, ts, TARGET) is None


def test_classify_counts_only_transfers_from_the_signer():
    # A proxy call: the delegate signs, the real account's funds move to the target.
    x = Extrinsic(index=2, signer=OTHER, module="Proxy", function="proxy",
                  args={"real": PAYER, "call": {"call_module": "Balances", "call_function": "transfer_keep_alive"}},
                  events=[Event("Balances", "Transfer", {"from": PAYER, "to": TARGET, "amount": TAO}),
                          Event("System", "ExtrinsicSuccess", {})])
    rec = classify(9, x, TARGET)
    assert rec is not None  # still recorded: it touches the target
    assert rec.amount_rao == 0 and rec.dest is None and not rec.qualifies


def test_classify_batch_sums_transfers_but_does_not_qualify():
    x = Extrinsic(index=1, signer=PAYER, module="Utility", function="batch_all", args={"calls": []},
                  events=[Event("Balances", "Transfer", {"from": PAYER, "to": TARGET, "amount": TAO}),
                          Event("Balances", "Transfer", {"from": PAYER, "to": TARGET, "amount": TAO}),
                          Event("System", "ExtrinsicSuccess", {})])
    rec = classify(9, x, TARGET)
    assert rec is not None and rec.amount_rao == 2 * TAO
    assert not rec.is_top_level_transfer and not rec.qualifies


def test_classify_failed_transfer_is_recorded_but_not_qualifying():
    rec = classify(9, transfer_x(PAYER, TARGET, TAO, success=False), TARGET)
    assert rec is not None and rec.dest == TARGET and not rec.success and rec.amount_rao == 0
    assert not rec.qualifies


# ----------------------------------------------------------------------------- verify (pure)
def test_verify_accepts_good_payment_and_boundaries():
    assert run_verify().ok
    # Window is inclusive on both ends; fee equal to the amount is enough.
    assert run_verify(ref=PayRef(50, 1)).ok
    assert run_verify(ref=PayRef(120, 1)).ok
    assert run_verify(fee=TAO).ok
    # The same claimant re-verifying its own claimed payment is fine.
    assert run_verify(used_by="r0001:hk", claimant="r0001:hk").ok


@pytest.mark.parametrize("case, kwargs, reason", [
    ("before window", dict(ref=PayRef(49, 1)), payments.OUTSIDE_WINDOW),
    ("after deadline", dict(ref=PayRef(121, 1)), payments.OUTSIDE_WINDOW),
    ("not watched", dict(ref=PayRef(110, 1), watched=109), payments.NOT_FINALIZED),
    ("not found", dict(record=None, use_default_record=False), payments.NOT_FOUND),
    ("batch", dict(record=good_record(module="Utility", function="batch", dest=None)),
     payments.NOT_FREE_TAO_TRANSFER),
    ("stake", dict(record=good_record(module="SubtensorModule", function="add_stake", dest=None)),
     payments.NOT_FREE_TAO_TRANSFER),
    ("transfer_all", dict(record=good_record(function="transfer_all")), payments.NOT_FREE_TAO_TRANSFER),
    ("failed", dict(record=good_record(success=False, amount_rao=0)), payments.FAILED),
    ("wrong dest", dict(record=good_record(dest=OTHER)), payments.WRONG_TARGET),
    ("no amount", dict(record=good_record(amount_rao=0)), payments.WRONG_TARGET),
    ("too small", dict(record=good_record(amount_rao=TAO - 1)), payments.TOO_SMALL),
    ("owner unknown", dict(owner=None), payments.OWNER_UNKNOWN),
    ("wrong sender", dict(owner=OTHER), payments.WRONG_SENDER),
    ("already used", dict(used_by="r0001:other", claimant="r0001:hk"), payments.ALREADY_USED),
    ("used in earlier round", dict(used_by="r0001:hk", claimant="r0002:hk"), payments.ALREADY_USED),
])
def test_verify_rejections(case, kwargs, reason):
    v = run_verify(**kwargs)
    assert not v.ok and v.reason == reason, (case, v)
    assert v.detail


def test_verify_parametrized_cases_cover_every_reason():
    seen = {case[2] for case in test_verify_rejections.pytestmark[0].args[1]}
    assert seen == set(payments.REASONS)


def test_verify_check_order():
    # Outside the window wins over everything else.
    v = run_verify(good_record(module="Utility", success=False), ref=PayRef(10, 1), owner=None, used_by="x")
    assert v.reason == payments.OUTSIDE_WINDOW
    # A failed batch is reported as not a free-TAO transfer.
    assert run_verify(good_record(module="Utility", function="batch", success=False)).reason \
        == payments.NOT_FREE_TAO_TRANSFER
    # Too small is reported before the sender check.
    assert run_verify(good_record(amount_rao=1), owner=OTHER).reason == payments.TOO_SMALL


# ----------------------------------------------------------------------------- end to end: accepted
async def test_accepted_payment_is_claimed(world):
    w = world
    A = w.miners["A"]
    svc, o = await start_round(w)
    ref = await pay(w, A)
    await commit(w, A, o["round_id"], ref)
    by = await finish_verify(w, svc, o)
    s = by[w.hk(A)]
    assert s["status"] == "accepted" and s["reason"] is None and s["pay_ref"] == str(ref)
    pay_row = w.db.payment(ref.block, ref.xt_index)
    assert pay_row["used_by"] == f"{o['round_id']}:{w.hk(A)}"
    assert pay_row["from_coldkey"] == w.ck(A) and pay_row["amount"] == TAO
    # Re-verifying the same submission keeps it accepted (same claimant).
    again = await svc.reverify(None, w.hk(A))
    assert again["status"] == "accepted", again


async def test_payment_at_window_start_and_deadline_boundaries(world):
    w = world
    A, B = w.miners["A"], w.miners["B"]
    ref_a = await pay(w, A)  # lands at the current head ...
    svc = w.service()
    created = await svc.create_round("test")  # ... which becomes window_start
    assert created["contract"]["window_start"] == ref_a.block
    o = await svc.open_round(None, "test")
    d = o["commit_deadline"]
    await commit(w, A, o["round_id"], ref_a)
    # B commits first to a payment that will land exactly at the deadline block.
    advance_to(w, d - 3)
    await commit(w, B, o["round_id"], PayRef(d, 1))
    advance_to(w, d - 1)
    ref_b = await pay(w, B)
    assert ref_b == PayRef(d, 1)
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["status"] == "accepted", by[w.hk(A)]
    assert by[w.hk(B)]["status"] == "accepted", by[w.hk(B)]


# ----------------------------------------------------------------------------- end to end: rejections
async def test_payment_before_window_start(world):
    w = world
    A = w.miners["A"]
    ref = await pay(w, A)
    w.chain.advance(1)
    svc, o = await start_round(w)
    assert o["open_block"] > ref.block
    await commit(w, A, o["round_id"], ref)
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["reason"] == payments.OUTSIDE_WINDOW
    assert w.db.payment(ref.block, ref.xt_index)["used_by"] is None


async def test_payment_after_commit_deadline(world):
    w = world
    A = w.miners["A"]
    svc, o = await start_round(w)
    d = o["commit_deadline"]
    late = PayRef(d + 5, 1)
    await commit(w, A, o["round_id"], late)  # commit in time, pointing at a later payment
    advance_to(w, d + 4)
    assert await pay(w, A) == late  # a real, qualifying payment exists at the ref
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["reason"] == payments.OUTSIDE_WINDOW
    assert w.db.payment(late.block, late.xt_index)["used_by"] is None


async def test_verify_waits_until_deadline_is_finalized_and_watched(world):
    w = world
    A = w.miners["A"]
    svc, o = await start_round(w)
    ref = await pay(w, A)
    await commit(w, A, o["round_id"], ref)
    d = o["commit_deadline"]
    advance_to(w, d + 1)
    # Watcher has not caught up.
    with pytest.raises(NotReady) as e:
        await svc.verify_round(None, "test")
    assert e.value.code == "WAITING_FOR_FINALIZATION"
    # Watcher is caught up with the finalized head, but finality lags behind the deadline.
    w.chain.finality_lag = 5
    await w.watcher().tick()
    assert w.db.watched_to() == d - 4
    with pytest.raises(NotReady):
        await svc.verify_round(None, "test")
    assert w.db.round(o["round_id"])["phase"] == "open"
    w.chain.finality_lag = 0
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["status"] == "accepted"


async def test_payment_not_found(world):
    w = world
    A = w.miners["A"]
    svc, o = await start_round(w)
    w.chain.advance(2)
    await commit(w, A, o["round_id"], PayRef(o["open_block"] + 1, 1))  # empty block
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["reason"] == payments.NOT_FOUND


async def test_batch_wrapped_transfer_rejected(world):
    w = world
    A = w.miners["A"]
    target = w.cfg().target
    svc, o = await start_round(w)
    blk, idx = w.chain.add_extrinsic(
        w.ck(A), "Utility", "batch",
        {"calls": [{"call_module": "Balances", "call_function": "transfer_keep_alive",
                    "call_args": {"dest": target, "value": TAO}}]},
        [Event("Balances", "Transfer", {"from": w.ck(A), "to": target, "amount": TAO}),
         Event("Utility", "BatchCompleted", {})])
    await commit(w, A, o["round_id"], PayRef(blk, idx))
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["reason"] == payments.NOT_FREE_TAO_TRANSFER
    # The watcher recorded the extrinsic but not as a usable payment.
    rec = w.db.get_extrinsic(blk, idx)
    assert rec is not None and rec.module == "Utility" and rec.amount_rao == TAO
    assert w.db.payment(blk, idx) is None


async def test_proxied_transfer_rejected(world):
    w = world
    A, B = w.miners["A"], w.miners["B"]
    target = w.cfg().target
    svc, o = await start_round(w)
    # B's coldkey is a proxy for A's coldkey and moves A's funds to the target.
    blk, idx = w.chain.add_extrinsic(
        w.ck(B), "Proxy", "proxy",
        {"real": w.ck(A), "force_proxy_type": None,
         "call": {"call_module": "Balances", "call_function": "transfer_keep_alive",
                  "call_args": {"dest": target, "value": TAO}}},
        [Event("Balances", "Transfer", {"from": w.ck(A), "to": target, "amount": TAO}),
         Event("Proxy", "ProxyExecuted", {"result": "Ok"})])
    await commit(w, A, o["round_id"], PayRef(blk, idx))
    await commit(w, B, o["round_id"], PayRef(blk, idx))
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["reason"] == payments.NOT_FREE_TAO_TRANSFER
    assert by[w.hk(B)]["reason"] == payments.NOT_FREE_TAO_TRANSFER
    assert w.db.payment(blk, idx) is None


async def test_proxied_transfer_signed_by_payer_itself_rejected(world):
    # Even when the miner's own coldkey signs the Proxy.proxy call, it is not top level.
    w = world
    A = w.miners["A"]
    target = w.cfg().target
    svc, o = await start_round(w)
    blk, idx = w.chain.add_extrinsic(
        w.ck(A), "Proxy", "proxy", {"real": w.ck(A), "call": {}},
        [Event("Balances", "Transfer", {"from": w.ck(A), "to": target, "amount": TAO})])
    await commit(w, A, o["round_id"], PayRef(blk, idx))
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["reason"] == payments.NOT_FREE_TAO_TRANSFER


async def test_stake_call_rejected(world):
    w = world
    A, B = w.miners["A"], w.miners["B"]
    target = w.cfg().target
    svc, o = await start_round(w)
    # A stake call that moves free TAO into the target account as part of its effects.
    blk_a, idx_a = w.chain.add_extrinsic(
        w.ck(A), "SubtensorModule", "add_stake",
        {"hotkey": w.hk(A), "netuid": NETUID, "amount_staked": TAO},
        [Event("Balances", "Transfer", {"from": w.ck(A), "to": target, "amount": TAO}),
         Event("SubtensorModule", "StakeAdded", {})])
    # A stake transfer to the target coldkey: no free TAO moves at all.
    blk_b, idx_b = w.chain.add_extrinsic(
        w.ck(B), "SubtensorModule", "transfer_stake",
        {"destination_coldkey": target, "hotkey": w.hk(B), "origin_netuid": 0, "destination_netuid": 0,
         "alpha_amount": TAO},
        [Event("SubtensorModule", "StakeTransferred", {})])
    await commit(w, A, o["round_id"], PayRef(blk_a, idx_a))
    await commit(w, B, o["round_id"], PayRef(blk_b, idx_b))
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["reason"] == payments.NOT_FREE_TAO_TRANSFER
    # The watcher only records extrinsics that move free TAO to the target, so a pure stake
    # transfer is not even seen as touching it.
    assert by[w.hk(B)]["status"] == "rejected"
    assert by[w.hk(B)]["reason"] == payments.NOT_FOUND
    assert w.db.payment(blk_a, idx_a) is None and w.db.payment(blk_b, idx_b) is None


async def test_failed_transfer_rejected(world):
    w = world
    A = w.miners["A"]
    target = w.cfg().target
    svc, o = await start_round(w)
    blk, idx = w.chain.add_extrinsic(w.ck(A), "Balances", "transfer_keep_alive", {"dest": target, "value": TAO},
                                     [], success=False)
    await commit(w, A, o["round_id"], PayRef(blk, idx))
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["reason"] == payments.FAILED
    assert w.db.payment(blk, idx) is None


async def test_transfer_to_wrong_target_rejected(world):
    w = world
    A, B = w.miners["A"], w.miners["B"]
    target = w.cfg().target
    svc, o = await start_round(w)
    # A plain transfer to someone else: the watcher never sees it as touching the target.
    ref_a = await pay(w, A, dest=fake_ss58("elsewhere"))
    # A transfer whose call `dest` is another account, although an event credits the target.
    blk, idx = w.chain.add_extrinsic(
        w.ck(B), "Balances", "transfer_allow_death", {"dest": fake_ss58("elsewhere"), "value": TAO},
        [Event("Balances", "Transfer", {"from": w.ck(B), "to": fake_ss58("elsewhere"), "amount": TAO}),
         Event("Balances", "Transfer", {"from": w.ck(B), "to": target, "amount": TAO})])
    await commit(w, A, o["round_id"], ref_a)
    await commit(w, B, o["round_id"], PayRef(blk, idx))
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["status"] == "rejected" and by[w.hk(A)]["reason"] == payments.NOT_FOUND
    assert by[w.hk(B)]["reason"] == payments.WRONG_TARGET


async def test_transfer_to_target_without_transfer_event_is_wrong_target(world):
    w = world
    A = w.miners["A"]
    target = w.cfg().target
    svc, o = await start_round(w)
    blk, idx = w.chain.add_extrinsic(w.ck(A), "Balances", "transfer_keep_alive", {"dest": target, "value": TAO},
                                     [])  # succeeded but no Balances.Transfer event
    await commit(w, A, o["round_id"], PayRef(blk, idx))
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["reason"] == payments.WRONG_TARGET


async def test_payment_too_small(world):
    w = world
    A, B = w.miners["A"], w.miners["B"]
    svc, o = await start_round(w)
    small = await pay(w, A, amount=TAO - 1)
    exact = await pay(w, B, amount=TAO)
    await commit(w, A, o["round_id"], small)
    await commit(w, B, o["round_id"], exact)
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["reason"] == payments.TOO_SMALL
    assert by[w.hk(B)]["status"] == "accepted"


async def test_another_coldkeys_payment_is_wrong_sender_and_does_not_block_the_payer(world):
    w = world
    A, B = w.miners["A"], w.miners["B"]
    svc, o = await start_round(w)
    ref = await pay(w, A)
    await commit(w, B, o["round_id"], ref)  # B commits first with A's payment
    await commit(w, A, o["round_id"], ref)
    by = await finish_verify(w, svc, o)
    assert by[w.hk(B)]["reason"] == payments.WRONG_SENDER
    assert by[w.hk(A)]["status"] == "accepted"
    assert w.db.payment(ref.block, ref.xt_index)["used_by"] == f"{o['round_id']}:{w.hk(A)}"


async def test_owner_unknown(world):
    w = world
    A = w.miners["A"]
    svc, o = await start_round(w)
    ref = await pay(w, A)
    stranger = fake_ss58("hot:stranger")  # a hotkey the chain has no owner record for
    raw_commit(w, stranger, codec.encode(o["round_id"], HASH, ref))
    by = await finish_verify(w, svc, o)
    assert by[stranger]["reason"] == payments.OWNER_UNKNOWN
    assert w.db.payment(ref.block, ref.xt_index)["used_by"] is None


async def test_same_coldkey_two_hotkeys_earlier_commit_wins(world):
    w = world
    A = w.miners["A"]
    A2 = w.chain.wallet("minerA", "second")
    w.chain.register(NETUID, A2)
    assert w.ck(A2) == w.ck(A) and w.hk(A2) != w.hk(A)
    svc, o = await start_round(w)
    ref = await pay(w, A)
    await commit(w, A2, o["round_id"], ref)  # the second hotkey commits first
    await commit(w, A, o["round_id"], ref)
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A2)]["status"] == "accepted"
    assert by[w.hk(A)]["reason"] == payments.ALREADY_USED
    assert w.db.payment(ref.block, ref.xt_index)["used_by"] == f"{o['round_id']}:{w.hk(A2)}"


async def test_payload_invalid_and_wrong_round(world):
    w = world
    A, B, C = (w.miners[k] for k in "ABC")
    svc, o = await start_round(w)
    ref_a = await pay(w, A)
    ref_b = await pay(w, B)
    await commit(w, A, o["round_id"], ref_a, payload="hello world")
    await commit(w, B, "r0009", ref_b)
    await commit(w, C, o["round_id"], None, payload=f"n1|{o['round_id']}|{HASH.upper()}|{ref_a}")
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["reason"] == service_mod.PAYLOAD_INVALID
    assert by[w.hk(B)]["reason"] == service_mod.WRONG_ROUND
    assert by[w.hk(C)]["reason"] == service_mod.PAYLOAD_INVALID
    # Rejected payloads claim nothing.
    assert w.db.payment(ref_a.block, ref_a.xt_index)["used_by"] is None
    assert w.db.payment(ref_b.block, ref_b.xt_index)["used_by"] is None


# ----------------------------------------------------------------------------- commit selection (first commit per pay ref)
async def test_latest_commit_before_deadline_counts(world):
    w = world
    A, B = w.miners["A"], w.miners["B"]
    svc, o = await start_round(w)
    ref_a = await pay(w, A)
    ref_b = await pay(w, B)
    # A: bad ref first, then a good re-commit -> accepted.
    await commit(w, A, o["round_id"], PayRef(ref_a.block, 9))
    good_a = await commit(w, A, o["round_id"], ref_a, commit_hash=HASH2)
    # B: good first, then a bad re-commit -> the bad one replaces it.
    await commit(w, B, o["round_id"], ref_b)
    bad_b = await commit(w, B, o["round_id"], PayRef(ref_b.block, 9))
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["status"] == "accepted" and by[w.hk(A)]["block"] == good_a.block
    assert w.db.commitment(o["round_id"], w.hk(A))["commit_hash"] == HASH2
    assert by[w.hk(B)]["reason"] == payments.NOT_FOUND and by[w.hk(B)]["block"] == bad_b.block
    # B's good payment was not consumed by the replaced commit.
    assert w.db.payment(ref_b.block, ref_b.xt_index)["used_by"] is None


async def test_recommit_with_same_pay_ref_is_ignored_first_commit_counts(world):
    w = world
    A = w.miners["A"]
    svc, o = await start_round(w)
    ref = await pay(w, A)
    first = await commit(w, A, o["round_id"], ref)
    second = await commit(w, A, o["round_id"], ref, commit_hash=HASH2)  # swap the bundle, same payment
    w.chain.advance(1)
    await w.watcher().tick()
    pending = svc.submission_view(o["round_id"], w.hk(A))
    assert pending["status"] == "pending" and pending["block"] == first.block
    assert f"{second.block}-{second.xt_index}" in pending["detail"]
    by = await finish_verify(w, svc, o)
    sub = by[w.hk(A)]
    assert sub["status"] == "accepted" and sub["block"] == first.block
    assert "ignored re-commit" in sub["detail"]
    assert w.db.commitment(o["round_id"], w.hk(A))["commit_hash"] == HASH


async def test_recommit_cannot_hand_payment_to_a_sibling_hotkey(world):
    """A commits, sibling A2 commits the same ref, A re-commits: A's first commit keeps the payment."""
    w = world
    A = w.miners["A"]
    A2 = w.chain.wallet("minerA", "second")
    w.chain.register(NETUID, A2)
    svc, o = await start_round(w)
    ref = await pay(w, A)
    first = await commit(w, A, o["round_id"], ref)
    await commit(w, A2, o["round_id"], ref, commit_hash=HASH2)
    await commit(w, A, o["round_id"], ref, commit_hash=HASH2)
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["status"] == "accepted" and by[w.hk(A)]["block"] == first.block
    assert by[w.hk(A2)]["reason"] == payments.ALREADY_USED
    assert w.db.payment(ref.block, ref.xt_index)["used_by"] == f"{o['round_id']}:{w.hk(A)}"


async def test_recommit_with_new_payment_replaces_the_submission(world):
    w = world
    A = w.miners["A"]
    svc, o = await start_round(w)
    ref1 = await pay(w, A)
    await commit(w, A, o["round_id"], ref1)
    ref2 = await pay(w, A)
    new = await commit(w, A, o["round_id"], ref2, commit_hash=HASH2)
    await commit(w, A, o["round_id"], ref1, commit_hash=HASH)  # back to the first ref: ignored
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["status"] == "accepted" and by[w.hk(A)]["block"] == new.block
    assert w.db.commitment(o["round_id"], w.hk(A))["pay_ref"] == str(ref2)
    assert w.db.payment(ref1.block, ref1.xt_index)["used_by"] is None


async def test_commit_after_deadline_and_before_open_ignored(world):
    w = world
    A, B, C = (w.miners[k] for k in "ABC")
    svc = w.service()
    await svc.create_round("test")
    ref_c = await pay(w, C)
    early = await commit(w, C, "r0001", ref_c)  # before the round opens
    w.chain.advance(1)
    o = await svc.open_round(None, "test")
    assert early.block < o["open_block"]
    ref_a = await pay(w, A)
    in_time = await commit(w, A, o["round_id"], ref_a)
    d = o["commit_deadline"]
    advance_to(w, d)
    await commit(w, A, o["round_id"], PayRef(ref_a.block, 9))  # lands at d + 1: too late
    ref_b = await pay(w, B)
    await commit(w, B, o["round_id"], ref_b)  # B only commits after the deadline
    by = await finish_verify(w, svc, o)
    assert set(by) == {w.hk(A)}
    assert by[w.hk(A)]["status"] == "accepted" and by[w.hk(A)]["block"] == in_time.block


# ----------------------------------------------------------------------------- owner history / pruning
async def test_owner_at_pay_block_is_used_not_current_owner(world):
    w = world
    A = w.miners["A"]
    svc, o = await start_round(w)
    ref = await pay(w, A)
    await commit(w, A, o["round_id"], ref)
    advance_to(w, o["commit_deadline"] + 1)
    await w.watcher().tick()
    new_ck = fake_ss58("cold:buyer")
    w.chain.set_owner(w.hk(A), new_ck)  # hotkey sold after the commit
    w.chain.advance(1)
    assert await w.chain.hotkey_owner(w.hk(A)) == new_ck
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["status"] == "accepted", by[w.hk(A)]


async def test_pruned_state_falls_back_to_owner_recorded_at_commit(world):
    w = world
    A = w.miners["A"]
    svc, o = await start_round(w)
    ref = await pay(w, A)
    await commit(w, A, o["round_id"], ref)
    advance_to(w, o["commit_deadline"] + 1)
    await w.watcher().tick()  # records the owner at commit while the state is fresh
    new_ck = fake_ss58("cold:buyer")
    w.chain.set_owner(w.hk(A), new_ck)
    w.chain.advance(60)
    await w.watcher().tick()
    w.chain.prune_depth = 30
    from niome_subnet.core.chain import StateUnavailable
    with pytest.raises(StateUnavailable):
        await w.chain.hotkey_owner(w.hk(A), block=ref.block)
    assert await w.chain.hotkey_owner(w.hk(A)) == new_ck  # current owner differs from the payer
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A)]["status"] == "accepted", by[w.hk(A)]


async def test_pruned_state_fallback_still_rejects_another_coldkeys_payment(world):
    w = world
    A, B = w.miners["A"], w.miners["B"]
    svc, o = await start_round(w)
    ref = await pay(w, A)
    await commit(w, B, o["round_id"], ref)
    advance_to(w, o["commit_deadline"] + 1)
    await w.watcher().tick()
    w.chain.advance(60)
    w.chain.prune_depth = 30
    by = await finish_verify(w, svc, o)
    assert by[w.hk(B)]["reason"] == payments.WRONG_SENDER


async def test_hotkey_created_after_payment_uses_commit_owner(world):
    # The coldkey pays first, then creates and registers a new hotkey and commits from it.
    w = world
    svc, o = await start_round(w)
    A = w.miners["A"]
    ref = await pay(w, A)
    w.chain.advance(1)
    A3 = w.chain.wallet("minerA", "fresh")
    w.chain.register(NETUID, A3)
    assert await w.chain.hotkey_owner(w.hk(A3), block=ref.block) is None
    await commit(w, A3, o["round_id"], ref)
    by = await finish_verify(w, svc, o)
    assert by[w.hk(A3)]["status"] == "accepted", by[w.hk(A3)]


# ----------------------------------------------------------------------------- reuse across rounds / cancel
async def _close(w, svc):
    await svc.evaluate_round(None, "test")
    await svc.score_round(None, "test")
    return await svc.close_round(None, "test")


async def test_payment_reuse_across_rounds_rejected(world):
    w = world
    A = w.miners["A"]
    svc, o1 = await start_round(w)
    d = o1["commit_deadline"]
    # Commit in time to a payment that lands exactly at the deadline, so round 2's
    # window (starting at round 1's close) still covers the payment block.
    advance_to(w, d - 3)
    await commit(w, A, o1["round_id"], PayRef(d, 1))
    advance_to(w, d - 1)
    ref = await pay(w, A)
    assert ref == PayRef(d, 1)
    await w.watcher().tick()
    v1 = await svc.verify_round(None, "test")
    assert v1["submissions"][0]["status"] == "accepted"
    closed = await _close(w, svc)
    assert closed["close_block"] == d

    await svc.create_round("test")
    o2 = await svc.open_round(None, "test")
    assert w.db.round(o2["round_id"])["window_start"] <= ref.block
    await commit(w, A, o2["round_id"], ref)
    by = await finish_verify(w, svc, o2)
    assert by[w.hk(A)]["reason"] == payments.ALREADY_USED
    assert w.db.payment(ref.block, ref.xt_index)["used_by"] == f"{o1['round_id']}:{w.hk(A)}"


async def test_old_round_payment_outside_next_window(world):
    w = world
    A = w.miners["A"]
    svc, o1 = await start_round(w)
    ref = await pay(w, A)
    await commit(w, A, o1["round_id"], ref)
    by1 = await finish_verify(w, svc, o1)
    assert by1[w.hk(A)]["status"] == "accepted"
    w.set_scores({"*": {w.hk(A): {"short_read": 0.9}}})
    await _close(w, svc)
    w.chain.advance(1)
    await svc.create_round("test")
    o2 = await svc.open_round(None, "test")
    await commit(w, A, o2["round_id"], ref)
    by2 = await finish_verify(w, svc, o2)
    assert by2[w.hk(A)]["reason"] == payments.OUTSIDE_WINDOW


async def test_cancel_round_releases_claimed_payments(world):
    w = world
    A, B = w.miners["A"], w.miners["B"]
    A2 = w.chain.wallet("minerA", "second")
    w.chain.register(NETUID, A2)
    svc, o1 = await start_round(w)
    ref_a = await pay(w, A)
    ref_b = await pay(w, B)
    await commit(w, A, o1["round_id"], ref_a)
    await commit(w, A2, o1["round_id"], ref_a)  # rejected: already used by A
    await commit(w, B, o1["round_id"], ref_b)
    by1 = await finish_verify(w, svc, o1)
    assert by1[w.hk(A)]["status"] == "accepted" and by1[w.hk(B)]["status"] == "accepted"
    assert by1[w.hk(A2)]["reason"] == payments.ALREADY_USED

    res = await svc.cancel_round(None, "test", reason="bad data")
    assert res["phase"] == "cancelled"
    assert w.db.payment(ref_a.block, ref_a.xt_index)["used_by"] is None
    assert w.db.payment(ref_b.block, ref_b.xt_index)["used_by"] is None

    # The next round keeps the cancelled round's window, so both payments can be used again,
    # and by a different hotkey of the same coldkey.
    created = await svc.create_round("test")
    assert created["contract"]["window_start"] == w.db.round(o1["round_id"])["window_start"]
    o2 = await svc.open_round(None, "test")
    await commit(w, A2, o2["round_id"], ref_a)
    await commit(w, B, o2["round_id"], ref_b)
    by2 = await finish_verify(w, svc, o2)
    assert by2[w.hk(A2)]["status"] == "accepted", by2[w.hk(A2)]
    assert by2[w.hk(B)]["status"] == "accepted", by2[w.hk(B)]
    assert w.db.payment(ref_a.block, ref_a.xt_index)["used_by"] == f"{o2['round_id']}:{w.hk(A2)}"


async def test_cancel_does_not_release_payment_held_by_another_round(world):
    # A cancelled round's rejected ALREADY_USED commit must not free the holder's claim.
    w = world
    A = w.miners["A"]
    A2 = w.chain.wallet("minerA", "second")
    w.chain.register(NETUID, A2)
    svc, o1 = await start_round(w)
    d = o1["commit_deadline"]
    advance_to(w, d - 3)
    await commit(w, A, o1["round_id"], PayRef(d, 1))
    advance_to(w, d - 1)
    ref = await pay(w, A)
    await w.watcher().tick()
    await svc.verify_round(None, "test")
    await _close(w, svc)
    await svc.create_round("test")
    o2 = await svc.open_round(None, "test")
    await commit(w, A2, o2["round_id"], ref)
    by2 = await finish_verify(w, svc, o2)
    assert by2[w.hk(A2)]["reason"] == payments.ALREADY_USED
    await svc.cancel_round(None, "test")
    assert w.db.payment(ref.block, ref.xt_index)["used_by"] == f"{o1['round_id']}:{w.hk(A)}"
