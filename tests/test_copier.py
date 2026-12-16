"""Validator weight copier (doc §8.2) and the owner WeightSetter that feeds it (doc §5, §8.1).

The owner publishes through the in-process owner API (conftest `world`); the copier
fetches it over HTTP via `api_client`'s test transport.
"""

from __future__ import annotations

import json

import httpx
import pytest

from niome_subnet import api_client
from niome_subnet.core.weights import build_doc
from niome_subnet.errors import ConfigError
from niome_subnet.owner.weight_setter import WeightSetter
from niome_subnet.validator.copier import (
    API_UNREACHABLE,
    BAD_SIGNATURE,
    EXPIRED,
    MISSING_SIGNATURE,
    OWNER_MISMATCH,
    SEQ_REGRESSED,
    STALE,
    WRONG_NETUID,
    Copier,
    VectorRejected,
)

from .conftest import NETUID

RATE_LIMIT = 100  # FakeChain default weights rate limit
TEMPO = 10  # FakeChain default tempo


# --------------------------------------------------------------------------- helpers


class DownTransport(httpx.AsyncBaseTransport):
    """An owner API that cannot be reached."""

    def __init__(self):
        self.hits = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.hits += 1
        raise httpx.ConnectError("connection refused", request=request)


def api_down() -> DownTransport:
    t = DownTransport()
    api_client.set_transport(t)
    return t


def set_calls(w) -> list:
    return [c for c in w.chain.calls if c[0] == "set_weights"]


def validator_calls(w) -> list:
    return [c for c in set_calls(w) if c[1][0] == w.validator]


async def uid_of(w, hotkey: str) -> int:
    return (await w.chain.metagraph(NETUID)).by_hotkey(hotkey).uid


def policy(w, round_id: str, round_seq: int, shares: dict) -> None:
    w.db.put_policy_vector(round_id, round_seq, shares, [], w.chain.head)


def store_doc(w, *, seq: int, shares: dict, issued_block: int | None = None, netuid: int = NETUID,
              mechid: int = 0, valid_for: int = 500, version_key: int = 0, signer=None,
              round_id: str | None = "r1") -> bytes:
    """Sign a vector document and put it straight into the owner DB (served by the API)."""
    issued = w.chain.head if issued_block is None else issued_block
    doc = build_doc(netuid=netuid, mechid=mechid, seq=seq, round_id=round_id, issued_block=issued,
                    valid_for_blocks=valid_for, version_key=version_key, hotkey_shares=shares, mg=None)
    body = doc.encode()
    sig = w.chain.sign(signer or w.owner, body)
    w.db.add_published(seq=seq, round_id=round_id, issued_block=issued, valid_until_block=doc.valid_until_block,
                       body=body, signature_hex="0x" + sig.hex(), shares=shares)
    return body


def clear_published(w) -> None:
    w.db.x("DELETE FROM weights_published")


async def published_round(w) -> dict:
    """Owner scored r1 (A 0.5, burn 0.5), past the rate limit, publishes seq 1."""
    A = w.hk(w.miners["A"])
    policy(w, "r1", 1, {A: 0.5, w.cfg().owner_hotkey: 0.5})
    w.chain.advance(RATE_LIMIT + 1)
    pub = await w.setter().publish()
    assert pub["published"] and pub["seq"] == 1
    return pub


async def copied(w, **cfg) -> tuple[Copier, dict]:
    """Publish, then let a copier set the API vector once."""
    await published_round(w)
    cp = Copier(w.chain, w.cfg(**cfg), w.validator)
    r = await cp.once()
    assert r["source"] == "api" and r["set"], r
    return cp, r


# --------------------------------------------------------------------------- happy path


