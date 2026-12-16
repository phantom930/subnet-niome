"""Regression tests for the review fixes: miner trust in the owner API, the
payment marker, late commits, owner --dry-run, round contracts and weights
never set before (last_update == 0)."""

from __future__ import annotations

import json

import pytest

from niome_subnet.config import PAY_ERA_BLOCKS, PAY_IN_FLIGHT_BLOCKS
from niome_subnet.core.chain import TxResult
from niome_subnet.errors import ChainFailure, ConfigError, NiomeError, NotReady, Rejected
from niome_subnet.miner.submit import IN_FLIGHT_BLOCKS, MinerService
from niome_subnet.owner.service import OwnerService
from niome_subnet.validator.copier import Copier

from .conftest import TAO
from .test_owner import commit, count, open_round, past_deadline, pay


def bundle(tmp_path):
    p = tmp_path / "bundle.tar"
    p.write_bytes(b"weights")
    return p


def transfers(chain):
    return [c for c in chain.calls if c[0] == "transfer"]


def state(ms: MinerService, rid: str) -> dict:
    return json.loads(ms.state_path(rid).read_text())


# ----------------------------------------------------------------- miner: trust
def test_in_flight_wait_is_the_short_era_plus_slack():
    assert IN_FLIGHT_BLOCKS == PAY_IN_FLIGHT_BLOCKS and PAY_IN_FLIGHT_BLOCKS > PAY_ERA_BLOCKS


async def test_pay_refuses_without_configured_target(world, tmp_path):
    w = world
    await open_round(w, w.service())
    ms = MinerService(w.chain, w.cfg(target=""), w.miners["A"])
    with pytest.raises(ConfigError) as ei:
        await ms.submit(bundle(tmp_path))
    assert ei.value.code == "TARGET_NOT_CONFIGURED" and ei.value.exit_code == 2
    assert transfers(w.chain) == []


async def test_pay_refuses_fee_above_config(world, tmp_path):
    w = world
    svc = OwnerService(w.db, w.chain, w.cfg(fee_tao="2.0"))
    await open_round(w, svc)
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])  # miner allows 1.0
    with pytest.raises(Rejected) as ei:
        await ms.pay()
    assert ei.value.code == "FEE_ABOVE_CONFIG" and ei.value.exit_code == 4
    assert transfers(w.chain) == []


async def test_policy_cap_comes_from_config_fee(world, tmp_path, monkeypatch):
    w = world
    svc = OwnerService(w.db, w.chain, w.cfg(fee_tao="0.5"))
    await open_round(w, svc)
    seen = {}
    real = w.chain.transfer

    async def spy(wallet, dest, amount, *, max_spend_rao):
        seen.update(amount=amount, cap=max_spend_rao)
        return await real(wallet, dest, amount, max_spend_rao=max_spend_rao)

    monkeypatch.setattr(w.chain, "transfer", spy)
    await MinerService(w.chain, w.cfg(), w.miners["A"]).pay()  # config fee 1.0
    assert seen["amount"] == TAO // 2            # pays what the round asks
    assert TAO <= seen["cap"] < TAO + TAO // 10   # never more than the config fee (+ margin)


# ----------------------------------------------------------------- miner: marker
async def test_policy_error_before_signing_clears_marker(world, tmp_path, monkeypatch):
    w = world
    await open_round(w, w.service())

    async def refuse(*a, **k):
        raise ChainFailure("POLICY_VIOLATION", "max_spend exceeded")

    monkeypatch.setattr(w.chain, "transfer", refuse)
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    with pytest.raises(Rejected) as ei:
        await ms.submit(bundle(tmp_path))
    assert ei.value.code == "POLICY_VIOLATION"
    rid = (await ms.contract())["round_id"]
    assert "pay_started_block" not in state(ms, rid)


async def test_wallet_error_during_transfer_clears_marker(world, tmp_path, monkeypatch):
    w = world
    await open_round(w, w.service())

    async def locked(*a, **k):
        raise ConfigError("WALLET_LOCKED", "bad password")

    monkeypatch.setattr(w.chain, "transfer", locked)
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    with pytest.raises(ConfigError):
        await ms.pay()
    rid = (await ms.contract())["round_id"]
    assert not ms.state_path(rid).exists() or "pay_started_block" not in state(ms, rid)


