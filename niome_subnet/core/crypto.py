"""Bundle encryption `niome-enc/1`: a miner encrypts its bundle to the round's public key.

The owner publishes one X25519 public key per round, signed by its hotkey over `key_message(...)`.
The miner encrypts its bundle tar to that key and hosts the file; the owner downloads and decrypts it.

File layout (the header is everything before the first chunk)::

    MAGIC (10) | len(round_id) u8 (1) | round_id ASCII | pubkey (32)
    | SealedBox(pubkey).encrypt(file_key) (80) | secretstream header (24) | chunks...

`file_key` is fresh for every file. The plaintext is cut into `CHUNK`-byte pieces (the last may be
shorter; an empty plaintext is one empty chunk) and pushed through an XChaCha20-Poly1305 secretstream
with the whole header as associated data, so no header byte can be changed, and only the last chunk
is tagged FINAL, so truncation, reordering and appended data are detected. Both directions stream one
chunk at a time. Anyone can encrypt to the round key: binding a file to a miner is the job of the
bundle manifest and the on-chain commit hash.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterable, Iterator

import nacl.exceptions
from nacl.bindings import (
    crypto_secretstream_xchacha20poly1305_ABYTES as ABYTES,
    crypto_secretstream_xchacha20poly1305_TAG_FINAL as TAG_FINAL,
    crypto_secretstream_xchacha20poly1305_TAG_MESSAGE as TAG_MESSAGE,
    crypto_secretstream_xchacha20poly1305_init_pull as stream_init_pull,
    crypto_secretstream_xchacha20poly1305_init_push as stream_init_push,
    crypto_secretstream_xchacha20poly1305_keygen as stream_keygen,
    crypto_secretstream_xchacha20poly1305_pull as stream_pull,
    crypto_secretstream_xchacha20poly1305_push as stream_push,
    crypto_secretstream_xchacha20poly1305_state as StreamState,
)
from nacl.public import PrivateKey, PublicKey, SealedBox

ALG = "niome-enc/1"
MAGIC = b"NIOME-ENC\x01"
CHUNK = 1 << 20
MAX_HEADER_BYTES = 10 + 1 + 255 + 32 + 80 + 24
# Header bytes after the round id: pubkey, sealed file key, secretstream header.
_TAIL_BYTES = 32 + 80 + 24


class CryptoError(Exception):
    """A ciphertext the owner refuses. `.code` is the submission's reason code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Header:
    round_id: str
    pubkey: bytes
    raw: bytes  # every header byte: the associated data of each chunk


def generate_keypair() -> tuple[bytes, bytes]:
    """A fresh X25519 keypair as raw bytes: (private32, public32)."""
    key = PrivateKey.generate()
    return bytes(key), bytes(key.public_key)


def public_key_of(private_key: bytes) -> bytes:
    return bytes(PrivateKey(private_key).public_key)


def key_message(netuid: int, round_id: str, pubkey_hex: str) -> bytes:
    """The bytes the owner hotkey signs to vouch for a round's public key."""
    return f"niome.enc/1|{netuid}|{round_id}|{pubkey_hex}".encode()


def parse_header(data: bytes) -> Header:
    """Parse the header at the start of `data` (e.g. the first MAX_HEADER_BYTES of a file)."""
    if len(data) <= len(MAGIC) or not data.startswith(MAGIC):
        raise CryptoError("BUNDLE_DECRYPT_FAILED", "not a niome-enc/1 file")
    start = len(MAGIC) + 1
    end = start + data[len(MAGIC)]
    if len(data) < end + _TAIL_BYTES:
        raise CryptoError("BUNDLE_DECRYPT_FAILED", "truncated header")
    try:
        round_id = data[start:end].decode("ascii")
    except UnicodeDecodeError:
        raise CryptoError("BUNDLE_DECRYPT_FAILED", "the round id in the header is not ASCII") from None
    return Header(round_id, data[end:end + 32], data[:end + _TAIL_BYTES])


def read_header(path: Path) -> Header:
    with open(path, "rb") as f:
        return parse_header(f.read(MAX_HEADER_BYTES))