async def test_happy_path_sets_api_vector_and_diff_same(world):
    w = world
    cp, r = await copied(w)
    uid_a = await uid_of(w, w.hk(w.miners["A"]))
    assert r["seq"] == 1 and r["reason"] is None
    assert r["weights"] == {"0": 0.5, str(uid_a): 0.5}
    me = await uid_of(w, w.hk(w.validator))
    assert await w.chain.weights_row(NETUID, me) == {0: 0.5, uid_a: 0.5}
    assert len(validator_calls(w)) == 1

    d = await cp.diff()
    assert d["same"] and d["differences"] == [] and d["seq"] == 1 and not d["chain_row_empty"]


async def test_diff_reports_difference_when_chain_row_differs(world):
    w = world
    await published_round(w)
    cp = Copier(w.chain, w.cfg(), w.validator)
    d = await cp.diff()
    assert not d["same"] and d["chain_row_empty"]
    # Validator sets something else directly: diff shows each differing uid.
    await w.chain.set_weights(w.validator, NETUID, {0: 1.0})
    d = await cp.diff()
    uid_a = await uid_of(w, w.hk(w.miners["A"]))
    assert not d["same"]
    assert {e["uid"] for e in d["differences"]} == {0, uid_a}


async def test_copier_uses_vector_version_key(world):
    w = world
    w.chain.subnets[NETUID].version_key = 3
    w.chain.advance(RATE_LIMIT + 1)
    store_doc(w, seq=1, shares={w.cfg().owner_hotkey: 1.0}, version_key=3)
    cp = Copier(w.chain, w.cfg(), w.validator)  # validator's own config says version_key 0
    r = await cp.once()
    assert r["set"], r
    assert validator_calls(w)[-1][1][3] == 3


async def test_copier_accepts_reissue_of_same_seq(world):
    w = world
    cp, first = await copied(w)
    w.chain.advance(RATE_LIMIT + 1)
    re = await w.setter().publish()  # due: re-issue every tempo
    assert re["published"] and re["seq"] == 1 and not re["changed"]
    assert re["issued_block"] > first["issued_block"]
    doc, _, _ = await cp.fetch()
    assert doc.seq == 1 and doc.issued_block == re["issued_block"]
    r = await cp.once()
    assert r["source"] == "api" and r["issued_block"] == re["issued_block"]
    assert cp.state.last_issued_block == re["issued_block"]


# --------------------------------------------------------------------------- fallbacks


async def test_api_down_resets_last_good_vector(world):
    w = world
    cp, first = await copied(w)
    t = api_down()
    w.chain.advance(RATE_LIMIT + 1)
    r = await cp.once()
    assert t.hits >= 1
    assert r["source"] == "last_good" and r["reason"]["code"] == API_UNREACHABLE
    assert r["set"], r
    assert r["weights"] == first["weights"] and r["seq"] == 1
    assert len(validator_calls(w)) == 2
    assert cp.state.last_error.startswith(API_UNREACHABLE)


async def test_last_good_is_kept_past_valid_until(world):
    """Doc §8.2.3: re-set the last good vector; burn only if none was ever accepted."""
    w = world
    cp, first = await copied(w)
    valid_until = cp.state.last_valid_until_block
    api_down()
    w.chain.head = valid_until + 1000
    w.chain.blocks.setdefault(w.chain.head, [])
    r = await cp.once()
    assert r["source"] == "last_good" and r["set"], r
    assert r["weights"] == first["weights"] and r["seq"] == first["seq"]


async def test_no_vector_ever_published_burns_to_owner_uid(world):
    w = world
    w.chain.advance(RATE_LIMIT + 1)
    cp = Copier(w.chain, w.cfg(), w.validator)
    r = await cp.once()
    owner_uid = (await w.chain.metagraph(NETUID)).owner_uid
    assert r["source"] == "burn" and r["set"], r
    assert r["weights"] == {str(owner_uid): 1.0}
    assert r["shares"] == {w.cfg().owner_hotkey: 1.0}
    assert cp.state.last_seq is None


async def test_api_down_with_nothing_accepted_burns(world):
    w = world
    await published_round(w)
    api_down()
    cp = Copier(w.chain, w.cfg(), w.validator)
    r = await cp.once()
    assert r["source"] == "burn" and r["reason"]["code"] == API_UNREACHABLE
    assert r["weights"] == {"0": 1.0}