async def test_unlock_failure_happens_before_marker(world, tmp_path, monkeypatch):
    w = world
    await open_round(w, w.service())

    def locked(wallet):
        raise ConfigError("WALLET_LOCKED", "bad password")

    monkeypatch.setattr(w.chain, "unlock_coldkey", locked)
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    with pytest.raises(ConfigError):
        await ms.pay()
    assert transfers(w.chain) == []
    rid = (await ms.contract())["round_id"]
    assert not ms.state_path(rid).exists() or "pay_started_block" not in state(ms, rid)


async def test_ok_without_extrinsic_id_keeps_marker(world, tmp_path, monkeypatch):
    w = world
    await open_round(w, w.service())

    async def vague(*a, **k):
        return TxResult(ok=True, block=None, xt_index=None)

    monkeypatch.setattr(w.chain, "transfer", vague)
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    with pytest.raises(ChainFailure) as ei:
        await ms.pay()
    assert ei.value.code == "NO_EXTRINSIC_ID"
    rid = (await ms.contract())["round_id"]
    assert state(ms, rid).get("pay_started_block") is not None


# ----------------------------------------------------------------- miner: late commit
async def test_commit_landing_after_deadline_is_commit_late(world, tmp_path, monkeypatch):
    w = world
    opened = await open_round(w, w.service())
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    await ms.pay()

    async def late(*a, **k):
        return TxResult(ok=True, block=opened["commit_deadline"] + 3, xt_index=1)

    monkeypatch.setattr(w.chain, "commit", late)
    with pytest.raises(NotReady) as ei:
        await ms.commit(bundle(tmp_path))
    assert ei.value.code == "COMMIT_LATE" and ei.value.exit_code == 3
    st = state(ms, opened["round_id"])
    assert "committed" not in st and "committed" not in st["steps"]
    assert st["late_commit"]["block"] == opened["commit_deadline"] + 3


# ----------------------------------------------------------------- owner: dry-run
async def _verified(w):
    svc = w.service()
    A = w.miners["A"]
    w.set_scores({"*": {w.hk(A): {"short_read": 0.9, "long_read": 0.8}}})
    opened = await open_round(w, svc)
    await commit(w, A, opened["round_id"], await pay(w, A))
    await past_deadline(w)
    return svc, opened


async def test_verify_dry_run_writes_nothing(world):
    w = world
    svc, opened = await _verified(w)
    out = await svc.verify_round(None, "test", dry_run=True)
    assert out["dry_run"] and out["accepted"] == 1 and not out["changed"]
    assert w.db.round(opened["round_id"])["phase"] == "open"
    assert count(w.db, "commitments") == 0
    assert count(w.db, "payments", "used_by IS NOT NULL") == 0


async def test_verify_dry_run_reports_double_use_within_the_run(world):
    w = world
    svc = w.service()
    A, B = w.miners["A"], w.miners["B"]
    opened = await open_round(w, svc)
    ref = await pay(w, A)
    await commit(w, A, opened["round_id"], ref)
    await commit(w, B, opened["round_id"], ref)  # B points at A's payment
    await past_deadline(w)
    dry = await svc.verify_round(None, "test", dry_run=True)
    real = await svc.verify_round(None, "test")
    key = lambda r: sorted((s["hotkey"], s["status"]) for s in r["submissions"])  # noqa: E731
    assert key(dry) == key(real)


async def test_eval_and_score_dry_run_write_nothing(world):
    w = world
    svc, opened = await _verified(w)
    await svc.verify_round(None, "test")
    ev = await svc.evaluate_round(None, "test", dry_run=True)
    assert ev["dry_run"] and ev["would_run"] and w.db.round(opened["round_id"])["phase"] == "verified"
    assert count(w.db, "evaluations") == 0
    await svc.evaluate_round(None, "test")
    sc = await svc.score_round(None, "test", dry_run=True)
    assert sc["dry_run"] and sc["shares"]
    assert w.db.round(opened["round_id"])["phase"] == "evaluated"
    assert count(w.db, "evaluations", "status='scored'") == 0
    assert w.db.policy_vector(opened["round_id"]) is None
    real = await svc.score_round(None, "test")
    assert real["shares"] == sc["shares"]


