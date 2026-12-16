"""core/hf.py: Hub failures become HfError (never the OSError huggingface_hub's HTTP errors are), and a
download leaves nothing behind but the file it was asked for."""

from __future__ import annotations

import hashlib
import stat

import httpx
import pytest
from huggingface_hub import errors as hub_errors

from niome_subnet.core import hf
from niome_subnet.core.hf import HfError

from .bundles import FakeHub

REPO = "minera/niome"
PATH = "niome/r0001/hk/abc.enc"


@pytest.fixture
def hub():
    h = FakeHub().install()
    yield h
    h.uninstall()


def _response(status: int) -> httpx.Response:
    return httpx.Response(status, request=httpx.Request("GET", "https://huggingface.co/api/models/x"))


@pytest.mark.parametrize("exc,code,network", [
    (lambda: hub_errors.RepositoryNotFoundError("no", response=_response(404)), "NOT_FOUND", False),
    (lambda: hub_errors.GatedRepoError("gated", response=_response(403)), "NOT_FOUND", False),
    (lambda: hub_errors.RevisionNotFoundError("no", response=_response(404)), "NOT_FOUND", False),
    (lambda: hub_errors.RemoteEntryNotFoundError("no", response=_response(404)), "NOT_FOUND", False),
    (lambda: hub_errors.HfHubHTTPError("unauthorized", response=_response(401)), "NOT_FOUND", False),
    (lambda: hub_errors.HfHubHTTPError("busy", response=_response(503)), "UNREACHABLE", True),
    (lambda: hub_errors.HfHubHTTPError("slow down", response=_response(429)), "UNREACHABLE", True),
    (lambda: httpx.ConnectError("down"), "UNREACHABLE", True),
    (lambda: httpx.ReadTimeout("slow"), "UNREACHABLE", True),
    (lambda: hub_errors.LocalEntryNotFoundError("offline"), "UNREACHABLE", True),
])
def test_hub_errors_become_hf_errors(exc, code, network):
    with pytest.raises(HfError) as e:
        with hf._hub_errors(REPO):
            raise exc()
    assert (e.value.code, e.value.network) == (code, network)
    assert REPO in e.value.message


def test_a_local_oserror_is_not_blamed_on_the_hub():
    with pytest.raises(OSError) as e:
        with hf._hub_errors(REPO):
            raise OSError(28, "No space left on device")
    assert not isinstance(e.value, HfError)


def test_download_pins_the_head_and_leaves_only_the_file(hub, tmp_path):
    hub.put(REPO, PATH, b"old")
    sha = hub.put(REPO, PATH, b"ciphertext")
    dst = tmp_path / "b.enc"
    got = hf.download(REPO, PATH, dst, max_bytes=100)
    assert got == hf.HfDownload(ref=hf.HfRef(REPO, sha, PATH), size=10, sha256=hashlib.sha256(b"ciphertext").hexdigest())
    assert str(got.ref) == f"hf://{REPO}@{sha}/{PATH}"
    assert dst.read_bytes() == b"ciphertext" and stat.S_IMODE(dst.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["b.enc"]


def test_download_refuses_an_existing_destination(hub, tmp_path):
    hub.put(REPO, PATH, b"ciphertext")
    dst = tmp_path / "b.enc"
    dst.write_bytes(b"mine")
    with pytest.raises(FileExistsError):
        hf.download(REPO, PATH, dst, max_bytes=100)
    assert dst.read_bytes() == b"mine" and [p.name for p in tmp_path.iterdir()] == ["b.enc"]


def test_download_refuses_too_large_before_downloading(hub, tmp_path):
    hub.put(REPO, PATH, b"x" * 101)
    with pytest.raises(HfError) as e:
        hf.download(REPO, PATH, tmp_path / "b.enc", max_bytes=100)
    assert e.value.code == "TOO_LARGE" and hub.downloads == [] and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("lfs", [True, False])
def test_a_download_that_differs_from_the_metadata_is_refused(hub, tmp_path, monkeypatch, lfs):
    hub.lfs = lfs
    hub.put(REPO, PATH, b"ciphertext")
    real = hub.download

    def tampered(ref, local_dir):
        out = real(ref, local_dir)
        out.write_bytes(b"CIPHERTEXT" if lfs else b"short")  # same size (sha256 caught) or another size
        return out

    monkeypatch.setattr(hub, "download", tampered)
    with pytest.raises(HfError) as e:
        hf.download(REPO, PATH, tmp_path / "b.enc", max_bytes=100)
    assert e.value.code == "MISMATCH" and list(tmp_path.iterdir()) == []


def test_upload_returns_the_file_pinned_to_its_commit(hub, tmp_path):
    src = tmp_path / "b.enc"
    src.write_bytes(b"ciphertext")
    ref = hf.upload(src, REPO, PATH)
    assert ref == hf.HfRef(REPO, hub.head(REPO), PATH)
    assert hf.resolve(REPO, PATH) == hf.HfFile(ref=ref, size=10, sha256=hashlib.sha256(b"ciphertext").hexdigest())
