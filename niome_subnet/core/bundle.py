"""Plaintext submission bundle `niome-bundle/1`.

A deterministic, uncompressed ustar archive: `manifest.json`, then for each listed
track `<track>/model.ckpt.data-00000-of-00001` and `<track>/model.ckpt.index`
(regular files only, mtime/uid/gid 0, mode 0644, no directories, no pax headers).
`pack` writes it with `tarfile`. On the owner side a bundle is untrusted, so
`read_bundle` does one strict hand-written ustar scan instead: every member name must
be exactly in a five-name whitelist (which rules out every unsafe path), and
`extract` copies member bytes from the offsets that scan found.

bundle_hash = codec.file_hash(tar); commit_hash = codec.commit_hash(bundle_hash, hotkey, nonce).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import tarfile
from dataclasses import dataclass
from pathlib import Path

from ..config import SS58_RE
from .codec import NONCE_RE, file_hash

FORMAT = "niome-bundle/1"
TASK = "uc04"
MODEL_TYPES = {"short_read": "WGS", "long_read": "ONT_R104"}
CKPT_FILES = ("model.ckpt.data-00000-of-00001", "model.ckpt.index")
MANIFEST = "manifest.json"
MAX_MANIFEST_BYTES = 64 * 1024

BLOCK = 512
ZERO_BLOCK = bytes(BLOCK)
USTAR_MAGIC = b"ustar\x0000"  # magic "ustar\0" and version "00" (header bytes 257..264)
OCTAL_RE = re.compile(rb"([0-7]+)[ \0]*")
COPY_CHUNK = 1 << 20


class BundleError(Exception):
    """`code` is BUNDLE_FORMAT or BUNDLE_TOO_LARGE."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _invalid(message: str) -> BundleError:
    return BundleError("BUNDLE_FORMAT", message)


@dataclass(frozen=True)
class Manifest:
    hotkey: str
    nonce: str
    tracks: tuple[str, ...]


@dataclass
class Bundle:
    path: Path
    manifest: Manifest
    members: dict[str, tuple[int, int]]  # name -> (data offset, size)


def _member_names(tracks) -> list[str]:
    """Archive order: the manifest, then each track's checkpoint files, sorted."""
    return [MANIFEST] + [f"{t}/{f}" for t in sorted(tracks) for f in CKPT_FILES]


ALLOWED_NAMES = frozenset(_member_names(MODEL_TYPES))


def make_manifest(hotkey: str, tracks, *, nonce: str | None = None, training_data=()) -> dict:
    return {
        "format": FORMAT,
        "task": TASK,
        "hotkey": hotkey,
        "nonce": secrets.token_hex(16) if nonce is None else nonce,
        "tracks": {t: {"model_type": MODEL_TYPES[t]} for t in sorted(tracks)},
        "declaration": {"training_data": list(training_data), "accept_weights_licence": True},
    }


def parse_manifest(data: bytes) -> Manifest:
    if len(data) > MAX_MANIFEST_BYTES:
        raise _invalid(f"{MANIFEST} is larger than {MAX_MANIFEST_BYTES} bytes")
    try:
        m = json.loads(data)
    except (ValueError, RecursionError) as e:
        raise _invalid(f"{MANIFEST} is not valid JSON: {e}") from None
    if not isinstance(m, dict) or m.get("format") != FORMAT or m.get("task") != TASK:
        raise _invalid(f"{MANIFEST} must have format {FORMAT!r} and task {TASK!r}")
    declaration = m.get("declaration")
    if not isinstance(declaration, dict) or declaration.get("accept_weights_licence") is not True:
        raise _invalid(f"{MANIFEST} must accept the weights licence")
    tracks = m.get("tracks")
    if not isinstance(tracks, dict) or not tracks:
        raise _invalid(f"{MANIFEST} must list at least one track")
    for track, spec in tracks.items():
        if track not in MODEL_TYPES:
            raise _invalid(f"unknown track {track!r}")
        if not isinstance(spec, dict) or spec.get("model_type") != MODEL_TYPES[track]:
            raise _invalid(f"track {track!r} must have model_type {MODEL_TYPES[track]!r}")
    hotkey, nonce = m.get("hotkey"), m.get("nonce")
    if not isinstance(hotkey, str) or not SS58_RE.fullmatch(hotkey):
        raise _invalid(f"{MANIFEST} hotkey is not an SS58 address")
    if not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
        raise _invalid(f"{MANIFEST} nonce must be 32 lowercase hex characters")
    return Manifest(hotkey=hotkey, nonce=nonce, tracks=tuple(sorted(tracks)))