async def test_reverify_dry_run_keeps_accepted_and_writes_no_audit(world):
    w = world
    svc, opened = await _verified(w)
    await svc.verify_round(None, "test")
    hk = w.hk(w.miners["A"])
    before = count(w.db, "audit_log")
    out = await svc.reverify(None, hk, "test", dry_run=True)
    assert out["dry_run"] and out["status"] == "accepted"
    assert count(w.db, "audit_log") == before


# ----------------------------------------------------------------- owner: round contract
async def test_score_uses_the_round_contract_shares(world):
    w = world
    svc, opened = await _verified(w)  # created with the default tracks (0.5 / 0.5)
    await svc.verify_round(None, "test")
    await svc.evaluate_round(None, "test")
    changed = OwnerService(w.db, w.chain, w.cfg(**{"weights.tracks": {"short_read": 0.9, "long_read": 0.1}}))
    out = await changed.score_round(None, "test")
    hk = w.hk(w.miners["A"])
    king = next(d for d in out["decisions"] if d["track"] == "king")
    assert out["shares"] == {hk: 1.0}
    assert king["track_shares"] == {"short_read": 0.5, "long_read": 0.5}
    assert king["winner"]["final"] == pytest.approx(0.5 * 0.9 + 0.5 * 0.8)


async def test_adapter_mismatch_is_refused(world):
    w = world
    svc, opened = await _verified(w)
    await svc.verify_round(None, "test")
    other = w.service()
    other.adapter.version = "9.9.9"
    with pytest.raises(NiomeError) as ei:
        await other.evaluate_round(None, "test")
    assert ei.value.code == "ADAPTER_MISMATCH"
    assert w.db.round(opened["round_id"])["phase"] == "verified"


# ----------------------------------------------------------------- weights: never set before
async def test_setter_sets_when_last_update_is_zero(world):
    w = world
    w.chain.head = 5  # below the rate limit: only last_update == 0 lets this through
    w.chain.blocks.setdefault(5, [])
    setter = w.setter()
    await setter.publish(force=True)
    r = await setter.set_on_chain(force=False)
    assert r.get("set") is True, r


async def test_copier_sets_when_last_update_is_zero(world):
    w = world
    w.chain.head = 5
    w.chain.blocks.setdefault(5, [])
    r = await Copier(w.chain, w.cfg(), w.validator).once()
    assert r.get("set") is True, r


# ----------------------------------------------------------------- second review round
def test_mock_derived_score_does_not_depend_on_track_order(tmp_path):
    from niome_subnet.tasks.base import PreparedRound
    from niome_subnet.tasks.mock import MockAdapter

    p = PreparedRound(round_id="r0001", track="long_read", workdir=tmp_path, eval_manifest="")
    a = MockAdapter(tracks=("short_read", "long_read")).score(p, "long_read", ["HK"])[0].final
    b = MockAdapter(tracks=("long_read", "short_read")).score(p, "long_read", ["HK"])[0].final
    assert a == b


async def test_rejecting_reverify_releases_the_payment_claim(world, monkeypatch):
    from niome_subnet.core import payments
    from niome_subnet.core.payments import Verdict

    w = world
    svc, opened = await _verified(w)
    await svc.verify_round(None, "test")
    assert count(w.db, "payments", "used_by IS NOT NULL") == 1
    monkeypatch.setattr(payments, "verify", lambda *a, **k: Verdict(False, payments.WRONG_SENDER, "test"))
    out = await svc.reverify(None, w.hk(w.miners["A"]), "test")
    assert out["status"] == "rejected"
    assert count(w.db, "payments", "used_by IS NOT NULL") == 0


async def test_score_dry_run_does_not_touch_the_workdir(world):
    w = world
    svc, opened = await _verified(w)
    await svc.verify_round(None, "test")
    await svc.evaluate_round(None, "test")
    work = w.cfg().owner_workdir
    before = {p: p.stat().st_mtime_ns for p in work.rglob("*")}
    await svc.score_round(None, "test", dry_run=True)
    after = {p: p.stat().st_mtime_ns for p in work.rglob("*")}
    assert before == after


