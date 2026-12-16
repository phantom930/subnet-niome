"""owner/gates.py: stock and earlier-copy gates, the cap on evaluated submissions, the sketch cache."""

from __future__ import annotations

import math
import random

from niome_subnet.core import similarity as sim
from niome_subnet.owner import gates
from niome_subnet.owner.gates import DUPLICATE_EARLIER, DUPLICATE_STOCK, OVER_CAP, Candidate, Prior, apply_gates

SALT = b"s" * 32
EPS = 1e-3
TRACK = "short_read"


def model(seed: int) -> list:
    """A small model: one tensor larger than SKETCH_K (sampled) and one bias (kept whole)."""
    rng = random.Random(seed)
    return [("conv/kernel", (40, 64), [rng.gauss(0.0, 0.05) for _ in range(40 * 64)]),
            ("conv/bias", (64,), [rng.gauss(0.0, 0.01) for _ in range(64)])]


def noisy(tensors: list, rel: float, seed: int = 9) -> list:
    """Every value scaled by (1 + rel * g): the distance to `tensors` is about rel."""
    rng = random.Random(seed)
    return [(name, shape, [v * (1.0 + rel * rng.gauss(0.0, 1.0)) for v in vals]) for name, shape, vals in tensors]


def cand(hotkey: str, tensors: list, *, track: str = TRACK, stock: float = math.inf) -> Candidate:
    d = sim.dump_from_values(tensors)
    return Candidate(hotkey, track, sim.fingerprint(d), stock, sim.make_sketch(d, SALT))


def prior(round_id: str, hotkey: str, tensors: list, *, salt: bytes = SALT) -> Prior:
    d = sim.dump_from_values(tensors)
    return Prior(round_id, hotkey, sim.fingerprint(d), sim.make_sketch(d, salt))


def run(candidates: list[Candidate], priors: dict | None = None, *, max_evaluated: int = 0) -> list:
    return apply_gates(candidates, priors or {}, round_id="r2", eps=EPS, max_evaluated=max_evaluated)


def test_stock_copy_is_rejected_and_a_distant_model_passes():
    stock_copy, distinct = run([cand("hkA", model(1), stock=0.0), cand("hkB", model(2), stock=0.4)])
    assert (stock_copy.hotkey, stock_copy.track, stock_copy.gate) == ("hkA", TRACK, DUPLICATE_STOCK)
    assert stock_copy.details == {"distance": 0.0, "nearest": {"kind": "stock"}}
    assert distinct.gate is None and distinct.details == {"distance": 0.4, "nearest": {"kind": "stock"}}


def test_equal_fingerprint_of_an_earlier_round_is_a_copy_even_without_a_comparable_sketch():
    # The prior's sketch was made with another salt (distance inf): the fingerprint alone decides.
    priors = {TRACK: [prior("r1", "hkOld", model(1), salt=b"t" * 32)]}
    [d] = run([cand("hkA", model(1))], priors)
    assert d.gate == DUPLICATE_EARLIER
    assert d.details == {"distance": 0.0, "nearest": {"kind": "earlier", "round_id": "r1", "hotkey": "hkOld"}}


def test_near_copy_within_eps_is_rejected_and_a_noisier_model_passes():
    priors = {TRACK: [prior("r1", "hkOld", model(3)), prior("r1", "hkBase", model(1))]}
    near, far, unrelated = run([cand("hkA", noisy(model(1), 1e-4)), cand("hkB", noisy(model(1), 5e-3)),
                                cand("hkC", model(2))], priors)
    assert near.gate == DUPLICATE_EARLIER and near.details["nearest"]["hotkey"] == "hkBase"
    assert 0 < near.details["distance"] < EPS
    # Above eps the model passes; its distance is reported up to the cutoff (10 x eps), None beyond it.
    assert far.gate is None and EPS < far.details["distance"] < gates.CUTOFF_FACTOR * EPS
    assert far.details["nearest"] == {"kind": "earlier", "round_id": "r1", "hotkey": "hkBase"}
    assert unrelated.gate is None
    assert unrelated.details == {"distance": None, "nearest": {"kind": "stock"}}


def test_same_round_first_passes_and_later_copies_are_rejected_regardless_of_hotkey():
    priors = {TRACK: [prior("r1", "hkOld", model(3))]}
    decisions = run([
        cand("hkA", model(1)),
        cand("hkB", model(1)),                        # exact copy by another hotkey
        cand("hkC", noisy(model(1), 1e-4)),           # near copy
        cand("hkA", model(1), track="long_read"),     # the same model on another track is not compared
    ], priors)
    assert [d.gate for d in decisions] == [None, DUPLICATE_EARLIER, DUPLICATE_EARLIER, None]
    first = {"kind": "earlier", "round_id": "r2", "hotkey": "hkA"}
    assert decisions[1].details == {"distance": 0.0, "nearest": first}
    assert decisions[2].details["nearest"] == first
    assert len(priors[TRACK]) == 1  # the caller's priors are not changed


def test_over_cap_counts_submissions_with_a_passing_track_in_chain_order():
    candidates = [
        cand("hkA", model(1)), cand("hkA", model(1), track="long_read"),
        cand("hkB", model(2), stock=0.0),             # no passing track: does not count
        cand("hkC", model(3)),
        cand("hkD", model(4)), cand("hkD", model(4), track="long_read"),
        cand("hkE", model(4)),                        # copies hkD's over-cap model: still a copy
    ]
    decisions = run(candidates, max_evaluated=2)
    assert [(d.hotkey, d.gate) for d in decisions] == [
        ("hkA", None), ("hkA", None), ("hkB", DUPLICATE_STOCK), ("hkC", None),
        ("hkD", OVER_CAP), ("hkD", OVER_CAP), ("hkE", DUPLICATE_EARLIER)]
    assert [d.gate for d in run(candidates, max_evaluated=0)][4:] == [None, None, DUPLICATE_EARLIER]


def test_over_cap_orders_submissions_by_first_appearance():
    # hkA's first track is a stock copy, its second passes after hkB's: hkA still comes first.
    decisions = run([cand("hkA", model(1), stock=0.0), cand("hkB", model(2)),
                     cand("hkA", model(3), track="long_read")], max_evaluated=1)
    assert [d.gate for d in decisions] == [DUPLICATE_STOCK, OVER_CAP, None]


def test_cached_sketch_loads_each_file_once(tmp_path):
    s = cand("hkA", model(1)).sketch
    path = tmp_path / "hkA.sk"
    sim.save_sketch(s, path)
    loaded = gates.cached_sketch(str(path))
    assert loaded.values == s.values and loaded.names == s.names and loaded.norms == s.norms
    path.unlink()
    assert gates.cached_sketch(str(path)) is loaded