async def test_tampered_body_rejected_falls_back_to_burn(world):
    w = world
    await published_round(w)
    A = w.hk(w.miners["A"])
    row = w.db.latest_published()
    doc = json.loads(bytes(row["vector_json"]))
    doc["weights"] = [{"hotkey": A, "uid": None, "weight": 1.0}]  # try to give A everything
    body = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    w.db.x("UPDATE weights_published SET vector_json=?", (body,))
    cp = Copier(w.chain, w.cfg(), w.validator)
    r = await cp.once()
    assert r["source"] == "burn" and r["reason"]["code"] == BAD_SIGNATURE
    assert r["weights"] == {"0": 1.0}
    assert cp.state.last_seq is None and cp.state.last_doc is None


async def test_tampered_signature_rejected_falls_back_to_last_good(world):
    w = world
    cp, first = await copied(w)
    # Owner "publishes" seq 2 giving A everything, but the signature is garbage.
    A = w.hk(w.miners["A"])
    store_doc(w, seq=2, shares={A: 1.0})
    w.db.x("UPDATE weights_published SET signature=? WHERE seq=2", ("0x" + "ab" * 64,))
    w.chain.advance(RATE_LIMIT + 1)
    r = await cp.once()
    assert r["source"] == "last_good" and r["reason"]["code"] == BAD_SIGNATURE
    assert r["weights"] == first["weights"] and r["seq"] == 1
    assert cp.state.last_seq == 1


async def test_vector_signed_by_other_hotkey_rejected(world):
    w = world
    w.chain.advance(RATE_LIMIT + 1)
    store_doc(w, seq=1, shares={w.hk(w.miners["A"]): 1.0}, signer=w.validator)
    cp = Copier(w.chain, w.cfg(), w.validator)
    with pytest.raises(VectorRejected) as e:
        await cp.fetch()
    assert e.value.code == BAD_SIGNATURE


async def test_non_hex_or_missing_signature_rejected(world):
    w = world
    await published_round(w)
    cp = Copier(w.chain, w.cfg(), w.validator)
    w.db.x("UPDATE weights_published SET signature=?", ("not-hex",))
    with pytest.raises(VectorRejected) as e:
        await cp.fetch()
    assert e.value.code == BAD_SIGNATURE
    w.db.x("UPDATE weights_published SET signature=?", ("",))
    with pytest.raises(VectorRejected) as e:
        await cp.fetch()
    assert e.value.code == MISSING_SIGNATURE


async def test_configured_owner_hotkey_not_metagraph_owner(world):
    w = world
    await published_round(w)
    cp = Copier(w.chain, w.cfg(owner_hotkey=w.hk(w.miners["B"])), w.validator)
    r = await cp.once()
    assert r["source"] == "burn" and r["reason"]["code"] == OWNER_MISMATCH
    # Burn goes to the metagraph owner's UID, not to the misconfigured hotkey's.
    assert r["weights"] == {"0": 1.0}
    assert cp.state.last_seq is None


async def test_chain_owner_changed_rejects_vector(world):
    w = world
    cp, first = await copied(w)
    w.chain.subnets[NETUID].owner_hotkey = w.hk(w.miners["B"])  # subnet changed hands
    with pytest.raises(VectorRejected) as e:
        await cp.fetch()
    assert e.value.code == OWNER_MISMATCH
    st = await cp.status()
    assert st["owner_hotkey_ok"] is False and st["api"]["reason"] == OWNER_MISMATCH


@pytest.mark.parametrize("netuid,mechid", [(NETUID + 1, 0), (NETUID, 1)])
async def test_wrong_netuid_or_mechid_rejected(world, netuid, mechid):
    w = world
    cp, first = await copied(w)
    store_doc(w, seq=2, shares={w.hk(w.miners["A"]): 1.0}, netuid=netuid, mechid=mechid)
    w.chain.advance(RATE_LIMIT + 1)
    r = await cp.once()
    assert r["source"] == "last_good" and r["reason"]["code"] == WRONG_NETUID
    assert r["weights"] == first["weights"]
    assert cp.state.last_seq == 1


