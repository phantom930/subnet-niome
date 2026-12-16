"""Weights policy (doc §7) and the signed weight-vector document (doc §8.1).

Pure-logic tests for core/weights.py (one king on the weighted total score), plus
OwnerService.score_round over several rounds on the fake chain (king persistence,
MU margin, the no-loss rule, burn).
"""

from __future__ import annotations

import json

import pytest

from niome_subnet.core.chain import MetagraphView, Neuron
from niome_subnet.core.weights import (
    KING,
    MAX_DOC_BYTES,
    MAX_ENTRIES,
    SCHEMA,
    Champion,
    Contender,
    VectorDoc,
    VectorError,
    build_doc,
    decide_king,
    is_eligible,
    king_shares,
    normalize,
    parse_doc,
    to_uids,
    total_score,
)
from niome_subnet.miner.submit import MinerService

from .conftest import NETUID

MU = 0.01
BURN = "5BURN"
SHARES = {"short_read": 0.5, "long_read": 0.5}
STOCK = {"short_read": 0.60, "long_read": 0.60}
OK = {"short_read": "accepted", "long_read": "accepted"}


# ----------------------------------------------------------------------------- helpers


def con(hk: str, final: float, block: int = 100, xt: int = 1) -> Contender:
    return Contender(hotkey=hk, final=final, commit_block=block, commit_xt=xt)


def king(hk: str, total: float, won: int = 1, block: int = 10, xt: int = 1) -> Champion:
    return Champion(track=KING, hotkey=hk, final=total, commit_block=block, commit_xt=xt,
                    round_id=f"r{won:04d}", won_round_seq=won)


def decide(contenders, current=None, *, seq: int = 2, mu: float = MU):
    return decide_king(contenders, current, round_id=f"r{seq:04d}", round_seq=seq, mu=mu)


def mg(*hotkeys: str, owner: str = BURN) -> MetagraphView:
    """Metagraph with the owner at UID 0 and the given hotkeys at UIDs 1..n."""
    neurons = [Neuron(uid=0, hotkey=owner, coldkey="ck0", validator_permit=True, last_update=0)]
    for i, hk in enumerate(hotkeys, start=1):
        neurons.append(Neuron(uid=i, hotkey=hk, coldkey=f"ck{i}", validator_permit=False, last_update=0))
    return MetagraphView(netuid=NETUID, block=100, owner_hotkey=owner, owner_coldkey="ck0", tempo=10,
                         neurons=neurons)


def good_doc_dict(**over) -> dict:
    d = {"schema": SCHEMA, "netuid": 55, "mechid": 0, "seq": 3, "round_id": "r0003", "issued_block": 1000,
         "valid_until_block": 1500, "version_key": 0,
         "weights": [{"hotkey": "5A", "uid": 1, "weight": 0.5}, {"hotkey": BURN, "uid": 0, "weight": 0.5}]}
    d.update(over)
    return d


def raw(d) -> bytes:
    return json.dumps(d).encode()


# ----------------------------------------------------------------------------- total score


def test_total_score_weights_tracks_by_share():
    assert total_score({"short_read": 0.8, "long_read": 0.6}, {"short_read": 0.2, "long_read": 0.8}) \
        == pytest.approx(0.64)


def test_total_score_missing_or_nan_track_counts_zero():
    assert total_score({"short_read": 0.8}, SHARES) == pytest.approx(0.4)
    assert total_score({"short_read": 0.8, "long_read": float("nan")}, SHARES) == pytest.approx(0.4)


def test_total_score_ignores_tracks_outside_the_shares():
    assert total_score({"short_read": 0.8, "other": 1.0}, {"short_read": 1.0}) == pytest.approx(0.8)


# ----------------------------------------------------------------------------- eligibility