async def test_pay_marker_uses_the_block_after_the_prompts(world, tmp_path):
    w = world
    await open_round(w, w.service())

    def slow_confirm(kind, plan, ctx):
        w.chain.advance(7)  # the miner took a while at the prompt

    ms = MinerService(w.chain, w.cfg(), w.miners["A"], confirm=slow_confirm)
    seen = {}
    real = w.chain.transfer

    async def spy(*a, **k):
        st = state(ms, rid)
        seen["marker"], seen["head"] = st["pay_started_block"], w.chain.head
        return await real(*a, **k)

    rid = (await ms.contract())["round_id"]
    w.chain.transfer = spy
    await ms.pay()
    assert seen["marker"] == seen["head"]


async def test_pay_rechecks_the_deadline_after_the_prompts(world, tmp_path):
    w = world
    opened = await open_round(w, w.service())

    def very_slow_confirm(kind, plan, ctx):
        w.chain.advance(opened["commit_deadline"] - w.chain.head)

    ms = MinerService(w.chain, w.cfg(), w.miners["A"], confirm=very_slow_confirm)
    with pytest.raises(NotReady) as ei:
        await ms.pay()
    assert ei.value.code == "DEADLINE_TOO_CLOSE"
    assert transfers(w.chain) == []
    assert not ms.state_path(opened["round_id"]).exists() or \
        "pay_started_block" not in state(ms, opened["round_id"])


async def test_dry_run_in_flight_recovery_reports_would_recover(world, tmp_path):
    from .fakechain import Crash

    w = world
    await open_round(w, w.service())
    A = w.miners["A"]
    w.chain.crash_after = {"transfer"}
    with pytest.raises(Crash):
        await MinerService(w.chain, w.cfg(), A).pay()
    await w.watcher().tick()
    ms = MinerService(w.chain, w.cfg(), A, dry_run=True)
    out = await ms.pay()
    assert out["dry_run"] and out["would_recover"] and not out["paid"]
    rid = out["round_id"]
    assert state(ms, rid).get("pay_started_block") is not None and not state(ms, rid).get("pay_ref")


# ----------------------------------------------------------------- completeness gaps
def test_usage_error_is_json_under_json(capsys):
    from niome_subnet.cli.main import main

    for argv in (["--json", "miner", "submit"], ["--json", "miner", "bogus"], ["--json", "--netuid", "x", "version"]):
        with pytest.raises(SystemExit) as ei:
            main(argv)
        assert ei.value.code == 2
        out = json.loads(capsys.readouterr().out.strip())
        assert set(out) == {"error"} and out["error"]["code"] == "USAGE"


def test_long_running_services_refuse_dry_run(world):
    from .test_cli import err_json, invoke, writes

    err_json(invoke(world, "owner", "serve", "weights", "--dry-run", "--json"), 2, "USAGE")
    err_json(invoke(world, "validator", "run", "-w", "validator", "--dry-run", "--json"), 2, "USAGE")
    assert writes(world) == []


def test_round_create_open_needs_confirmation(world, monkeypatch):
    from niome_subnet.cli import confirm as confirm_mod

    from .test_cli import err_json, invoke

    monkeypatch.setattr(confirm_mod, "_interactive", lambda: False)
    err_json(invoke(world, "owner", "round", "create", "--open", "--json"), 2, "CONFIRMATION_REQUIRED")
    assert world.db.latest_round() is None


def test_validator_once_failed_set_exits_5(world):
    from .test_cli import invoke

    world.chain.advance(101)
    world.chain.fail_next["set_weights"] = ("TX_FAILED", "dropped")
    r = invoke(world, "validator", "once", "-w", "validator", "--yes", "--json")
    assert r.code == 5, r
    out = r.json()
    assert out["set"] is False and "_exit" not in out


def test_miner_pay_dry_run_with_reusable_payment_needs_no_prompt(world, tmp_path, monkeypatch):
    from niome_subnet.cli import confirm as confirm_mod

    from .test_cli import invoke, ok_json, open_round as cli_open

    monkeypatch.setattr(confirm_mod, "_interactive", lambda: False)
    cli_open(world)
    import asyncio
    asyncio.run(pay(world, world.miners["A"]))
    asyncio.run(world.watcher().tick())
    out = ok_json(invoke(world, "miner", "pay", "-w", "minerA", "--dry-run", "--json"), "niome.miner.pay/1")
    assert out["would_reuse"] and out["dry_run"]


