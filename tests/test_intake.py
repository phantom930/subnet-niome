"""owner/intake.py: an encrypted bundle in a miner's Hugging Face repo becomes read-only weights; every
refusal leaves nothing behind."""

from __future__ import annotations

import hashlib
import stat

import pytest

from niome_subnet.core import codec, crypto
from niome_subnet.core.bundle import CKPT_FILES
from niome_subnet.owner import intake
from niome_subnet.owner.intake import IntakeError, IntakeResult

from .bundles import WEIGHTS, FakeHub, build_bundle, encrypt_for

ROUND = "r0007"
ALICE = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
BOB = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
PRIV, PUB = crypto.generate_keypair()
REPO = "alice/niome-bundles"
MAX = 1 << 20
BOTH = ("long_read", "short_read")


@pytest.fixture
def hub():
    h = FakeHub().install()
    yield h
    h.uninstall()


def serve(hub, tmp_path, hotkey=ALICE, *, round_id=ROUND, pubkey=PUB) -> tuple[str, str, bytes]:
    """Upload a new bundle of `hotkey` to REPO where the owner looks: (bundle_hash, commit_hash, ciphertext)."""
    tar, bundle_hash, _, commit = build_bundle(tmp_path, hotkey, BOTH)
    data = encrypt_for(tar, round_id, pubkey).read_bytes()
    hub.put_bundle(REPO, ROUND, hotkey, commit, data)
    return bundle_hash, commit, data


def paths(tmp_path, commit_hash, hotkey=ALICE):
    """(cipher_path, weights_dir) laid out as the owner does."""
    return (tmp_path / "bundles" / ROUND / hotkey / f"{commit_hash}.enc",
            tmp_path / "work" / ROUND / "submissions" / hotkey / commit_hash)


def ingest(tmp_path, commit_hash, *, hotkey=ALICE, repo=REPO, **kw) -> IntakeResult:
    cipher_path, weights_dir = paths(tmp_path, commit_hash, hotkey)
    args = dict(round_id=ROUND, hotkey=hotkey, commit_hash=commit_hash, pubkey=PUB,
                private_key=PRIV, bundle_max_bytes=MAX, cipher_path=cipher_path, weights_dir=weights_dir)
    return intake.ingest(repo, **(args | kw))


def leftovers(tmp_path) -> list[str]:
    """Every file under the owner's bundle store and workdir."""
    return sorted(str(p.relative_to(tmp_path)) for root in ("bundles", "work")
                  for p in (tmp_path / root).rglob("*") if not p.is_dir())


def refused(tmp_path, code: str, commit_hash: str = "0" * 64, **kw) -> IntakeError:
    with pytest.raises(IntakeError) as e:
        ingest(tmp_path, commit_hash, **kw)
    assert e.value.code == code, e.value.message
    assert leftovers(tmp_path) == []
    return e.value


def mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_ingest_extracts_read_only_weights_and_keeps_the_ciphertext(hub, tmp_path):
    bundle_hash, commit, data = serve(hub, tmp_path)
    cipher_path, weights_dir = paths(tmp_path, commit)
    result = ingest(tmp_path, commit)
    path = codec.bundle_path(ROUND, ALICE, commit)
    head = hub.repos[REPO][-1][0]
    assert result == IntakeResult(bundle_hash=bundle_hash, cipher_hash=hashlib.sha256(data).hexdigest(),
                                  size_bytes=len(data), tracks=list(BOTH), source=f"hf://{REPO}@{head}/{path}")
    assert hub.downloads == [(REPO, path)]
    assert cipher_path.read_bytes() == data
    files = [weights_dir / t / f for t in BOTH for f in CKPT_FILES]
    # Nothing else is left: no download, no plaintext tar, no staging dir.
    assert leftovers(tmp_path) == sorted(str(p.relative_to(tmp_path)) for p in [cipher_path, *files])
    for f in files:
        assert f.read_bytes() == WEIGHTS and mode(f) == 0o444
    assert {mode(d) for d in (weights_dir, *(weights_dir / t for t in BOTH))} == {0o555}
    for d in (cipher_path.parent, tmp_path / "bundles", weights_dir.parent, tmp_path / "work"):
        assert mode(d) == 0o700


def test_rerun_replaces_a_leftover_weights_dir(hub, tmp_path):
    _, commit, _ = serve(hub, tmp_path)
    first = ingest(tmp_path, commit)
    _, weights_dir = paths(tmp_path, commit)
    # As if the owner crashed after the rename: the read-only tree is there, plus a stale file.
    track = weights_dir / "short_read"
    track.chmod(0o755)
    (track / "stale").write_bytes(b"old")
    track.chmod(0o555)
    assert ingest(tmp_path, commit) == first
    assert sorted(p.name for p in track.iterdir()) == sorted(CKPT_FILES)