async def test_seq_regressed_rejected(world):
    w = world
    w.chain.advance(RATE_LIMIT + 1)
    A, B = w.hk(w.miners["A"]), w.hk(w.miners["B"])
    store_doc(w, seq=5, shares={A: 1.0})
    cp = Copier(w.chain, w.cfg(), w.validator)
    r = await cp.once()
    assert r["source"] == "api" and r["seq"] == 5
    # Owner DB rolled back: a newer issue with a lower seq.
    clear_published(w)
    store_doc(w, seq=4, shares={B: 1.0}, issued_block=w.chain.head)
    w.chain.advance(RATE_LIMIT + 1)
    r = await cp.once()
    assert r["source"] == "last_good" and r["reason"]["code"] == SEQ_REGRESSED
    assert r["seq"] == 5 and r["weights"] == {str(await uid_of(w, A)): 1.0}
    assert cp.state.last_seq == 5


async def test_same_seq_older_issue_rejected(world):
    w = world
    w.chain.advance(RATE_LIMIT + 1)
    A = w.hk(w.miners["A"])
    issued = w.chain.head
    store_doc(w, seq=3, shares={A: 1.0}, issued_block=issued)
    cp = Copier(w.chain, w.cfg(), w.validator)
    assert (await cp.once())["seq"] == 3
    assert cp.state.last_issued_block == issued
    clear_published(w)
    store_doc(w, seq=3, shares={A: 1.0}, issued_block=issued - 5)
    with pytest.raises(VectorRejected) as e:
        await cp.fetch()
    assert e.value.code == SEQ_REGRESSED


async def test_stale_vector_falls_back_then_burns(world):
    w = world
    cp, first = await copied(w)  # max_staleness 100, valid_for 500
    w.chain.advance(150)  # owner stopped re-issuing
    r = await cp.once()
    assert r["reason"]["code"] == STALE
    assert r["source"] == "last_good" and r["weights"] == first["weights"] and r["set"]
    # A fresh validator with no last good vector burns on the same stale vector.
    other = w.chain.wallet("validator2")
    w.chain.register(NETUID, other, permit=True)
    cp2 = Copier(w.chain, w.cfg(), other)
    r2 = await cp2.once(dry_run=True)
    assert r2["source"] == "burn" and r2["reason"]["code"] == STALE


async def test_freshness_boundaries(world):
    w = world
    w.chain.advance(5)
    issued = w.chain.head
    store_doc(w, seq=1, shares={w.cfg().owner_hotkey: 1.0}, issued_block=issued, valid_for=500)
    cp = Copier(w.chain, w.cfg(), w.validator)  # max_staleness 100
    doc, _, _ = await cp.fetch(block=issued + 100)
    assert doc.seq == 1
    with pytest.raises(VectorRejected) as e:
        await cp.fetch(block=issued + 101)
    assert e.value.code == STALE

    cp_loose = Copier(w.chain, w.cfg(**{"validator.max_staleness_blocks": 10_000}), w.validator)
    await cp_loose.fetch(block=issued + 500)
    with pytest.raises(VectorRejected) as e:
        await cp_loose.fetch(block=issued + 501)
    assert e.value.code == EXPIRED


async def test_deregistered_hotkey_maps_to_burn(world):
    w = world
    cp, first = await copied(w)
    A = w.hk(w.miners["A"])
    w.chain.deregister(NETUID, A)
    w.chain.advance(RATE_LIMIT + 1)
    await w.setter().publish()  # owner re-issues the same vector (A still in it)
    r = await cp.once()
    assert r["source"] == "api" and r["set"], r
    assert r["weights"] == {"0": 1.0}
    me = await uid_of(w, w.hk(w.validator))
    assert await w.chain.weights_row(NETUID, me) == {0: 1.0}