async def test_owner_score_single_track(world):
    svc, opened = await _verified(world)
    await svc.verify_round(None, "test")
    await svc.evaluate_round(None, "test")
    part = await svc.score_round(None, "test", track="short_read")
    assert part["track"] == "short_read" and part["changed"] and part["phase"] == "evaluated"
    assert count(world.db, "evaluations", "status='scored' AND track='short_read'") == 1
    assert world.db.policy_vector(opened["round_id"]) is None
    with pytest.raises(NiomeError) as ei:
        await svc.score_round(None, "test", track="nope")
    assert ei.value.code == "UNKNOWN_TRACK"
    full = await svc.score_round(None, "test")
    assert full["phase"] == "scored"


def test_miner_status_takes_round_positionally(world):
    from .test_cli import invoke, ok_json, open_round as cli_open

    rid = cli_open(world)["round_id"]
    a = ok_json(invoke(world, "miner", "status", rid, "-w", "minerA", "--json"), "niome.miner.status/1")
    b = ok_json(invoke(world, "miner", "status", "--round", rid, "-w", "minerA", "--json"), "niome.miner.status/1")
    assert a["round_id"] == b["round_id"] == rid


async def test_watcher_records_no_owner_when_commit_state_pruned(world, monkeypatch):
    from niome_subnet.core.chain import StateUnavailable

    w = world
    svc = w.service()
    A = w.miners["A"]
    opened = await open_round(w, svc)
    await commit(w, A, opened["round_id"], await pay(w, A))
    real = w.chain.hotkey_owner

    async def pruned(hotkey, block=None):
        if block is not None:
            raise StateUnavailable(f"block {block}")
        return await real(hotkey)

    monkeypatch.setattr(w.chain, "hotkey_owner", pruned)
    await w.watcher().tick()
    row = w.db.one("SELECT * FROM chain_commitments WHERE hotkey=?", (w.hk(A),))
    assert row["owner_coldkey"] is None
    assert count(w.db, "watcher_gaps", "block=?", (row["block"],)) == 1
    # Owner unknown at both the commit and the pay block: rejected explicitly, never guessed.
    w.chain.advance(25)
    await w.watcher().tick()
    v = await svc.verify_round(None, "test")
    assert v["submissions"][0]["reason"] == "PAYMENT_OWNER_UNKNOWN"


# ----------------------------------------------------------------- round extend
async def test_extend_open_round_moves_deadline_and_contract(world):
    w = world
    svc = w.service()
    opened = await open_round(w, svc)
    old = opened["commit_deadline"]
    out = await svc.extend_round(None, "test", blocks=30, reason="few submissions")
    assert out["changed"] and out["old_commit_deadline"] == old and out["commit_deadline"] == old + 30
    view = svc.round_view(None)
    assert view["commit_deadline"] == old + 30
    assert view["contract"]["commit_deadline"] == old + 30
    assert view["contract"]["commit_blocks"] == old + 30 - opened["open_block"]
    assert view["extensions"] == [{"from": old, "to": old + 30, "blocks": 30, "at_block": w.chain.head,
                                   "actor": "test", "reason": "few submissions"}]
    t = w.db.transitions(opened["round_id"])[-1]
    assert (t["from_phase"], t["to_phase"]) == ("open", "open") and "extend" in t["detail_json"]
    # --to-block works too, and extensions accumulate.
    out = await svc.extend_round(None, "test", to_block=old + 50)
    assert out["blocks_added"] == 20 and len(svc.round_view(None)["extensions"]) == 2


