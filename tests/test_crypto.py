"""niome-enc/1: round trips, the size bound, and every refusal of an untrusted ciphertext."""

from __future__ import annotations

import hashlib
import os
import stat

import pytest

from niome_subnet.core import crypto
from niome_subnet.core.codec import file_hash
from niome_subnet.core.crypto import ABYTES, CHUNK, MAGIC, CryptoError

ROUND = "r0001"
PRIV, PUB = crypto.generate_keypair()
SIZES = [0, CHUNK, CHUNK + 1, 3 * CHUNK + 5]
HEADER = len(MAGIC) + 1 + len(ROUND) + 32 + 80 + 24
CIPHER_CHUNK = CHUNK + ABYTES


def encrypt(tmp_path, data: bytes, *, round_id: str = ROUND, pubkey: bytes = PUB):
    src, enc = tmp_path / "plain", tmp_path / "plain.enc"
    src.write_bytes(data)
    crypto.encrypt_file(src, enc, round_id=round_id, pubkey=pubkey)
    return enc


def decrypt(enc, *, round_id: str = ROUND, pubkey: bytes = PUB, private_key: bytes = PRIV,
            max_plain_bytes: int = 4 * CHUNK) -> str:
    return crypto.decrypt_file(enc, enc.parent / "out", round_id=round_id, pubkey=pubkey,
                               private_key=private_key, max_plain_bytes=max_plain_bytes)


def refused(enc, code: str = "BUNDLE_DECRYPT_FAILED", **kw) -> None:
    with pytest.raises(CryptoError) as e:
        decrypt(enc, **kw)
    assert e.value.code == code
    assert not (enc.parent / "out").exists()


def flip(data: bytes, i: int) -> bytes:
    out = bytearray(data)
    out[i] ^= 1
    return bytes(out)


@pytest.mark.parametrize("size", SIZES)
def test_round_trip(tmp_path, size):
    data = os.urandom(size)
    src, enc, out = tmp_path / "plain", tmp_path / "plain.enc", tmp_path / "out"
    src.write_bytes(data)
    assert crypto.encrypt_file(src, enc, round_id=ROUND, pubkey=PUB) == file_hash(enc)
    assert decrypt(enc, max_plain_bytes=size) == hashlib.sha256(data).hexdigest()
    assert out.read_bytes() == data
    assert stat.S_IMODE(enc.stat().st_mode) == stat.S_IMODE(out.stat().st_mode) == 0o600
    header = crypto.read_header(enc)
    assert (header.round_id, header.pubkey, len(header.raw)) == (ROUND, PUB, HEADER)
    assert header.raw == enc.read_bytes()[:HEADER]


@pytest.mark.parametrize("size", SIZES)
def test_max_ciphertext_size_is_tight(tmp_path, size):
    enc = encrypt(tmp_path, os.urandom(size), round_id="r" * 255)
    assert enc.stat().st_size == crypto.max_ciphertext_size(size)
    assert crypto.read_header(enc).round_id == "r" * 255


def test_every_encryption_has_a_fresh_header(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a, b = encrypt(tmp_path / "a", b"same"), encrypt(tmp_path / "b", b"same")
    assert crypto.read_header(a).raw != crypto.read_header(b).raw


def _swap_first_chunks(b: bytes) -> bytes:
    c0, c1 = b[HEADER:HEADER + CIPHER_CHUNK], b[HEADER + CIPHER_CHUNK:HEADER + 2 * CIPHER_CHUNK]
    return b[:HEADER] + c1 + c0 + b[HEADER + 2 * CIPHER_CHUNK:]


@pytest.mark.parametrize("damage", [
    lambda b: flip(b, 0),
    lambda b: flip(b, HEADER - 50),
    lambda b: flip(b, HEADER - 1),
    lambda b: flip(b, HEADER + 10),
    lambda b: flip(b, len(b) - 1),
    _swap_first_chunks,
    lambda b: b[:HEADER + 2 * CIPHER_CHUNK],
    lambda b: b[:-20],  # leaves 7 bytes, fewer than ABYTES: PyNaCl raises its ValueError
    lambda b: b[:HEADER],
    lambda b: b + b"\0",
], ids=["magic", "sealed-key", "stream-header", "first-chunk", "final-chunk", "chunks-swapped",
        "final-dropped", "final-cut-short", "no-chunks", "data-after-final"])
def test_damaged_file_is_refused(tmp_path, damage):
    enc = encrypt(tmp_path, os.urandom(2 * CHUNK + 10))  # two full chunks and a FINAL one of 10 bytes
    enc.write_bytes(damage(enc.read_bytes()))
    refused(enc)


def test_file_for_another_round_or_key_is_refused_before_the_sealed_key_is_opened(tmp_path, monkeypatch):
    other_priv, other_pub = crypto.generate_keypair()
    enc = encrypt(tmp_path, b"weights", pubkey=other_pub)
    monkeypatch.setattr(crypto, "SealedBox", None)  # opening the sealed key would raise TypeError
    refused(enc)
    refused(enc, round_id="r0002", pubkey=other_pub, private_key=other_priv)


def test_header_is_authenticated_by_every_chunk(tmp_path):
    enc = encrypt(tmp_path, b"weights")
    enc.write_bytes(enc.read_bytes().replace(ROUND.encode(), b"r0002", 1))  # relabelled, same key
    refused(enc, round_id="r0002")


def test_too_large_plaintext_is_refused(tmp_path):
    enc = encrypt(tmp_path, os.urandom(CHUNK + 1))
    refused(enc, "BUNDLE_TOO_LARGE", max_plain_bytes=CHUNK)


def test_private_key_of_another_round_is_the_owners_error(tmp_path):
    enc = encrypt(tmp_path, b"weights")
    with pytest.raises(ValueError):
        decrypt(enc, private_key=crypto.generate_keypair()[0])
    assert not (tmp_path / "out").exists()


def test_existing_output_is_never_overwritten(tmp_path):
    enc = encrypt(tmp_path, b"weights")
    (tmp_path / "out").write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        decrypt(enc)
    assert (tmp_path / "out").read_bytes() == b"keep"


@pytest.mark.parametrize("data", [
    b"",
    b"NIOME-ENC\x02" + bytes(200),
    MAGIC,
    MAGIC + bytes([5]) + b"r0001" + bytes(135),
    MAGIC + bytes([1]) + b"\xff" + bytes(136),
], ids=["empty", "bad-magic", "magic-only", "truncated", "non-ascii-round"])
def test_malformed_header_is_refused(data):
    with pytest.raises(CryptoError) as e:
        crypto.parse_header(data)
    assert e.value.code == "BUNDLE_DECRYPT_FAILED"


def test_keys_and_key_message():
    assert crypto.public_key_of(PRIV) == PUB
    assert crypto.key_message(7, ROUND, PUB.hex()) == b"niome.enc/1|7|r0001|" + PUB.hex().encode()