@pytest.mark.parametrize("finals,gates,ok", [
    ({"short_read": 0.70, "long_read": 0.70}, OK, True),
    ({"short_read": 0.80, "long_read": 0.60}, OK, True),     # tie with stock on one track is not a loss
    ({"short_read": 0.90, "long_read": 0.59}, OK, False),    # loses long_read despite a high total
    ({"short_read": 0.60, "long_read": 0.60}, OK, False),    # total equals stock total
    ({"short_read": 0.90}, OK, False),                       # long_read missing
    ({"short_read": 0.80, "long_read": 0.80}, {"short_read": "accepted", "long_read": "rejected"}, False),
    ({"short_read": 0.80, "long_read": float("nan")}, OK, False),
])
def test_is_eligible(finals, gates, ok):
    assert is_eligible(gates, finals, STOCK, SHARES) is ok


def test_is_eligible_without_stock_for_a_track_is_false():
    assert not is_eligible(OK, {"short_read": 0.8, "long_read": 0.8}, {"short_read": 0.6}, SHARES)


def test_is_eligible_uses_the_shares_for_the_total():
    # 0.9*0.61 + 0.1*0.60 = 0.609 > 0.60
    assert is_eligible(OK, {"short_read": 0.61, "long_read": 0.60}, STOCK, {"short_read": 0.9, "long_read": 0.1})


# ----------------------------------------------------------------------------- decide_king


def test_no_contenders_no_king_gives_no_winner():
    d = decide([])
    assert d.winner is None and d.reason == "no eligible submission" and d.best_total is None


def test_first_eligible_becomes_king():
    d = decide([con("A", 0.70)], seq=1)
    assert d.winner.hotkey == "A" and d.winner.track == KING and d.reason == "new king"
    assert d.winner.won_round_seq == 1 and d.winner.round_id == "r0001"


def test_highest_total_wins_among_several():
    d = decide([con("A", 0.70, block=1), con("B", 0.75, block=2), con("C", 0.72, block=3)])
    assert d.winner.hotkey == "B" and d.best_total == 0.75


def test_exact_tie_goes_to_earlier_block_then_lower_xt():
    assert decide([con("B", 0.7, block=20), con("A", 0.7, block=10)]).winner.hotkey == "A"
    assert decide([con("B", 0.7, block=10, xt=3), con("A", 0.7, block=10, xt=2)]).winner.hotkey == "A"


def test_close_scores_do_not_favour_the_earlier_commit():
    """No CI-overlap rule: the highest total wins even by a hair."""
    assert decide([con("A", 0.700, block=1), con("B", 0.701, block=2)]).winner.hotkey == "B"


def test_challenger_within_mu_keeps_king():
    d = decide([con("B", 0.705)], king("A", 0.70))
    assert d.winner.hotkey == "A" and d.reason == "king kept the crown" and d.winner.won_round_seq == 1


def test_challenger_exactly_mu_above_king_does_not_win():
    assert decide([con("B", 0.71)], king("A", 0.70)).winner.hotkey == "A"


def test_challenger_beyond_mu_takes_the_crown():
    d = decide([con("B", 0.7101)], king("A", 0.70), seq=5)
    assert d.winner.hotkey == "B" and d.reason == "challenger beat the king by more than MU"
    assert d.winner.won_round_seq == 5


def test_highest_of_several_challengers_beyond_mu_wins():
    d = decide([con("B", 0.75, block=1), con("C", 0.80, block=2), con("D", 0.705, block=0)], king("A", 0.70))
    assert d.winner.hotkey == "C"


def test_mu_zero_tie_keeps_king_any_gain_wins():
    assert decide([con("B", 0.70)], king("A", 0.70), mu=0.0).winner.hotkey == "A"
    assert decide([con("B", 0.7000001)], king("A", 0.70), mu=0.0).winner.hotkey == "B"


def test_king_holds_with_no_challenger():
    d = decide([], king("A", 0.70))
    assert d.winner.hotkey == "A" and d.reason == "king holds, no eligible challenger"


def test_king_never_expires():
    d = decide([], king("A", 0.70, won=1), seq=1000)
    assert d.winner.hotkey == "A" and d.winner.won_round_seq == 1


def test_non_finite_totals_are_ignored():
    d = decide([con("A", float("nan")), con("B", float("inf") * 0)])
    assert d.winner is None