async def test_extend_refusals(world):
    w = world
    svc = w.service()
    await svc.create_round("test")
    with pytest.raises(NotReady) as ei:
        await svc.extend_round(None, "test", blocks=10)
    assert ei.value.code == "ROUND_NOT_OPEN" and ei.value.exit_code == 3
    opened = await svc.open_round(None, "test")
    old = opened["commit_deadline"]
    for kw in ({}, {"blocks": 5, "to_block": old + 9}):
        with pytest.raises(NiomeError) as ei:
            await svc.extend_round(None, "test", **kw)
        assert ei.value.code == "USAGE" and ei.value.exit_code == 2
    for kw in ({"to_block": old}, {"to_block": old - 3}, {"blocks": 0}):
        with pytest.raises(NiomeError) as ei:
            await svc.extend_round(None, "test", **kw)
        assert ei.value.code == "EXTEND_NOT_LATER"
    w.chain.advance(old - w.chain.head)  # the deadline block is reached
    with pytest.raises(NotReady) as ei:
        await svc.extend_round(None, "test", blocks=10)
    assert ei.value.code == "DEADLINE_REACHED"
    assert svc.round_view(None)["commit_deadline"] == old


async def test_extend_dry_run_changes_nothing(world):
    w = world
    svc = w.service()
    opened = await open_round(w, svc)
    out = await svc.extend_round(None, "test", blocks=10, dry_run=True)
    assert out["dry_run"] and not out["changed"] and out["commit_deadline"] == opened["commit_deadline"] + 10
    assert svc.round_view(None)["commit_deadline"] == opened["commit_deadline"]
    assert svc.round_view(None)["extensions"] == []


async def test_commit_in_the_extension_is_accepted_and_paid_window_grows(world):
    """A miner who pays and commits after the original deadline, inside the extension, is accepted."""
    w = world
    svc = w.service()
    A = w.miners["A"]
    opened = await open_round(w, svc)
    old = opened["commit_deadline"]
    await svc.extend_round(None, "test", blocks=20)
    w.chain.advance(old + 2 - w.chain.head)  # past the original deadline
    ref = await pay(w, A)
    await commit(w, A, opened["round_id"], ref)
    assert ref.block > old
    await w.watcher().tick()
    with pytest.raises(NotReady):  # not before the new deadline
        await svc.verify_round(None, "test")
    w.chain.advance(25)
    await w.watcher().tick()
    v = await svc.verify_round(None, "test")
    assert [s["status"] for s in v["submissions"]] == ["accepted"], v


async def test_miner_sees_the_extended_deadline(world, tmp_path):
    w = world
    svc = w.service()
    opened = await open_round(w, svc)
    old = opened["commit_deadline"]
    await svc.extend_round(None, "test", blocks=20)
    w.chain.advance(old + 1 - w.chain.head)  # would be DEADLINE_TOO_CLOSE without the extension
    out = await MinerService(w.chain, w.cfg(), w.miners["A"]).submit(bundle(tmp_path))
    assert out["steps"]["commit"]["committed"]


async def test_step_computed_against_old_deadline_cannot_commit(world):
    """A verify that read the round before an extension must not move it to verified."""
    w = world
    svc = w.service()
    opened = await open_round(w, svc)
    stale = w.db.round(opened["round_id"])
    await svc.extend_round(None, "test", blocks=10)
    with pytest.raises(NotReady) as ei:
        svc._transition(stale, "verified", "test", w.chain.head)
    assert ei.value.code == "DEADLINE_CHANGED"
    assert w.db.round(opened["round_id"])["phase"] == "open"


def test_cli_round_extend(world, monkeypatch):
    from niome_subnet.cli import confirm as confirm_mod

    from .test_cli import err_json, invoke, ok_json, open_round as cli_open

    opened = cli_open(world)
    old = opened["open"]["commit_deadline"]
    monkeypatch.setattr(confirm_mod, "_interactive", lambda: False)
    err_json(invoke(world, "owner", "round", "extend", "--blocks", "15", "--json"), 2, "CONFIRMATION_REQUIRED")
    d = ok_json(invoke(world, "owner", "round", "extend", "--blocks", "15", "--dry-run", "--json"),
                "niome.owner.round.extend/1")
    assert d["dry_run"] and d["commit_deadline"] == old + 15
    assert world.db.round(opened["round_id"])["commit_deadline"] == old
    d = ok_json(invoke(world, "owner", "round", "extend", "--blocks", "15", "--reason", "slow week", "--yes",
                       "--json"), "niome.owner.round.extend/1")
    assert d["changed"] and d["commit_deadline"] == old + 15
    assert world.db.round(opened["round_id"])["commit_deadline"] == old + 15
    assert count(world.db, "audit_log", "command='round extend'") == 1
    err_json(invoke(world, "owner", "round", "extend", "--json", "--yes"), 2, "USAGE")
    err_json(invoke(world, "owner", "round", "extend", "--to-block", str(old), "--yes", "--json"), 2, "EXTEND_NOT_LATER")
    s = ok_json(invoke(world, "owner", "round", "status", "--json"), "niome.owner.round.status/1")
    assert s["extensions"][0]["reason"] == "slow week"
    assert s["transitions"][-1]["detail"]["extend"]["to"] == old + 15