def pack(src_dir: Path, out: Path) -> str:
    """Write the bundle of `src_dir` (manifest.json + <track>/<CKPT_FILES>) to `out`; return its sha256."""
    manifest = parse_manifest((src_dir / MANIFEST).read_bytes())
    for track in MODEL_TYPES:
        for name in CKPT_FILES:
            path = src_dir / track / name
            if track in manifest.tracks and not path.is_file():
                raise _invalid(f"{path} is missing or not a regular file")
            if track not in manifest.tracks and path.exists():
                raise _invalid(f"{path} belongs to track {track!r}, which {MANIFEST} does not list")
    with tarfile.open(out, "w", format=tarfile.USTAR_FORMAT) as tar:
        for name in _member_names(manifest.tracks):
            path = src_dir / name
            # TarInfo defaults: regular file, mode 0644, mtime/uid/gid 0, empty uname/gname.
            info = tarfile.TarInfo(name)
            info.size = path.stat().st_size
            with path.open("rb") as f:
                tar.addfile(info, f)
    return file_hash(out)


def _octal(field: bytes) -> int:
    m = OCTAL_RE.fullmatch(field)
    if not m:
        raise _invalid(f"bad numeric field {field!r} in a tar header")
    return int(m[1], 8)


def _scan(f, size: int) -> dict[str, tuple[int, int]]:
    """One strict pass over the ustar headers: {name: (data offset, data size)}."""
    members: dict[str, tuple[int, int]] = {}
    pos = 0
    while True:
        f.seek(pos)
        header = f.read(BLOCK)
        if len(header) < BLOCK:
            raise _invalid("truncated archive: no end-of-archive marker")
        if header == ZERO_BLOCK:
            break
        if _octal(header[148:156]) != sum(header[:148]) + 8 * ord(" ") + sum(header[156:]):
            raise _invalid(f"bad tar header checksum at offset {pos}")
        if header[257:265] != USTAR_MAGIC:
            raise _invalid(f"tar header at offset {pos} is not ustar")
        name = header[:100].rstrip(b"\0").decode("latin-1")
        prefix = header[345:500].rstrip(b"\0").decode("latin-1")
        if prefix:
            name = f"{prefix}/{name}"
        if name not in ALLOWED_NAMES:
            raise _invalid(f"unexpected member {name!r}")
        if header[156:157] not in (b"0", b"\0"):
            raise _invalid(f"member {name!r} is not a regular file")
        if name in members:
            raise _invalid(f"duplicate member {name!r}")
        if not members and name != MANIFEST:
            raise _invalid(f"{MANIFEST} must be the first member")
        length = _octal(header[124:136])
        members[name] = (pos + BLOCK, length)
        pos += BLOCK + (length + BLOCK - 1) // BLOCK * BLOCK
    if MANIFEST not in members:
        raise _invalid(f"archive has no {MANIFEST}")
    # End of archive: two zero blocks, then nothing but zero padding. Since the marker
    # follows the last member's data, every member's data lies within the file.
    if size - pos < 2 * BLOCK:
        raise _invalid("truncated archive: no end-of-archive marker")
    for chunk in iter(lambda: f.read(COPY_CHUNK), b""):
        if chunk.strip(b"\0"):
            raise _invalid("data after the end-of-archive marker")
    return members


def read_bundle(path: Path, *, max_bytes: int) -> Bundle:
    """Check an untrusted bundle; BundleError unless it is exactly a valid `niome-bundle/1`."""
    with path.open("rb") as f:
        size = os.fstat(f.fileno()).st_size
        if size > max_bytes:
            raise BundleError("BUNDLE_TOO_LARGE", f"bundle is {size} bytes, over the {max_bytes}-byte limit")
        members = _scan(f, size)
        offset, length = members[MANIFEST]
        f.seek(offset)
        # Read at most one byte over the cap: parse_manifest refuses an oversize manifest.
        manifest = parse_manifest(f.read(min(length, MAX_MANIFEST_BYTES + 1)))
    expected = set(_member_names(manifest.tracks))
    if set(members) != expected:
        raise _invalid(f"members do not match the tracks in {MANIFEST}: missing "
                       f"{sorted(expected - set(members))}, unlisted {sorted(set(members) - expected)}")
    return Bundle(path=path, manifest=manifest, members=members)


def extract(bundle: Bundle, dest: Path) -> dict[str, Path]:
    """Copy each track's checkpoint into a new `dest`/<track>/ (files 0444, dirs 0555); {track: dir}."""
    dest.mkdir()  # dest must not exist; its parent must
    out = {}
    with bundle.path.open("rb") as src:
        for track in bundle.manifest.tracks:
            track_dir = dest / track
            track_dir.mkdir()
            for name in CKPT_FILES:
                offset, size = bundle.members[f"{track}/{name}"]
                src.seek(offset)
                with (track_dir / name).open("xb") as dst:
                    for done in range(0, size, COPY_CHUNK):
                        dst.write(src.read(min(COPY_CHUNK, size - done)))
                (track_dir / name).chmod(0o444)
            track_dir.chmod(0o555)
            out[track] = track_dir
    dest.chmod(0o555)
    return out