def test_thief_committing_another_miners_repo_finds_nothing_at_its_own_path(hub, tmp_path):
    _, alice_commit, _ = serve(hub, tmp_path, ALICE)
    refused(tmp_path, intake.BUNDLE_UNREACHABLE, alice_commit, hotkey=BOB)


def test_thief_copying_another_miners_file_gets_hotkey_mismatch(hub, tmp_path):
    _, alice_commit, data = serve(hub, tmp_path, ALICE)
    hub.put_bundle("bob/copies", ROUND, BOB, alice_commit, data)
    refused(tmp_path, intake.BUNDLE_HOTKEY_MISMATCH, alice_commit, hotkey=BOB, repo="bob/copies")


def test_bundle_that_does_not_match_the_commit_hash(hub, tmp_path):
    _, _, data = serve(hub, tmp_path)
    hub.put_bundle(REPO, ROUND, ALICE, "0" * 64, data)
    refused(tmp_path, intake.BUNDLE_HASH_MISMATCH, "0" * 64)


@pytest.mark.parametrize("key", [{"round_id": "r0008"}, {"pubkey": crypto.generate_keypair()[1]}],
                         ids=["other-round", "other-key"])
def test_bundle_for_another_round_key_fails_to_decrypt(hub, tmp_path, key):
    _, commit, _ = serve(hub, tmp_path, **key)
    refused(tmp_path, intake.BUNDLE_DECRYPT_FAILED, commit)


def test_encrypted_file_that_is_not_a_bundle(hub, tmp_path):
    junk = tmp_path / "junk"
    junk.write_bytes(b"x" * 4096)
    hub.put_bundle(REPO, ROUND, ALICE, "0" * 64, encrypt_for(junk, ROUND, PUB).read_bytes())
    refused(tmp_path, intake.BUNDLE_FORMAT)


def test_too_large_is_refused_from_the_hub_metadata_before_downloading(hub, tmp_path):
    big = tmp_path / "big"
    big.write_bytes(b"x" * (MAX + 4096))  # past the ciphertext cap, header and chunk tags included
    hub.put_bundle(REPO, ROUND, ALICE, "0" * 64, encrypt_for(big, ROUND, PUB).read_bytes())
    refused(tmp_path, intake.BUNDLE_TOO_LARGE)
    assert hub.downloads == []


def test_too_large_plaintext(hub, tmp_path):
    _, commit, _ = serve(hub, tmp_path)
    refused(tmp_path, intake.BUNDLE_TOO_LARGE, commit, bundle_max_bytes=1000)


@pytest.mark.parametrize("how", ["no-repo", "no-file", "private", "network"])
def test_unreadable_is_unreachable(hub, tmp_path, how):
    _, commit, _ = serve(hub, tmp_path)
    if how == "no-file":
        hub.remove(REPO, codec.bundle_path(ROUND, ALICE, commit))
    elif how == "private":
        hub.private.add(REPO)
    elif how == "network":
        hub.down.add(REPO)
    refused(tmp_path, intake.BUNDLE_UNREACHABLE, commit, repo="alice/other" if how == "no-repo" else REPO)


def test_the_file_is_read_at_the_head_commit(hub, tmp_path):
    """A miner may replace the file before the owner fetches it: the owner reads the head commit."""
    _, old_commit, _ = serve(hub, tmp_path)
    bundle_hash, commit, data = serve(hub, tmp_path)  # another bundle, same hotkey
    assert ingest(tmp_path, commit).cipher_hash == hashlib.sha256(data).hexdigest()


def test_a_download_that_is_not_the_described_file_is_unreachable(hub, tmp_path, monkeypatch):
    _, commit, _ = serve(hub, tmp_path)
    real = hub.download

    def corrupt(ref, local_dir):
        out = real(ref, local_dir)
        out.write_bytes(out.read_bytes()[:-1])
        return out

    monkeypatch.setattr(hub, "download", corrupt)
    e = refused(tmp_path, intake.BUNDLE_UNREACHABLE, commit)
    assert "not the file the Hub describes" in e.message


def test_wrong_private_key_is_the_owners_error_not_the_miners(hub, tmp_path):
    _, commit, _ = serve(hub, tmp_path)
    with pytest.raises(ValueError):  # not an IntakeError: never blamed on the miner
        ingest(tmp_path, commit, private_key=crypto.generate_keypair()[0])
    assert leftovers(tmp_path) == []