# ----------------------------------------------------------------- round cancel
def test_cli_round_cancel(world, monkeypatch):
    from niome_subnet.cli import confirm as confirm_mod

    from .test_cli import err_json, invoke, ok_json, open_round as cli_open

    schema = "niome.owner.round.cancel/1"
    rid = cli_open(world)["round_id"]
    monkeypatch.setattr(confirm_mod, "_interactive", lambda: False)
    err_json(invoke(world, "owner", "round", "cancel", "--json"), 2, "CONFIRMATION_REQUIRED")
    d = ok_json(invoke(world, "owner", "round", "cancel", "--dry-run", "--json"), schema)
    assert d["dry_run"] and not d["changed"] and d["round_id"] == rid and d["phase"] == "open"
    assert world.db.round(rid)["phase"] == "open"
    assert count(world.db, "audit_log", "command='round cancel'") == 0
    monkeypatch.setattr(confirm_mod, "_interactive", lambda: True)
    err_json(invoke(world, "owner", "round", "cancel", "--json", input="n\n"), 6, "DECLINED")
    assert world.db.round(rid)["phase"] == "open"

    d = ok_json(invoke(world, "owner", "round", "cancel", "--reason", "bad data", "--yes", "--json"), schema)
    assert d["changed"] and d["phase"] == "cancelled" and d["from_phase"] == "open" and d["payments_released"] == 0
    r = world.db.round(rid)
    assert r["phase"] == "cancelled" and r["close_block"] == d["close_block"]
    assert count(world.db, "audit_log", "command='round cancel'") == 1
    s = ok_json(invoke(world, "owner", "round", "status", rid, "--json"), "niome.owner.round.status/1")
    assert s["transitions"][-1]["to"] == "cancelled" and s["transitions"][-1]["detail"] == {"reason": "bad data"}

    # Already cancelled: no prompt, no audit row, nothing changes.
    monkeypatch.setattr(confirm_mod, "_interactive", lambda: False)
    d = ok_json(invoke(world, "owner", "round", "cancel", rid, "--json"), schema)
    assert not d["changed"] and d["phase"] == "cancelled"
    assert count(world.db, "audit_log", "command='round cancel'") == 1
    err_json(invoke(world, "owner", "round", "cancel", "r-nope", "--yes", "--json"), 2, "ROUND_NOT_FOUND")
    # The next round can be created now.
    ok_json(invoke(world, "owner", "round", "create", "--json"), "niome.owner.round.create/1")


async def test_cancel_round_preview_counts_held_payments_and_refuses_scored(world):
    w = world
    svc = w.service()
    opened = await open_round(w, svc)
    ref = await pay(w, w.miners["A"])
    await commit(w, w.miners["A"], opened["round_id"], ref)
    await past_deadline(w)
    await svc.verify_round(None, "test")
    claimant = f"{opened['round_id']}:{w.hk(w.miners['A'])}"
    assert w.db.payment(ref.block, ref.xt_index)["used_by"] == claimant

    pre = await svc.cancel_round(None, "test", dry_run=True)
    assert pre["dry_run"] and pre["payments_released"] == 1 and pre["phase"] == "verified"
    assert w.db.payment(ref.block, ref.xt_index)["used_by"] == claimant
    assert w.db.round(opened["round_id"])["phase"] == "verified"

    await svc.evaluate_round(None, "test")
    await svc.score_round(None, "test")
    for dry in (True, False):  # the shares are fixed: only close is left
        with pytest.raises(NotReady) as ei:
            await svc.cancel_round(None, "test", dry_run=dry)
        assert ei.value.code == "WRONG_PHASE"
    assert w.db.round(opened["round_id"])["phase"] == "scored"
