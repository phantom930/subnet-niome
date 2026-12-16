"""Commitment payload codec (doc §4.5, plan §C).

Two payload versions:
- `n1|<round_id>|<commit_hash hex>|<pay_block>-<pay_xt>`, at most 128 bytes (one `Raw<n>` field);
- `n2|<round_id>|<commit_hash hex>|<pay_block>-<pay_xt>|<namespace>/<repo>`, at most 512 bytes (one
  `BigRaw` field): bundle rounds. The last field is the public Hugging Face model repo that holds the
  miner's encrypted bundle, at `bundle_path(round_id, hotkey, commit_hash)`.
`encode` emits n1 without a repo and n2 with one.

Payloads come from the chain and are untrusted, so decoding is strict: printable ASCII, exact
version tag, per-version byte limit and field count, lowercase hex, canonical integers and the repo id
grammar of `check_repo_id`: `<namespace>/<repo>`, each part 1-96 characters of `A-Za-z0-9._-` that start
and end with a letter or digit, without `--` or `..` (the Hub's own rules). No host, url, revision or
path is ever taken from the chain: `core/hf.py` reads the repo with huggingface_hub.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Optional

VERSION = "n1"
VERSION_N2 = "n2"
MAX_N1_BYTES = 128  # one Raw field
MAX_PAYLOAD_BYTES = 512  # largest payload of any version (n2, one BigRaw field)
ROUND_ID_RE = re.compile(r"^r[0-9]{4,8}$")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
# Canonical non-negative integers: no sign, no leading zeros, bounded length.
BLOCK_RE = re.compile(r"^(0|[1-9][0-9]{0,11})$")
XT_RE = re.compile(r"^(0|[1-9][0-9]{0,5})$")
_HF_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,94}[A-Za-z0-9])?"
REPO_ID_RE = re.compile(rf"{_HF_NAME}/{_HF_NAME}")
# The bundle transport a bundle round's contract names (`bundle_transport`).
TRANSPORT_HF = "hf"

class CodecError(ValueError):
    pass


@dataclass(frozen=True)
class PayRef:
    block: int
    xt_index: int

    def __str__(self) -> str:
        return f"{self.block}-{self.xt_index}"

    @classmethod
    def parse(cls, text: str) -> "PayRef":
        if not isinstance(text, str):
            raise CodecError("pay ref must be text")
        a, sep, b = text.partition("-")
        if not sep or not BLOCK_RE.fullmatch(a) or not XT_RE.fullmatch(b):
            raise CodecError(f"bad pay ref {text!r}: expected <block>-<xt_index>")
        return cls(int(a), int(b))


@dataclass(frozen=True)
class Commitment:
    round_id: str
    commit_hash: str
    pay_ref: PayRef
    repo: Optional[str] = None  # n2: the Hugging Face repo id of the encrypted bundle

    def encode(self) -> str:
        return encode(self.round_id, self.commit_hash, self.pay_ref, self.repo)


def check_repo_id(repo_id: str) -> str:
    """Return a Hugging Face model repo id `<namespace>/<repo>` unchanged if well formed, else raise CodecError."""
    if (not isinstance(repo_id, str) or REPO_ID_RE.fullmatch(repo_id) is None
            or "--" in repo_id or ".." in repo_id):
        raise CodecError("bad Hugging Face repo id: expected <namespace>/<repo> (letters, digits and ._-, "
                         "starting and ending with a letter or digit)")
    return repo_id


def bundle_path(round_id: str, hotkey: str, commit_hash: str) -> str:
    """Where a miner's encrypted bundle lives in its repo; the owner derives it, the chain never says it."""
    return f"niome/{round_id}/{hotkey}/{commit_hash}.enc"


def encode(self) -> str:
        return encode(self.round_id, self.commit_hash, self.pay_ref, self.repo)


@dataclass(frozen=True)
class HfRef:
    """A file in a Hugging Face model repo at one commit."""

    repo_id: str
    revision: str  # 40 lowercase hex: a commit sha
    path: str

    def __str__(self) -> str:
        return f"{HF_SCHEME}{self.repo_id}@{self.revision}/{self.path}"


