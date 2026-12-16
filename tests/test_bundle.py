"""niome-bundle/1: pack -> read_bundle -> extract, determinism, and the strict reader's refusals."""

from __future__ import annotations

import io
import json
import os
import stat
import tarfile
from pathlib import Path

import pytest

from niome_subnet.core import bundle as b
from niome_subnet.core.bundle import BundleError
from niome_subnet.core.codec import file_hash

HOTKEY = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
NONCE = "ab" * 16
MAX = 1 << 20
DATA, INDEX = b.CKPT_FILES
BOTH = ("short_read", "long_read")


def manifest_bytes(tracks=("short_read",), /, **changes) -> bytes:
    m = b.make_manifest(HOTKEY, tracks, nonce=NONCE)
    m.update(changes)
    return json.dumps(m).encode()


def make_src(root: Path, tracks=BOTH) -> Path:
    src = root / "src"
    src.mkdir()
    (src / b.MANIFEST).write_bytes(manifest_bytes(tracks))
    for t in tracks:
        (src / t).mkdir()
        for f in b.CKPT_FILES:
            (src / t / f).write_bytes(f"{t}/{f}|".encode() * 300)
    return src


def write_tar(path: Path, members) -> Path:
    """Hand-made archive; members are (name, data) or (name, data, typeflag)."""
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as tar:
        for name, data, *kind in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            if kind:
                info.type, info.linkname = kind[0], "/etc/passwd"
            tar.addfile(info, io.BytesIO(data))
    return path


def set_header_field(raw: bytes, header_at: int, field_at: int, value: bytes) -> bytes:
    """Overwrite part of one tar header and recompute its checksum."""
    h = bytearray(raw[header_at:header_at + 512])
    h[field_at:field_at + len(value)] = value
    h[148:156] = b" " * 8
    h[148:156] = b"%06o\0 " % sum(h)
    return raw[:header_at] + bytes(h) + raw[header_at + 512:]


def refused(path: Path, match: str, *, code: str = "BUNDLE_FORMAT", max_bytes: int = MAX) -> None:
    with pytest.raises(BundleError, match=match) as e:
        b.read_bundle(path, max_bytes=max_bytes)
    assert e.value.code == code


# ----------------------------------------------------------------------------- happy path
def test_round_trip(tmp_path):
    src = make_src(tmp_path)
    tar = tmp_path / "bundle.tar"
    assert b.pack(src, tar) == file_hash(tar)

    with tarfile.open(tar) as t:  # the documented layout
        infos = t.getmembers()
    assert [i.name for i in infos] == [b.MANIFEST, f"long_read/{DATA}", f"long_read/{INDEX}",
                                       f"short_read/{DATA}", f"short_read/{INDEX}"]
    assert all(i.isreg() and i.mode == 0o644 and i.mtime == i.uid == i.gid == 0
               and i.uname == i.gname == "" for i in infos)

    bundle = b.read_bundle(tar, max_bytes=MAX)
    assert bundle.manifest == b.Manifest(hotkey=HOTKEY, nonce=NONCE, tracks=("long_read", "short_read"))

    dest = tmp_path / "weights"
    dirs = b.extract(bundle, dest)
    assert dirs == {t: dest / t for t in BOTH}
    for t, d in dirs.items():
        for f in b.CKPT_FILES:
            assert (d / f).read_bytes() == (src / t / f).read_bytes()
            assert stat.S_IMODE((d / f).stat().st_mode) == 0o444
        assert stat.S_IMODE(d.stat().st_mode) == 0o555
    assert stat.S_IMODE(dest.stat().st_mode) == 0o555
    with pytest.raises(FileExistsError):
        b.extract(bundle, dest)


def test_pack_is_deterministic(tmp_path):
    src = make_src(tmp_path)
    first = b.pack(src, tmp_path / "a.tar")
    for p in src.rglob("*"):
        os.utime(p, (1_700_000_000, 1_700_000_000))
        p.chmod(0o700 if p.is_dir() else 0o600)
    assert b.pack(src, tmp_path / "b.tar") == first


def test_single_track(tmp_path):
    tar = tmp_path / "bundle.tar"
    b.pack(make_src(tmp_path, ("short_read",)), tar)
    bundle = b.read_bundle(tar, max_bytes=MAX)
    assert set(bundle.members) == {b.MANIFEST, f"short_read/{DATA}", f"short_read/{INDEX}"}
    assert list(b.extract(bundle, tmp_path / "out")) == ["short_read"]


def test_make_manifest_fresh_nonce():
    a, c = (b.parse_manifest(json.dumps(b.make_manifest(HOTKEY, ["long_read"])).encode()) for _ in range(2))
    assert a.nonce != c.nonce and a.tracks == ("long_read",)


# ----------------------------------------------------------------------------- pack refusals
def test_pack_refuses_missing_or_unlisted_files(tmp_path):
    src = make_src(tmp_path, ("short_read",))
    (src / "long_read").mkdir()
    (src / "long_read" / INDEX).write_bytes(b"x")
    with pytest.raises(BundleError, match="does not list"):
        b.pack(src, tmp_path / "out.tar")
    (src / "long_read" / INDEX).unlink()
    (src / "short_read" / INDEX).unlink()
    (src / "short_read" / INDEX).mkdir()
    with pytest.raises(BundleError, match="missing or not a regular file"):
        b.pack(src, tmp_path / "out.tar")


