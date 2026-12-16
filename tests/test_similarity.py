"""core/similarity.py: dump reading, fingerprints, salted sketches, distances and sketch files."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import random
from pathlib import Path

import pytest

from niome_subnet.core import similarity as sim
from niome_subnet.core.similarity import DumpError

SALT = b"s" * 32
EPS = 1e-3


def gauss(n: int, sigma: float, rng: random.Random) -> list[float]:
    return [rng.gauss(0.0, sigma) for _ in range(n)]


def model(seed: int = 1) -> list:
    """A small InceptionV3-like model: two tensors larger than SKETCH_K, a bias and a scalar."""
    rng = random.Random(seed)
    return [
        ("conv/kernel", (3, 3, 32, 64), gauss(3 * 3 * 32 * 64, 0.05, rng)),
        ("logits/kernel", (2048, 4), gauss(2048 * 4, 0.03, rng)),
        ("logits/bias", (64,), gauss(64, 0.01, rng)),
        ("bn/epsilon", (), [0.001]),
    ]


def noisy(tensors: list, rel: float, seed: int = 9) -> list:
    """b_i = a_i * (1 + rel * g_i): |b - a| is about rel * |a| for every tensor."""
    rng = random.Random(seed)
    return [(name, shape, [v * (1.0 + rel * rng.gauss(0.0, 1.0)) for v in vals]) for name, shape, vals in tensors]


def both(a: list, b: list, **kw) -> tuple[float, float]:
    """(sketch distance, exact distance) of two models."""
    da, db = sim.dump_from_values(a), sim.dump_from_values(b)
    return sim.distance(sim.make_sketch(da, SALT), sim.make_sketch(db, SALT), **kw), sim.exact_distance(da, db, **kw)


# ----------------------------------------------------------------------------- dumps and fingerprints
def test_write_read_round_trip_and_fingerprint(tmp_path):
    d = sim.dump_from_values(model())
    sim.write_dump(tmp_path / "d", d)
    back = sim.read_dump(tmp_path / "d", layout=d.layout)
    assert back.layout == d.layout and back.values == d.values
    assert sim.fingerprint(back) == sim.fingerprint(d) == sim.fingerprint(sim.dump_from_values(model()))
    assert [(n, s) for n, s, _ in back.tensors()] == [("conv/kernel", 0), ("logits/kernel", 18432),
                                                      ("logits/bias", 26624), ("bn/epsilon", 26688)]


def test_fingerprint_sensitive_to_one_value_and_to_shape():
    base = sim.fingerprint(sim.dump_from_values(model()))
    tweaked = model()
    tweaked[1][2][100] += 1e-6  # one value of one tensor
    assert sim.fingerprint(sim.dump_from_values(tweaked)) != base
    reshaped = [(n, (4, 2048) if n == "logits/kernel" else s, v) for n, s, v in model()]
    assert sim.fingerprint(sim.dump_from_values(reshaped)) != base


def write_bad(tmp_path: Path, edit=None, bin_extra: bytes = b"") -> Path:
    """A valid dump dir, then `edit(doc)` applied to tensors.json and `bin_extra` appended to tensors.bin."""
    d = tmp_path / "bad"
    sim.write_dump(d, sim.dump_from_values(model()))
    if edit:
        doc = json.loads((d / sim.DUMP_JSON).read_text())
        edit(doc)
        (d / sim.DUMP_JSON).write_text(json.dumps(doc))
    with open(d / sim.DUMP_BIN, "ab") as f:
        f.write(bin_extra)
    return d


@pytest.mark.parametrize("edit, extra, msg", [
    (lambda doc: doc["tensors"][1].update(offset=doc["tensors"][1]["offset"] + 4), b"", "does not start at byte"),
    (lambda doc: doc["tensors"][0].update(offset=False), b"", "does not start at byte"),
    (lambda doc: doc["tensors"][2].update(shape=[64.0]), b"", "bad shape"),
    (lambda doc: doc["tensors"][2].update(shape=[2] * 100_000), b"", "more values than"),
    (lambda doc: doc.update(version=2), b"", "must be"),
    (None, b"\0\0\0\0", "has 106760 bytes"),
])
def test_read_dump_refuses_bad_layouts(tmp_path, edit, extra, msg):
    with pytest.raises(DumpError, match=msg) as e:
        sim.read_dump(write_bad(tmp_path, edit, extra))
    assert e.value.code == "DUMP_INVALID"


def test_read_dump_refuses_layout_mismatch_bad_json_and_non_regular_files(tmp_path):
    d = write_bad(tmp_path)
    layout = sim.dump_from_values(model()).layout
    assert sim.read_dump(d, layout=layout).layout == layout
    for other in (layout[:-1], [("x", s) if n == "logits/bias" else (n, s) for n, s in layout],
                  [(n, (4, 2048)) if n == "logits/kernel" else (n, s) for n, s in layout]):
        with pytest.raises(DumpError, match="differ from the model"):
            sim.read_dump(d, layout=other)

    good_json = (d / sim.DUMP_JSON).read_bytes()
    (d / sim.DUMP_JSON).write_text("[" * 100_000)
    with pytest.raises(DumpError, match="not valid JSON"):
        sim.read_dump(d)
    (d / sim.DUMP_JSON).write_bytes(b" " * (sim.MAX_DUMP_JSON_BYTES + 1))
    with pytest.raises(DumpError, match="larger than"):
        sim.read_dump(d)
    (d / sim.DUMP_JSON).write_bytes(good_json)

    real = tmp_path / "real.bin"
    (d / sim.DUMP_BIN).rename(real)
    (d / sim.DUMP_BIN).symlink_to(real)
    with pytest.raises(DumpError, match="cannot open tensors.bin"):
        sim.read_dump(d)
    (d / sim.DUMP_BIN).unlink()
    os.mkfifo(d / sim.DUMP_BIN)  # must not block
    with pytest.raises(DumpError, match="not a regular file"):
        sim.read_dump(d)


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_non_finite_values_are_refused_by_tensor_norms(bad):
    tensors = model()
    tensors[2] = ("logits/bias", (64,), [bad] + tensors[2][2][1:])
    d = sim.dump_from_values(tensors)
    for call in (lambda: sim.tensor_norms(d), lambda: sim.make_sketch(d, SALT), lambda: sim.exact_distance(d, d)):
        with pytest.raises(DumpError, match="'logits/bias' has a NaN or infinite value"):
            call()


# ----------------------------------------------------------------------------- sketches and distances
def test_sketch_samples_the_salted_hmac_coordinates():
    tensors = model()
    s = sim.make_sketch(sim.dump_from_values(tensors), SALT)
    assert s.salt_id == hashlib.sha256(SALT).hexdigest()[:16]
    assert s.names == [n for n, _, _ in tensors] and s.sizes == [18432, 8192, 64, 1]
    assert s.offsets == [0, 1024, 2048, 2112, 2113]
    kernel = tensors[0][2]
    want = [kernel[int.from_bytes(hmac.digest(SALT, f"conv/kernel|{j}".encode(), "sha256")[:8], "big") % 18432]
            for j in range(sim.SKETCH_K)]
    assert list(s.values[:1024]) == pytest.approx(want, rel=1e-6)
    assert list(s.values[2048:2112]) == pytest.approx(tensors[2][2], rel=1e-6)  # small tensor: every value
    assert s.norms == pytest.approx([math.sqrt(sum(v * v for v in vals)) for _, _, vals in tensors], rel=1e-6)


def test_identical_models_are_at_distance_zero():
    assert both(model(), model()) == (0.0, 0.0)
    zeros = [(n, s, [0.0] * len(v)) for n, s, v in model()]
    assert both(zeros, zeros) == (0.0, 0.0)


@pytest.mark.parametrize("rel", [1e-4, 1e-2, 0.1])
def test_noise_of_relative_size_r_gives_distance_about_r(rel):
    d_sketch, d_exact = both(model(), noisy(model(), rel))
    assert d_exact == pytest.approx(rel, rel=0.05)
    assert d_sketch == pytest.approx(rel, rel=0.1)


def test_a_large_change_to_one_small_tensor_stays_a_near_copy():
    tweaked = model()
    tweaked[3] = ("bn/epsilon", (), [0.002])  # +100% on a scalar
    d_sketch, d_exact = both(model(), tweaked)
    assert 0 < d_exact < EPS / 5
    assert d_sketch == pytest.approx(d_exact, rel=1e-9)  # sampled tensors are unchanged, the scalar is exact


def test_different_salt_k_or_layout_is_infinitely_far():
    a, b = sim.dump_from_values(model()), sim.dump_from_values(model())
    assert sim.distance(sim.make_sketch(a, SALT), sim.make_sketch(b, b"t" * 32)) == math.inf
    assert sim.distance(sim.make_sketch(a, SALT), sim.make_sketch(b, SALT, k=512)) == math.inf
    other = sim.dump_from_values(model()[:-1])
    assert sim.distance(sim.make_sketch(a, SALT), sim.make_sketch(other, SALT)) == math.inf
    assert sim.exact_distance(a, other) == math.inf


def test_early_exit_above_cutoff_and_exact_value_below():
    a, b = sim.dump_from_values(model()), sim.dump_from_values(noisy(model(), 1e-2))
    sa, sb = sim.make_sketch(a, SALT), sim.make_sketch(b, SALT)
    full_sketch, full_exact = sim.distance(sa, sb), sim.exact_distance(a, b)
    assert sim.distance(sa, sb, cutoff=5e-3) == math.inf
    assert sim.exact_distance(a, b, cutoff=5e-3) == math.inf
    assert sim.distance(sa, sb, cutoff=2e-2) == full_sketch
    norms = (sim.tensor_norms(a), sim.tensor_norms(b))
    assert sim.exact_distance(a, b, norms_a=norms[0], norms_b=norms[1], cutoff=2e-2) == full_exact
    assert sim.exact_distance(a, a, cutoff=0.0) == 0.0


def test_early_exit_skips_the_remaining_tensors():
    seen = []

    def lazy():
        for x in (1.0, 1.0, 1.0):
            seen.append(x)
            yield x

    assert sim._relative(lazy(), [1.0], [1.0], cutoff=1.2) == math.inf  # D = sqrt(2) after two tensors
    assert len(seen) == 2


# ----------------------------------------------------------------------------- sketch files
def test_save_load_round_trip(tmp_path):
    s = sim.make_sketch(sim.dump_from_values(model()), SALT)
    path = tmp_path / "hk.sk"
    sim.save_sketch(s, path)
    assert [p.name for p in tmp_path.iterdir()] == ["hk.sk"]
    head, _, body = path.read_bytes().partition(b"\n")
    assert json.loads(head)["v"] == 2 and len(body) == 4 * 2113
    back = sim.load_sketch(path)
    assert back == s
    assert sim.distance(back, s) == 0.0

    path.write_bytes(path.read_bytes()[:-4])
    with pytest.raises(ValueError, match="expected 8452"):
        sim.load_sketch(path)
    path.write_bytes(head.replace(b'"k": 1024', b'"k": 512') + b"\n" + body)
    with pytest.raises(ValueError, match="not a v2 sketch"):
        sim.load_sketch(path)