def test_listing_is_king_first_then_commit_order():
    d = decide([con("C", 0.6, block=30), con("B", 0.6, block=20)], king("A", 0.70))
    assert [c["hotkey"] for c in d.contenders] == ["A", "B", "C"]
    assert d.contenders[0]["king"] and not d.contenders[1]["king"]


def test_decision_dict_is_tagged_king():
    assert decide([con("A", 0.7)]).to_dict()["track"] == KING


# ----------------------------------------------------------------------------- king_shares


def test_king_shares_king_gets_everything():
    assert king_shares(king("A", 0.7), BURN) == {"A": 1.0}


def test_king_shares_no_king_burns():
    assert king_shares(None, BURN) == {BURN: 1.0}


# ----------------------------------------------------------------------------- to_uids / normalize


def test_to_uids_maps_registered_hotkeys():
    assert to_uids({"A": 0.5, "B": 0.5}, mg("A", "B")) == {1: 0.5, 2: 0.5}


def test_to_uids_unregistered_hotkey_goes_to_burn_uid_and_merges():
    out = to_uids({"A": 0.25, "GONE": 0.25, BURN: 0.5}, mg("A"))
    assert out == {1: 0.25, 0: 0.75}


def test_to_uids_explicit_burn_uid():
    assert to_uids({"GONE": 1.0}, mg("A"), burn_uid=1) == {1: 1.0}


def test_to_uids_without_owner_in_metagraph_raises():
    m = mg("A", owner="NOT_REGISTERED")
    m.neurons = [n for n in m.neurons if n.uid != 0]
    with pytest.raises(ValueError):
        to_uids({"A": 1.0}, m)


def test_to_uids_drops_nonpositive_and_falls_back_to_burn():
    assert to_uids({"A": 0.0, "B": -1.0}, mg("A", "B")) == {0: 1.0}


def test_normalize():
    assert normalize({1: 2.0, 2: 6.0, 3: 0.0}) == {1: 0.25, 2: 0.75}
    assert normalize({1: 0.0}) == {}


# ----------------------------------------------------------------------------- vector document


def _doc(**over) -> VectorDoc:
    kw = dict(netuid=55, mechid=0, seq=4, round_id="r0004", issued_block=1000, valid_for_blocks=500,
              version_key=0, hotkey_shares={"B": 0.25, "A": 0.25, BURN: 0.5}, mg=mg("A"))
    kw.update(over)
    return build_doc(**kw)


def test_build_doc_fields_and_entries():
    d = _doc()
    assert d.valid_until_block == 1500
    assert [e["hotkey"] for e in d.weights] == sorted(["A", "B", BURN])
    by = {e["hotkey"]: e for e in d.weights}
    assert by["A"]["uid"] == 1 and by[BURN]["uid"] == 0
    assert by["B"]["uid"] is None  # not registered: uid hint is null, hotkey still carries the share
    assert d.shares() == {"A": 0.25, "B": 0.25, BURN: 0.5}


def test_build_doc_drops_zero_shares_and_rounds():
    d = _doc(hotkey_shares={"A": 1 / 3, "Z": 0.0, BURN: 2 / 3})
    by = {e["hotkey"]: e["weight"] for e in d.weights}
    assert by == {"A": round(1 / 3, 12), BURN: round(2 / 3, 12)}


def test_encode_is_canonical_sorted_compact():
    body = _doc().encode()
    assert isinstance(body, bytes)
    assert b" " not in body and b"\n" not in body
    parsed = json.loads(body)
    assert body == json.dumps(parsed, sort_keys=True, separators=(",", ":")).encode()
    assert parsed["schema"] == SCHEMA
    # Top-level keys appear in sorted order in the bytes.
    keys = list(json.loads(body, object_pairs_hook=lambda kv: [k for k, _ in kv]))
    assert keys == sorted(keys)


def test_encode_independent_of_share_insertion_order():
    a = _doc(hotkey_shares={"A": 0.5, BURN: 0.5}).encode()
    b = _doc(hotkey_shares={BURN: 0.5, "A": 0.5}).encode()
    assert a == b


def test_parse_encode_round_trip_is_byte_identical():
    d = _doc()
    body = d.encode()
    p = parse_doc(body)
    assert p.to_json() == d.to_json()
    assert p.encode() == body


