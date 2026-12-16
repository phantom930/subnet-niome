"""tasks/mock.py: the adapter protocol, and bundle mode (fingerprints, sketches, stock distance on bytes)."""

from __future__ import annotations

import math

import pytest

from niome_subnet.core import crypto, similarity
from niome_subnet.core.bundle import CKPT_FILES
from niome_subnet.owner import intake
from niome_subnet.tasks.base import TaskAdapter, load_adapter
from niome_subnet.tasks.mock import MOCK_STOCK, MOCK_STOCK_FILES, MockAdapter

from .bundles import FakeHub, build_bundle, encrypt_for, make_weights_dir

HOTKEY = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
SALT = b"s" * 32
DATA = CKPT_FILES[0]


def track_dir(tmp_path, content, name="w"):
    """A track's weights dir with these checkpoint file contents."""
    return make_weights_dir(tmp_path / name, HOTKEY, ["short_read"], content=content) / "short_read"


def validate(weights_dir, salt=SALT):
    return MockAdapter(requires_bundle=True).validate_submission("short_read", weights_dir, salt=salt)


def test_protocol_and_construction(tmp_path):
    a = load_adapter("mock", scores_path=None, tracks=("short_read",), requires_bundle=True)
    assert isinstance(a, TaskAdapter)
    assert a.requires_bundle is True and a.tracks == ("short_read",)
    assert MockAdapter().requires_bundle is False
    assert (a.release, a.images, a.realism_gate_passed) == ({}, {}, False)
    prepared = a.prepare_round("r0001", "short_read", tmp_path, None)
    contract = a.public_contract(prepared)
    assert contract == {"task": "mock", "version": a.version, "track": "short_read",
                        "eval_manifest": prepared.eval_manifest}
    assert a.run_baselines(prepared, "short_read") is None


def test_without_bundles_every_submission_is_valid():
    assert MockAdapter().validate_submission("short_read", None, salt=SALT).ok


def test_stock_copy_has_stock_distance_zero(tmp_path):
    v = validate(track_dir(tmp_path, MOCK_STOCK_FILES))
    assert v.ok and v.details == {"stock_distance": 0.0}
    assert v.fingerprint == similarity.fingerprint(MOCK_STOCK)


def test_near_copy_of_stock_is_close_and_other_weights_are_far(tmp_path):
    near = dict(MOCK_STOCK_FILES)
    near[DATA] = near[DATA][:-1] + b"b"  # one byte changed
    d_near = validate(track_dir(tmp_path, near, "near")).details["stock_distance"]
    assert 0 < d_near < 0.01
    assert validate(track_dir(tmp_path, b"something else", "far")).details["stock_distance"] == math.inf


def test_fingerprint_and_sketch_follow_the_bytes_and_the_salt(tmp_path):
    a = validate(track_dir(tmp_path, b"model-a", "a"))
    a2 = validate(track_dir(tmp_path, b"model-a", "a2"))
    b = validate(track_dir(tmp_path, b"model-b", "b"))
    assert a.fingerprint == a2.fingerprint != b.fingerprint
    assert similarity.distance(a.sketch, a2.sketch) == 0.0
    assert 0 < similarity.distance(a.sketch, b.sketch) < math.inf
    assert a.sketch.salt_id == similarity.make_sketch(MOCK_STOCK, SALT).salt_id
    other_salt = validate(track_dir(tmp_path, b"model-a", "a3"), salt=b"t" * 32)
    assert similarity.distance(a.sketch, other_salt.sketch) == math.inf


@pytest.mark.parametrize("files", [{}, {"INVALID": b""}], ids=["empty", "marked-invalid"])
def test_invalid_weights(tmp_path, files):
    d = tmp_path / "w"
    d.mkdir()
    for name, data in files.items():
        (d / name).write_bytes(data)
    v = validate(d)
    assert not v.ok and v.reason.startswith("VALIDATION_FAILED: ")


def test_run_submission_reads_submission_json_when_present(tmp_path):
    a = MockAdapter()
    prepared = a.prepare_round("r0001", "short_read", tmp_path / "work", None)
    wdir = tmp_path / "submissions" / HOTKEY
    wdir.mkdir(parents=True)
    (wdir / "submission.json").write_text('{"commit_hash": "%s"}' % ("d" * 64))
    a.run_submission(prepared, "short_read", HOTKEY, wdir)
    assert a.score(prepared, "short_read", [HOTKEY])[0].final == MockAdapter._derived("d" * 64, "short_read")


def test_intake_then_validate_and_run(tmp_path):
    """The weights dir intake extracts is what the mock validates and runs; the score's commit hash comes
    from its path, <...>/<hotkey>/<commit_hash>/<track>."""
    priv, pub = crypto.generate_keypair()
    tar, _, _, commit = build_bundle(tmp_path, HOTKEY, ["short_read"], content=MOCK_STOCK_FILES)
    hub = FakeHub().install()
    try:
        hub.put_bundle("miner/bundles", "r0001", HOTKEY, commit, encrypt_for(tar, "r0001", pub).read_bytes())
        weights = tmp_path / "work" / "r0001" / "submissions" / HOTKEY / commit
        intake.ingest("miner/bundles", round_id="r0001", hotkey=HOTKEY,
                      commit_hash=commit, pubkey=pub, private_key=priv, bundle_max_bytes=1 << 20,
                      cipher_path=tmp_path / "bundles" / f"{commit}.enc", weights_dir=weights)
    finally:
        hub.uninstall()
    a = MockAdapter(requires_bundle=True)
    assert a.validate_submission("short_read", weights / "short_read", salt=SALT).details["stock_distance"] == 0.0
    prepared = a.prepare_round("r0001", "short_read", tmp_path / "work", None)
    a.run_submission(prepared, "short_read", HOTKEY, weights / "short_read")
    [result] = a.score(prepared, "short_read", [HOTKEY], dry_run=True)
    assert result.final == MockAdapter._derived(commit, "short_read")