# ----------------------------------------------------------------------------- manifest refusals
@pytest.mark.parametrize("changes", [
    {"declaration": {"training_data": [], "accept_weights_licence": False}},
    {"declaration": {"accept_weights_licence": "yes"}},
    {"declaration": None},
    {"tracks": {}},
    {"tracks": {"short_read": {"model_type": "WGS"}, "rna": {"model_type": "RNA"}}},
    {"tracks": {"long_read": {"model_type": "WGS"}}},
    {"tracks": ["short_read"]},
    {"nonce": "AB" * 16},
    {"nonce": "ab" * 15},
    {"hotkey": "not-a-hotkey"},
    {"hotkey": 5},
    {"format": "niome-bundle/2"},
    {"task": "uc05"},
])
def test_parse_manifest_refuses(changes):
    with pytest.raises(BundleError) as e:
        b.parse_manifest(manifest_bytes(**changes))
    assert e.value.code == "BUNDLE_FORMAT"


@pytest.mark.parametrize("data", [b"{", b"[]", b"\xff\xfe", b"[" * 30000 + b"]" * 30000,
                                  b" " * b.MAX_MANIFEST_BYTES + b"{}"])
def test_parse_manifest_refuses_bad_json(data):
    with pytest.raises(BundleError):
        b.parse_manifest(data)


# ----------------------------------------------------------------------------- reader refusals
GOOD = [(b.MANIFEST, manifest_bytes()), (f"short_read/{DATA}", b"d" * 700), (f"short_read/{INDEX}", b"i")]


@pytest.mark.parametrize("members, match", [
    ([*GOOD, ("evil.txt", b"x")], "unexpected member"),
    ([*GOOD, (f"../short_read/{INDEX}", b"x")], "unexpected member"),
    ([*GOOD, (f"/short_read/{INDEX}", b"x")], "unexpected member"),
    ([*GOOD, (f"short_read/{INDEX}", b"again")], "duplicate"),
    ([*GOOD[:2], (f"short_read/{INDEX}", b"", tarfile.SYMTYPE)], "not a regular file"),
    ([*GOOD[:2], (f"short_read/{INDEX}", b"", tarfile.LNKTYPE)], "not a regular file"),
    ([*GOOD, ("short_read", b"", tarfile.DIRTYPE)], "unexpected member"),
    ([GOOD[1], GOOD[0], GOOD[2]], "first member"),
    (GOOD[1:], "first member"),
    ([], "no manifest"),
    (GOOD[:2], "missing"),
    ([*GOOD, (f"long_read/{DATA}", b"x"), (f"long_read/{INDEX}", b"x")], "unlisted"),
    ([(b.MANIFEST, manifest_bytes(declaration={"accept_weights_licence": False})), *GOOD[1:]], "licence"),
    ([(b.MANIFEST, manifest_bytes(nonce="zz" * 16)), *GOOD[1:]], "nonce"),
    ([(b.MANIFEST, b" " * (b.MAX_MANIFEST_BYTES + 1)), *GOOD[1:]], "larger than"),
])
def test_read_refuses_bad_members(tmp_path, members, match):
    refused(write_tar(tmp_path / "x.tar", members), match)


def test_read_refuses_pax_headers(tmp_path):
    tar = tmp_path / "pax.tar"
    with tarfile.open(tar, "w", format=tarfile.PAX_FORMAT, pax_headers={"comment": "hi"}) as t:
        for name, data in GOOD:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    refused(tar, "unexpected member")


def test_read_refuses_damaged_archives(tmp_path):
    good = write_tar(tmp_path / "good.tar", GOOD)
    raw = good.read_bytes()
    members = b.read_bundle(good, max_bytes=MAX).members
    end = max(off + -(-size // 512) * 512 for off, size in members.values())  # the end-of-archive marker
    path = tmp_path / "bad.tar"

    def check(data: bytes, match: str) -> None:
        path.write_bytes(data)
        refused(path, match)

    path.write_bytes(raw[:end + 1024])  # minimal end-of-archive marker: two zero blocks
    assert b.read_bundle(path, max_bytes=MAX).manifest.tracks == ("short_read",)

    check(raw[:end], "truncated")
    check(raw[:end + 512], "truncated")
    check(raw[:700], "truncated")
    check(raw + b"x", "after the end-of-archive marker")
    check(raw[:end] + bytes(1024) + raw[512:], "after the end-of-archive marker")  # hidden members
    check(raw[:3] + b"X" + raw[4:], "checksum")
    check(set_header_field(raw, 0, 345, b"x"), "unexpected member 'x/manifest.json'")  # ustar prefix
    check(set_header_field(raw, 0, 257, b"ustar  \0"), "not ustar")  # GNU magic
    check(set_header_field(raw, 0, 124, b"\x80" + bytes(11)), "numeric field")  # base-256 size

    refused(good, "over the", code="BUNDLE_TOO_LARGE", max_bytes=len(raw) - 1)
    assert b.read_bundle(good, max_bytes=len(raw)).members[f"short_read/{INDEX}"][1] == 1