def test_parse_doc_accepts_reference_example():
    p = parse_doc(raw(good_doc_dict()))
    assert (p.netuid, p.seq, p.round_id, p.valid_until_block) == (55, 3, "r0003", 1500)
    assert p.shares() == {"5A": 0.5, BURN: 0.5}


def test_parse_doc_accepts_null_round_and_null_uid_and_int_weight():
    p = parse_doc(raw(good_doc_dict(round_id=None, weights=[{"hotkey": BURN, "uid": None, "weight": 1}])))
    assert p.round_id is None and p.weights == [{"hotkey": BURN, "uid": None, "weight": 1.0}]


def test_parse_doc_valid_until_equal_issued_ok():
    parse_doc(raw(good_doc_dict(valid_until_block=1000)))


BAD_DOCS = {
    "wrong schema": good_doc_dict(schema="niome.weights/2"),
    "missing schema": {k: v for k, v in good_doc_dict().items() if k != "schema"},
    "negative netuid": good_doc_dict(netuid=-1),
    "float netuid": good_doc_dict(netuid=55.0),
    "bool mechid": good_doc_dict(mechid=False),
    "string seq": good_doc_dict(seq="3"),
    "zero seq": good_doc_dict(seq=0),
    "missing issued_block": {k: v for k, v in good_doc_dict().items() if k != "issued_block"},
    "valid_until < issued": good_doc_dict(valid_until_block=999),
    "bool version_key": good_doc_dict(version_key=True),
    "int round_id": good_doc_dict(round_id=3),
    "empty weights": good_doc_dict(weights=[]),
    "weights not a list": good_doc_dict(weights={"5A": 1.0}),
    "entry not object": good_doc_dict(weights=["5A"]),
    "missing hotkey": good_doc_dict(weights=[{"uid": 1, "weight": 1.0}]),
    "empty hotkey": good_doc_dict(weights=[{"hotkey": "", "uid": 1, "weight": 1.0}]),
    "negative weight": good_doc_dict(weights=[{"hotkey": "5A", "uid": 1, "weight": 1.0},
                                              {"hotkey": "5B", "uid": 2, "weight": -0.1}]),
    "string weight": good_doc_dict(weights=[{"hotkey": "5A", "uid": 1, "weight": "1.0"}]),
    "bool weight": good_doc_dict(weights=[{"hotkey": "5A", "uid": 1, "weight": True}]),
    "all-zero weights": good_doc_dict(weights=[{"hotkey": "5A", "uid": 1, "weight": 0}]),
    "negative uid": good_doc_dict(weights=[{"hotkey": "5A", "uid": -1, "weight": 1.0}]),
    "bool uid": good_doc_dict(weights=[{"hotkey": "5A", "uid": True, "weight": 1.0}]),
    "float uid": good_doc_dict(weights=[{"hotkey": "5A", "uid": 1.0, "weight": 1.0}]),
    "too many entries": good_doc_dict(weights=[{"hotkey": f"5H{i}", "uid": None, "weight": 1.0}
                                               for i in range(MAX_ENTRIES + 1)]),
}


@pytest.mark.parametrize("name", sorted(BAD_DOCS))
def test_parse_doc_rejects(name):
    with pytest.raises(VectorError):
        parse_doc(raw(BAD_DOCS[name]))


@pytest.mark.parametrize("literal", [b"NaN", b"Infinity", b"-Infinity"])
def test_parse_doc_rejects_non_finite_weight(literal):
    body = raw(good_doc_dict(weights=[{"hotkey": "5A", "uid": 1, "weight": 0.5}])).replace(b"0.5", literal)
    assert literal in body
    with pytest.raises(VectorError):
        parse_doc(body)


@pytest.mark.parametrize("body", [b"", b"not json", b"[1,2]", b"\xff\xfe\x00", b"null", b'"str"'])
def test_parse_doc_rejects_non_documents(body):
    with pytest.raises(VectorError):
        parse_doc(body)