async def test_uid_hint_in_vector_is_ignored(world):
    w = world
    w.chain.advance(RATE_LIMIT + 1)
    A, B = w.hk(w.miners["A"]), w.hk(w.miners["B"])
    uid_b = await uid_of(w, B)
    doc = build_doc(netuid=NETUID, mechid=0, seq=1, round_id="r1", issued_block=w.chain.head,
                    valid_for_blocks=500, version_key=0, hotkey_shares={A: 1.0}, mg=None)
    doc.weights[0]["uid"] = uid_b  # a wrong hint
    body = doc.encode()
    w.db.add_published(seq=1, round_id="r1", issued_block=w.chain.head, valid_until_block=doc.valid_until_block,
                       body=body, signature_hex="0x" + w.chain.sign(w.owner, body).hex(), shares={A: 1.0})
    cp = Copier(w.chain, w.cfg(), w.validator)
    r = await cp.once()
    assert r["weights"] == {str(await uid_of(w, A)): 1.0}


# --------------------------------------------------------------------------- pacing


async def test_rate_limited_skip_makes_no_chain_call(world):
    w = world
    cp, first = await copied(w)
    last_update = (await w.chain.metagraph(NETUID)).by_hotkey(w.hk(w.validator)).last_update
    w.chain.advance(50)
    # Even a changed vector must wait for the rate limit.
    store_doc(w, seq=2, shares={w.hk(w.miners["B"]): 1.0})
    before = len(w.chain.calls)
    r = await cp.once(force=True)
    assert r["set"] is False and r["skipped"] == "rate_limited"
    assert r["retry_after_block"] == last_update + RATE_LIMIT + 1
    assert len(w.chain.calls) == before
    assert len(validator_calls(w)) == 1


async def test_not_due_when_unchanged_then_set_when_changed_or_due(world):
    w = world
    cp, first = await copied(w, **{"validator.set_interval_blocks": 300})
    last_update = (await w.chain.metagraph(NETUID)).by_hotkey(w.hk(w.validator)).last_update
    w.chain.advance(RATE_LIMIT + 10)
    await w.setter().publish(force=True)  # fresh re-issue, same shares
    r = await cp.once()
    assert r["set"] is False and r["skipped"] == "not_due"
    assert r["next_block"] == last_update + 300
    assert len(validator_calls(w)) == 1

    # force overrides not_due
    r = await cp.once(force=True)
    assert r["set"], r
    assert len(validator_calls(w)) == 2

    # a changed vector is set as soon as the rate limit allows
    w.chain.advance(RATE_LIMIT + 1)
    store_doc(w, seq=2, shares={w.hk(w.miners["B"]): 1.0})
    r = await cp.once()
    assert r["set"] and r["seq"] == 2, r
    assert len(validator_calls(w)) == 3

    # unchanged, but the interval elapsed: keep-alive set
    w.chain.advance(300)
    store_doc(w, seq=2, shares={w.hk(w.miners["B"]): 1.0})  # owner re-issue
    r = await cp.once()
    assert r["set"], r
    assert len(validator_calls(w)) == 4


async def test_failed_chain_set_is_not_recorded_as_last_set(world):
    w = world
    await published_round(w)
    cp = Copier(w.chain, w.cfg(), w.validator)
    w.chain.fail_next["set_weights"] = ("RATE_LIMITED", "SettingWeightsTooFast")
    r = await cp.once()
    assert r["set"] is False and r["tx"]["error_code"] == "RATE_LIMITED"
    assert cp.state.last_set_weights == {} and cp.state.last_set_block is None
    r = await cp.once()  # retries next pass, not "not_due"
    assert r["set"], r


# --------------------------------------------------------------------------- state / dry-run