def max_ciphertext_size(plain_bytes: int) -> int:
    """Size of the largest file `encrypt_file` makes from at most `plain_bytes` (255-byte round id)."""
    chunks = max(1, -(-plain_bytes // CHUNK))
    return MAX_HEADER_BYTES + plain_bytes + chunks * ABYTES


def encrypt_file(src: Path, dst: Path, *, round_id: str, pubkey: bytes) -> str:
    """Encrypt `src` into the new file `dst` for `round_id` and `pubkey`; return the sha256 hex of `dst`."""
    file_key = stream_keygen()
    state = StreamState()
    stream_header = stream_init_push(state, file_key)
    sealed_key = SealedBox(PublicKey(pubkey)).encrypt(file_key)
    rid = round_id.encode("ascii")
    header = MAGIC + bytes([len(rid)]) + rid + pubkey + sealed_key + stream_header
    with open(src, "rb") as f:
        return _write_new(dst, _encrypt_chunks(f, state, header))


def _encrypt_chunks(f: BinaryIO, state: StreamState, header: bytes) -> Iterator[bytes]:
    yield header
    chunk = f.read(CHUNK)
    # Read one chunk ahead: only the last chunk is tagged FINAL.
    while len(chunk) == CHUNK and (ahead := f.read(CHUNK)):
        yield stream_push(state, chunk, header, TAG_MESSAGE)
        chunk = ahead
    yield stream_push(state, chunk, header, TAG_FINAL)


def decrypt_file(src: Path, dst: Path, *, round_id: str, pubkey: bytes, private_key: bytes,
                 max_plain_bytes: int) -> str:
    """Decrypt the untrusted file `src` into the new file `dst`; return the sha256 hex of the plaintext.

    `round_id`, `pubkey` and `private_key` are the owner's own round key. A file for another round or key,
    any changed byte, truncation or trailing data raises CryptoError BUNDLE_DECRYPT_FAILED, a plaintext over
    `max_plain_bytes` BUNDLE_TOO_LARGE; `dst` is removed on any failure.
    """
    if public_key_of(private_key) != pubkey:
        raise ValueError("the private key does not belong to the round's public key")
    with open(src, "rb") as f:
        header = parse_header(f.read(MAX_HEADER_BYTES))
        if header.round_id != round_id or header.pubkey != pubkey:
            raise CryptoError("BUNDLE_DECRYPT_FAILED", "the file is not encrypted for this round's key")
        # The header ends with the sealed file key (80 bytes) and the secretstream header (24 bytes).
        try:
            file_key = SealedBox(PrivateKey(private_key)).decrypt(header.raw[-104:-24])
        except nacl.exceptions.CryptoError:
            raise CryptoError("BUNDLE_DECRYPT_FAILED", "cannot open the sealed file key") from None
        state = StreamState()
        stream_init_pull(state, header.raw[-24:], file_key)
        f.seek(len(header.raw))
        return _write_new(dst, _decrypt_chunks(f, state, header.raw, max_plain_bytes))


def _decrypt_chunks(f: BinaryIO, state: StreamState, header: bytes, max_plain_bytes: int) -> Iterator[bytes]:
    total = 0
    while True:
        chunk = f.read(CHUNK + ABYTES)  # shorter only at the end of the file
        if not chunk:
            raise CryptoError("BUNDLE_DECRYPT_FAILED", "the file ends without a FINAL chunk")
        try:
            plain, tag = stream_pull(state, chunk, header)
        except nacl.exceptions.CryptoError:
            raise CryptoError("BUNDLE_DECRYPT_FAILED", "a chunk failed authentication") from None
        total += len(plain)
        if total > max_plain_bytes:
            raise CryptoError("BUNDLE_TOO_LARGE", f"the plaintext is larger than {max_plain_bytes} bytes")
        yield plain
        if tag == TAG_FINAL:
            if f.read(1):
                raise CryptoError("BUNDLE_DECRYPT_FAILED", "data after the FINAL chunk")
            return


def _write_new(dst: Path, pieces: Iterable[bytes]) -> str:
    """Write `pieces` to the new file `dst` (O_EXCL, 0600) and return their sha256 hex; remove `dst` on failure."""
    h = hashlib.sha256()
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with open(fd, "wb") as out:
            for piece in pieces:
                out.write(piece)
                h.update(piece)
    except BaseException:
        os.unlink(dst)
        raise
    return h.hexdigest()