def test_parse_doc_rejects_oversize_even_if_valid_json():
    d = good_doc_dict(round_id="r" + "x" * MAX_DOC_BYTES)
    body = raw(d)
    assert len(body) > MAX_DOC_BYTES
    with pytest.raises(VectorError, match="too large"):
        parse_doc(body)


def test_parse_doc_max_entries_is_allowed():
    d = good_doc_dict(weights=[{"hotkey": f"5H{i}", "uid": None, "weight": 1.0} for i in range(MAX_ENTRIES)])
    assert len(parse_doc(raw(d)).weights) == MAX_ENTRIES


# ----------------------------------------------------------------------------- signature


def test_signature_covers_exact_bytes(world):
    w = world
    body = _doc().encode()
    sig = w.chain.sign(w.owner, body)
    owner_hk = w.hk(w.owner)
    assert w.chain.verify(owner_hk, body, sig)
    # One flipped byte anywhere breaks it.
    for i in (0, len(body) // 2, len(body) - 1):
        tampered = bytearray(body)
        tampered[i] ^= 0x01
        assert not w.chain.verify(owner_hk, bytes(tampered), sig)
    # A re-serialisation with the same content (non-canonical whitespace) is different bytes.
    loose = json.dumps(json.loads(body), sort_keys=True).encode()
    assert loose != body and not w.chain.verify(owner_hk, loose, sig)
    # A different signer does not verify.
    assert not w.chain.verify(w.hk(w.validator), body, sig)
    assert not w.chain.verify(owner_hk, body, w.chain.sign(w.validator, body))


async def test_published_vector_is_signed_canonical_and_parses(world):
    """End of the pipe: what the API serves is the exact signed canonical body."""
    from niome_subnet.api_client import OwnerApi

    w = world
    pub = await w.setter().publish()
    assert pub["published"] and pub["seq"] == 1
    body, sig_hex, signer = await OwnerApi(w.cfg().api_url).weights_latest()
    assert signer == w.cfg().owner_hotkey
    sig = bytes.fromhex(sig_hex.removeprefix("0x"))
    assert w.chain.verify(w.cfg().owner_hotkey, body, sig)
    assert body == json.dumps(json.loads(body), sort_keys=True, separators=(",", ":")).encode()
    doc = parse_doc(body)
    # Nothing scored yet: 100 % burn to the owner hotkey (UID 0).
    assert doc.netuid == NETUID and doc.round_id is None
    assert doc.weights == [{"hotkey": w.cfg().owner_hotkey, "uid": 0, "weight": 1.0}]
    assert doc.valid_until_block == doc.issued_block + 500
    flipped = bytearray(body)
    flipped[-2] ^= 0x01
    assert not w.chain.verify(w.cfg().owner_hotkey, bytes(flipped), sig)


# ----------------------------------------------------------------------------- score_round integration


@pytest.fixture
def bundle(tmp_path):
    p = tmp_path / "bundle.tar"
    p.write_bytes(b"weights")
    return p


async def run_round(w, bundle, submitters: dict[str, dict]) -> dict:
    """One full round. `submitters` maps miner name -> mock score entry ({track: final | {final, gate}})."""
    svc = w.service()
    await svc.create_round("test")
    await svc.open_round(None, "test")
    for name in submitters:
        out = await MinerService(w.chain, w.cfg(), w.miners[name]).submit(bundle)
        assert out["steps"]["commit"]["committed"], out
    await w.watcher().tick()
    w.chain.advance(25)
    await w.watcher().tick()
    v = await svc.verify_round(None, "test")
    assert all(s["status"] == "accepted" for s in v["submissions"]), v
    w.set_scores({"*": {w.hk(w.miners[n]): e for n, e in submitters.items()}})
    await svc.evaluate_round(None, "test")
    s = await svc.score_round(None, "test")
    await svc.close_round(None, "test")
    return s


def _king(score: dict) -> dict:
    return next(d for d in score["decisions"] if d["track"] == KING)


async def test_score_round_king_persists_without_expiry(world, bundle):
    w = world
    burn = w.cfg().owner_hotkey
    a = w.hk(w.miners["A"])

    s0 = await run_round(w, bundle, {})
    assert s0["shares"] == {burn: 1.0} and _king(s0)["reason"] == "no eligible submission"

    s1 = await run_round(w, bundle, {"A": {"short_read": 0.80, "long_read": 0.70}})
    assert s1["shares"] == {a: 1.0}
    k = _king(s1)
    assert k["reason"] == "new king" and k["winner"]["final"] == pytest.approx(0.75)
    assert k["stock_total"] == pytest.approx(0.60)
    assert set(w.db.champions()) == {KING} and w.db.champions()[KING].won_round_seq == 2

    for _ in range(5):  # nobody submits: the king keeps the crown, no TTL
        s = await run_round(w, bundle, {})
        assert s["shares"] == {a: 1.0}
        assert _king(s)["winner"]["won_round_seq"] == 2
    assert json.loads(w.db.policy_vector()["shares_json"]) == {a: 1.0}


async def test_score_round_mu_margin_on_total(world, bundle):
    w = world
    a, b, c = (w.hk(w.miners[n]) for n in "ABC")
    await run_round(w, bundle, {"A": {"short_read": 0.80, "long_read": 0.70}})           # total 0.75
    s2 = await run_round(w, bundle, {"B": {"short_read": 0.70, "long_read": 0.81}})      # 0.755: within MU
    assert s2["shares"] == {a: 1.0} and _king(s2)["reason"] == "king kept the crown"
    s3 = await run_round(w, bundle, {"B": {"short_read": 0.75, "long_read": 0.80},       # 0.775
                                     "C": {"short_read": 0.85, "long_read": 0.75}})      # 0.80: best
    assert s3["shares"] == {c: 1.0}
    assert _king(s3)["reason"] == "challenger beat the king by more than MU"
    assert w.db.champions()[KING].hotkey == c and w.db.champions()[KING].won_round_seq == 3
    assert b not in s3["shares"]


async def test_score_round_loss_on_one_track_is_not_eligible(world, bundle):
    w = world
    burn = w.cfg().owner_hotkey
    a = w.hk(w.miners["A"])
    s1 = await run_round(w, bundle, {
        "A": {"short_read": 0.70, "long_read": 0.65},
        "B": {"short_read": 0.99, "long_read": 0.59},                       # loses long_read
        "C": {"short_read": {"final": 0.99, "gate": "rejected"}, "long_read": 0.9},
    })
    assert s1["shares"] == {a: 1.0}
    assert [x["hotkey"] for x in _king(s1)["contenders"]] == [a]
    # The ineligible scores are still recorded, and the per-track decisions list every scored miner.
    evs = {(e["track"], e["hotkey"]): e for e in w.db.evaluations("r0001")}
    assert evs[("long_read", w.hk(w.miners["B"]))]["final"] == pytest.approx(0.59)
    short = next(d for d in s1["decisions"] if d["track"] == "short_read")
    assert short["stock_final"] == pytest.approx(0.60) and len(short["contenders"]) == 3
    assert burn not in s1["shares"]


async def test_score_round_dry_run_changes_nothing(world, bundle):
    w = world
    svc = w.service()
    await svc.create_round("test")
    await svc.open_round(None, "test")
    out = await MinerService(w.chain, w.cfg(), w.miners["A"]).submit(bundle)
    assert out["steps"]["commit"]["committed"]
    await w.watcher().tick()
    w.chain.advance(25)
    await w.watcher().tick()
    await svc.verify_round(None, "test")
    w.set_scores({"*": {w.hk(w.miners["A"]): {"short_read": 0.8, "long_read": 0.8}}})
    await svc.evaluate_round(None, "test")
    d = await svc.score_round(None, "test", dry_run=True)
    assert d["shares"] == {w.hk(w.miners["A"]): 1.0} and d["changed"] is False
    assert w.db.champions() == {}


async def test_score_round_is_idempotent(world, bundle):
    w = world
    await run_round(w, bundle, {"A": {"short_read": 0.80, "long_read": 0.80}})
    again = await w.service().score_round("r0001", "test")
    assert again["changed"] is False
    assert w.db.champions()[KING].won_round_seq == 1