async def test_state_file_persisted_and_reloaded(world):
    w = world
    cp, first = await copied(w)
    path = w.home / "validator" / str(NETUID) / f"{w.hk(w.validator)}.json"
    assert cp.state_path == path and path.exists()
    data = json.loads(path.read_text())
    served = bytes(w.db.latest_published()["vector_json"]).decode()
    assert data["last_seq"] == 1 and data["last_doc"] == served
    assert data["last_set_weights"] == first["weights"] and data["last_set_source"] == "api"

    # A restarted validator, owner API down: still re-sets the last good vector.
    api_down()
    w.chain.advance(RATE_LIMIT + 1)
    cp2 = Copier(w.chain, w.cfg(), w.validator)
    assert cp2.state.last_seq == 1
    r = await cp2.once()
    assert r["source"] == "last_good" and r["weights"] == first["weights"] and r["set"]


async def test_state_reload_keeps_seq_regression_protection(world):
    w = world
    w.chain.advance(RATE_LIMIT + 1)
    store_doc(w, seq=5, shares={w.hk(w.miners["A"]): 1.0})
    await Copier(w.chain, w.cfg(), w.validator).once()
    clear_published(w)
    store_doc(w, seq=1, shares={w.hk(w.miners["B"]): 1.0})
    cp2 = Copier(w.chain, w.cfg(), w.validator)
    with pytest.raises(VectorRejected) as e:
        await cp2.fetch()
    assert e.value.code == SEQ_REGRESSED


async def test_corrupt_state_file_starts_fresh(world):
    w = world
    path = w.home / "validator" / str(NETUID) / f"{w.hk(w.validator)}.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    w.chain.advance(RATE_LIMIT + 1)
    cp = Copier(w.chain, w.cfg(), w.validator)
    assert cp.state.last_seq is None
    r = await cp.once()
    assert r["source"] == "burn" and r["set"]


async def test_dry_run_returns_plan_and_does_not_set(world):
    w = world
    await published_round(w)
    cp = Copier(w.chain, w.cfg(), w.validator)
    r = await cp.once(dry_run=True)
    assert r["dry_run"] is True and r["set"] is False
    assert r["plan"]["op"] == "set_weights" and r["plan"]["signer_address"] == w.hk(w.validator)
    assert r["source"] == "api" and "tx" not in r
    assert validator_calls(w) == []
    me = await uid_of(w, w.hk(w.validator))
    assert await w.chain.weights_row(NETUID, me) == {}


async def test_dry_run_inside_rate_limit_still_plans(world):
    w = world
    cp, _ = await copied(w)
    r = await cp.once(dry_run=True)
    assert "plan" in r and r["set"] is False and "skipped" not in r
    assert len(validator_calls(w)) == 1


async def test_dry_run_writes_no_state(world):
    w = world
    await published_round(w)
    cp = Copier(w.chain, w.cfg(), w.validator)
    await cp.once(dry_run=True)
    assert not cp.state_path.exists()
    assert Copier(w.chain, w.cfg(), w.validator).state.last_seq is None


async def test_confirm_declined_makes_no_call(world):
    w = world
    await published_round(w)
    cp = Copier(w.chain, w.cfg(), w.validator)
    seen = []

    def decline(kind, plan, ctx):
        seen.append(plan)
        raise RuntimeError("declined")

    with pytest.raises(RuntimeError):
        await cp.once(confirm=decline)
    assert len(seen) == 1 and seen[0].op == "set_weights"
    assert validator_calls(w) == []
    r = await cp.once(confirm=lambda kind, plan, ctx: None)
    assert r["set"], r


# --------------------------------------------------------------------------- WeightSetter