def is_hf_ref(location: str) -> bool:
    return location.startswith(HF_SCHEME)


def parse_hf_ref(text: str) -> HfRef:
    """Parse `hf://<namespace>/<repo>@<commit sha>/<path>` (see the module docstring), else raise CodecError."""
    m = HF_REF_RE.fullmatch(text) if isinstance(text, str) else None
    # The Hub refuses `--` and `..` in repo names.
    if m is None or "--" in m["repo"] or ".." in m["repo"] or len(m["path"]) > MAX_HF_PATH:
        raise CodecError("bad hf reference: expected hf://<namespace>/<repo>@<40-hex commit sha>/<path> "
                         "(path segments of A-Za-z0-9._- not starting with . or -)")
    return HfRef(repo_id=m["repo"], revision=m["rev"], path=m["path"])


def location_budget(round_id: str, commit_hash: str, pay_ref: PayRef) -> int:
    """Bytes left for the location in an n2 payload with these fields."""
    return MAX_PAYLOAD_BYTES - len(f"{VERSION_N2}|{round_id}|{commit_hash}|{pay_ref}|")


def encode(round_id: str, commit_hash: str, pay_ref: PayRef, repo: Optional[str] = None) -> str:
    if not ROUND_ID_RE.fullmatch(round_id):
        raise CodecError(f"bad round id {round_id!r}")
    if not HASH_RE.fullmatch(commit_hash):
        raise CodecError("commit hash must be 64 lowercase hex characters")
    fields = f"{round_id}|{commit_hash}|{pay_ref.block}-{pay_ref.xt_index}"
    payload = f"{VERSION}|{fields}" if repo is None else f"{VERSION_N2}|{fields}|{repo}"
    # Round-trip: refuses an out-of-range PayRef and a bad repo id.
    decode(payload)
    return payload


def decode(payload: str) -> Commitment:
    if not isinstance(payload, str):
        raise CodecError("payload must be text")
    if not payload.isascii() or not payload.isprintable():
        raise CodecError("payload must be printable ASCII")
    parts = payload.split("|")
    version = parts[0]
    if version == VERSION:
        max_bytes, n_fields = MAX_N1_BYTES, 4
    elif version == VERSION_N2:
        max_bytes, n_fields = MAX_PAYLOAD_BYTES, 5
    else:
        raise CodecError(f"unknown payload version {version[:8]!r}")
    if len(payload) > max_bytes:  # ASCII: one byte per character
        raise CodecError(f"{version} payload too long: {len(payload)} bytes, at most {max_bytes}")
    if len(parts) != n_fields:
        raise CodecError(f"{version} payload must have {n_fields} '|'-separated fields")
    round_id, commit_hash, ref = parts[1:4]
    if not ROUND_ID_RE.fullmatch(round_id):
        raise CodecError(f"bad round id {round_id!r}")
    if not HASH_RE.fullmatch(commit_hash):
        raise CodecError("commit hash must be 64 lowercase hex characters")
    repo = check_repo_id(parts[4]) if version == VERSION_N2 else None
    return Commitment(round_id=round_id, commit_hash=commit_hash, pay_ref=PayRef.parse(ref), repo=repo)


def bundle_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_hash(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def commit_hash(bundle_hash_hex: str, hotkey: str, nonce_hex: str) -> str:
    """sha256(bundle_hash ‖ hotkey ‖ nonce): raw 32 hash bytes, UTF-8 SS58, raw nonce bytes."""
    if not HASH_RE.fullmatch(bundle_hash_hex):
        raise CodecError("bundle hash must be 64 lowercase hex characters")
    if not NONCE_RE.fullmatch(nonce_hex):
        raise CodecError("nonce must be 32 lowercase hex characters")
    data = bytes.fromhex(bundle_hash_hex) + hotkey.encode("utf-8") + bytes.fromhex(nonce_hex)
    return hashlib.sha256(data).hexdigest()


def round_id_for(seq: int) -> str:
    rid = f"r{seq:04d}"
    if not ROUND_ID_RE.fullmatch(rid):
        raise CodecError(f"round sequence out of range: {seq}")
    return rid
