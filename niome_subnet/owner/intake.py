"""Intake of one miner's encrypted bundle from Hugging Face (owner side; blocking, the caller runs it in
a thread).

`ingest` downloads the ciphertext from the miner's public repo at `codec.bundle_path(round_id, hotkey,
commit_hash)`, pinned to the repo's head commit (core/hf), decrypts it with the round key (core/crypto),
checks the plaintext tar with the strict reader (core/bundle) and binds it to the submission: the manifest
must name the committing hotkey, and commit_hash(bundle_hash, hotkey, manifest nonce) must equal the
on-chain hash. A miner who commits another miner's repo therefore fails, and nothing of that bundle is
extracted.

Only then are the weights extracted, beside `weights_dir` and renamed into place: `<track>/<checkpoint
files>`, files 0444 and directories 0555, which later steps mount read-only as they are. The ciphertext is
kept at `cipher_path`; its hash is the one computed while downloading. Directories intake creates are 0700
and no temporary file outlives a call.

Refusals the miner is to blame for raise IntakeError with a BUNDLE_* code. Owner-side failures (OSError,
and the ValueError of a private key that does not match the round's public key) propagate unchanged, so
they never count against the miner.
"""

from __future__ import annotations

import os
import secrets
import shutil
from dataclasses import dataclass
from pathlib import Path

from ..core import bundle, codec, crypto, hf
from ..core.bundle import Bundle, BundleError
from ..core.crypto import CryptoError

BUNDLE_UNREACHABLE = "BUNDLE_UNREACHABLE"
BUNDLE_TOO_LARGE = "BUNDLE_TOO_LARGE"
BUNDLE_DECRYPT_FAILED = "BUNDLE_DECRYPT_FAILED"
BUNDLE_FORMAT = "BUNDLE_FORMAT"
BUNDLE_HOTKEY_MISMATCH = "BUNDLE_HOTKEY_MISMATCH"
BUNDLE_HASH_MISMATCH = "BUNDLE_HASH_MISMATCH"


class IntakeError(Exception):
    """A bundle refused for a reason the miner is to blame for; `code` is one of the BUNDLE_* codes."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class IntakeResult:
    bundle_hash: str  # sha256 of the plaintext tar
    cipher_hash: str  # sha256 of the downloaded file, now at cipher_path
    size_bytes: int  # size of the downloaded file
    tracks: list[str]
    source: str  # the file downloaded: hf://<repo>@<commit sha>/<path>


def ingest(repo_id: str, *, round_id: str, hotkey: str, commit_hash: str, pubkey: bytes,
           private_key: bytes, bundle_max_bytes: int, cipher_path: Path, weights_dir: Path) -> IntakeResult:
    """Fetch, decrypt, check and bind the bundle in `repo_id`, extract its weights into `weights_dir` (a
    leftover of an earlier attempt is replaced) and keep the ciphertext at `cipher_path`."""
    _make_dirs(cipher_path.parent)
    _make_dirs(weights_dir.parent)
    tag = secrets.token_hex(8)
    download = cipher_path.with_name(f".{cipher_path.name}.{tag}.part")
    tar = weights_dir.with_name(f".{weights_dir.name}.{tag}.tar")
    staging = weights_dir.with_name(f".{weights_dir.name}.{tag}.tmp")
    try:
        fetched = _download(repo_id, codec.bundle_path(round_id, hotkey, commit_hash), download,
                            crypto.max_ciphertext_size(bundle_max_bytes))
        bundle_hash, b = _open(download, tar, round_id=round_id, pubkey=pubkey, private_key=private_key,
                               max_bytes=bundle_max_bytes)
        if b.manifest.hotkey != hotkey:
            raise IntakeError(BUNDLE_HOTKEY_MISMATCH, "the bundle manifest names another hotkey")
        if codec.commit_hash(bundle_hash, hotkey, b.manifest.nonce) != commit_hash:
            raise IntakeError(BUNDLE_HASH_MISMATCH, "the bundle does not match the committed hash")
        if weights_dir.exists():  # a re-fetch, or a crash after the rename below before the caller recorded it
            _remove_tree(weights_dir)
        bundle.extract(b, staging)
        os.rename(staging, weights_dir)
        tar.unlink()
        os.replace(download, cipher_path)
    finally:
        download.unlink(missing_ok=True)
        tar.unlink(missing_ok=True)
        if staging.exists():
            _remove_tree(staging)
    return IntakeResult(bundle_hash=bundle_hash, cipher_hash=fetched.sha256, size_bytes=fetched.size,
                        tracks=list(b.manifest.tracks), source=str(fetched.ref))


def _download(repo_id: str, path: str, dst: Path, max_bytes: int) -> hf.HfDownload:
    try:
        return hf.download(repo_id, path, dst, max_bytes=max_bytes)
    except hf.HfError as e:
        raise IntakeError(BUNDLE_TOO_LARGE if e.code == "TOO_LARGE" else BUNDLE_UNREACHABLE, e.message) from None


def _open(src: Path, tar: Path, *, round_id: str, pubkey: bytes, private_key: bytes,
          max_bytes: int) -> tuple[str, Bundle]:
    """Decrypt `src` into `tar` and check the bundle: (bundle_hash, bundle). Refusals keep their code."""
    try:
        bundle_hash = crypto.decrypt_file(src, tar, round_id=round_id, pubkey=pubkey, private_key=private_key,
                                          max_plain_bytes=max_bytes)
        return bundle_hash, bundle.read_bundle(tar, max_bytes=max_bytes)
    except (CryptoError, BundleError) as e:
        raise IntakeError(e.code, e.message) from None


def _make_dirs(path: Path) -> None:
    """`mkdir -p` that makes every directory it creates 0700 (mkdir -p leaves the parents at the umask)."""
    if not path.exists():
        _make_dirs(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)


def _remove_tree(path: Path) -> None:
    """Remove an extracted weights tree: its directories are read-only, so make them writable first."""
    for d, _, _ in os.walk(path):
        os.chmod(d, 0o700)
    shutil.rmtree(path)