async def test_setter_seq_bumps_only_on_change(world):
    w = world
    s = w.setter()
    owner = w.cfg().owner_hotkey
    A, B = w.hk(w.miners["A"]), w.hk(w.miners["B"])

    p1 = await s.publish()  # nothing scored yet: 100 % burn
    assert p1["published"] and p1["seq"] == 1 and p1["round_id"] is None
    assert [e["hotkey"] for e in p1["weights"]] == [owner]

    again = await s.publish()  # not due yet
    assert again["published"] is False and again["seq"] == 1
    assert again["next_reissue_block"] == p1["issued_block"] + TEMPO

    w.chain.advance(TEMPO)
    p2 = await s.publish()  # re-issue: same seq, new issued_block
    assert p2["published"] and p2["seq"] == 1 and not p2["changed"]
    assert p2["issued_block"] == p1["issued_block"] + TEMPO
    assert p2["valid_until_block"] == p2["issued_block"] + 500
    served = w.db.latest_published()
    assert served["seq"] == 1 and served["issued_block"] == p2["issued_block"]

    policy(w, "r1", 1, {A: 0.5, owner: 0.5})
    p3 = await s.publish()  # shares changed
    assert p3["published"] and p3["seq"] == 2 and p3["changed"] and p3["round_id"] == "r1"

    policy(w, "r2", 2, {A: 0.5, owner: 0.5})
    p4 = await s.publish()  # same shares, new round
    assert p4["published"] and p4["seq"] == 3 and p4["round_id"] == "r2"

    p5 = await s.publish(force=True)  # forced re-issue keeps seq
    assert p5["published"] and p5["seq"] == 3 and not p5["changed"]

    policy(w, "r3", 3, {B: 1.0})
    w.chain.advance(1)
    p6 = await s.publish()
    assert p6["seq"] == 4


async def test_setter_published_vector_verifies_and_is_served(world):
    w = world
    await published_round(w)
    async with httpx.AsyncClient(transport=api_client._transport, base_url="http://owner.test") as c:
        r = await c.get("/v1/weights/latest")
    assert r.status_code == 200
    sig = bytes.fromhex(r.headers["X-Niome-Signature"].removeprefix("0x"))
    assert w.chain.verify(w.cfg().owner_hotkey, r.content, sig)
    assert r.headers["X-Niome-Signer"] == w.cfg().owner_hotkey


async def test_setter_set_on_chain_rate_limited_then_retries(world):
    w = world
    await published_round(w)
    s = w.setter()
    w.chain.fail_next["set_weights"] = ("RATE_LIMITED", "SettingWeightsTooFast")
    r = await s.set_on_chain()
    assert r["set"] is False and r["tx"]["error_code"] == "RATE_LIMITED"
    assert w.db.last_weights_set() is None  # no successful set recorded
    failed = w.db.last_weights_set(ok_only=False)
    assert failed["ok"] == 0 and failed["error_code"] == "RATE_LIMITED" and failed["seq"] == 1

    r = await s.set_on_chain()  # next tick
    assert r["set"], r
    assert w.db.last_weights_set()["ok"] == 1
    uid_a = await uid_of(w, w.hk(w.miners["A"]))
    assert await w.chain.weights_row(NETUID, 0) == {0: 0.5, uid_a: 0.5}


async def test_setter_respects_own_rate_limit_without_chain_call(world):
    w = world
    await published_round(w)
    s = w.setter()
    assert (await s.set_on_chain())["set"]
    before = len(set_calls(w))
    w.chain.advance(10)
    r = await s.set_on_chain(force=True)
    assert r["set"] is False and r["reason"] == "rate_limited"
    assert len(set_calls(w)) == before


async def test_setter_wallet_mismatch_is_config_error(world):
    w = world
    s = WeightSetter(w.db, w.chain, w.cfg(), w.validator)
    with pytest.raises(ConfigError) as e:
        await s.publish()
    assert e.value.code == "WALLET_MISMATCH"
    assert w.db.latest_published() is None
    with pytest.raises(ConfigError):
        await s.set_on_chain()
    assert set_calls(w) == []


async def test_setter_owner_and_copier_agree_on_chain(world):
    """The owner's row and the copier's row are the same vector (doc §8.1 "same vector as chain")."""
    w = world
    await published_round(w)
    assert (await w.setter().set_on_chain())["set"]
    cp = Copier(w.chain, w.cfg(), w.validator)
    assert (await cp.once())["set"]
    me = await uid_of(w, w.hk(w.validator))
    assert await w.chain.weights_row(NETUID, me) == await w.chain.weights_row(NETUID, 0)
