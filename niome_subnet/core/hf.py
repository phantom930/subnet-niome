"""Bundle transport over the Hugging Face Hub, shared by miner and owner (blocking; callers use a thread).

A miner uploads its encrypted bundle (`niome-enc/1`, core/crypto) to a public Hugging Face model repo at
`codec.bundle_path(round_id, hotkey, commit_hash)` and commits only the repo id `<namespace>/<repo>`. The
owner derives the same path and downloads the file with huggingface_hub, then decrypts it with the round
key. Encryption is unchanged: the per-round X25519 key, signed by the owner hotkey, decides who can read a
bundle, so a public repo leaks nothing; the on-chain commit hash binds the plaintext, so a file changed
after the commit can only fail the owner's checks.

- `upload` creates the repo if it does not exist (always public) and returns the file pinned to the
  commit the upload made.
- `resolve` pins the repo's current head commit and reads the file's size (and, for LFS/Xet files, its
  sha256) at that commit; `download` downloads exactly that commit's file, refusing one over `max_bytes`
  from the metadata before downloading it, then checks the size (and sha256) of what arrived.

Reads are anonymous (`token=False`), as the owner reads every miner's repo: a private or gated repo is
`NOT_FOUND`. Uploads use huggingface_hub's own token (`HF_TOKEN`, or `hf auth login`); niome's config
never holds one.

Every Hub failure becomes `HfError`: `NOT_FOUND` (no such repo or file, or not public), `TOO_LARGE`,
`MISMATCH` (the download is not the file the metadata describes) or `UNREACHABLE` (`network=True`: the
caller's own connectivity, or the Hub having trouble). huggingface_hub's HTTP errors subclass OSError;
they never escape as one, so an OSError from here is a local problem (full disk). Messages name the repo,
never a token.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import shutil
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional, Protocol, Union

REPO_TYPE = "model"
ANONYMOUS = False  # huggingface_hub: token=False sends no token
Token = Union[str, bool, None]


class HfError(Exception):
    """Codes: NOT_FOUND, TOO_LARGE, MISMATCH, UNREACHABLE."""

    def __init__(self, code: str, message: str, *, network: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.network = network


@dataclass(frozen=True)
class HfRef:
    """A file in a Hugging Face model repo at one commit."""

    repo_id: str
    revision: str  # a 40-hex commit sha
    path: str

    def __str__(self) -> str:
        return f"hf://{self.repo_id}@{self.revision}/{self.path}"


@dataclass(frozen=True)
class HfFile:
    ref: HfRef
    size: int
    sha256: Optional[str]  # LFS/Xet files only; plain git files have a git blob id instead


@dataclass(frozen=True)
class HfDownload:
    ref: HfRef
    size: int
    sha256: str


class Backend(Protocol):
    def upload(self, file: Path, repo_id: str, path_in_repo: str, *, message: str) -> str: ...

    def head(self, repo_id: str) -> str: ...

    def info(self, ref: HfRef) -> HfFile: ...

    def download(self, ref: HfRef, local_dir: Path) -> Path: ...


class HubBackend:
    """The real Hub through huggingface_hub (imported on first use). Reads are anonymous."""

    def upload(self, file: Path, repo_id: str, path_in_repo: str, *, message: str) -> str:
        from huggingface_hub import HfApi

        api = HfApi()
        with _hub_errors(repo_id):
            api.create_repo(repo_id, repo_type=REPO_TYPE, private=False, exist_ok=True)
            return api.upload_file(path_or_fileobj=str(file), path_in_repo=path_in_repo, repo_id=repo_id,
                                   repo_type=REPO_TYPE, commit_message=message).oid

    def head(self, repo_id: str) -> str:
        from huggingface_hub import HfApi

        with _hub_errors(repo_id):
            sha = HfApi().model_info(repo_id, token=ANONYMOUS).sha
        if not sha:
            raise HfError("NOT_FOUND", f"{repo_id}: the Hub names no head commit", network=True)
        return sha

    def info(self, ref: HfRef) -> HfFile:
        from huggingface_hub import HfApi
        from huggingface_hub.hf_api import RepoFile

        with _hub_errors(ref.repo_id):
            items = HfApi().get_paths_info(ref.repo_id, [ref.path], revision=ref.revision, repo_type=REPO_TYPE,
                                           token=ANONYMOUS)
        f = next((i for i in items if isinstance(i, RepoFile) and i.path == ref.path), None)
        if f is None:
            raise HfError("NOT_FOUND", f"{ref.repo_id}: no file {ref.path} at commit {ref.revision}")
        return HfFile(ref=ref, size=int(f.size), sha256=f.lfs.sha256 if f.lfs else None)

    def download(self, ref: HfRef, local_dir: Path) -> Path:
        from huggingface_hub import hf_hub_download

        with _hub_errors(ref.repo_id):
            return Path(hf_hub_download(ref.repo_id, ref.path, revision=ref.revision, repo_type=REPO_TYPE,
                                        local_dir=local_dir, token=ANONYMOUS))


@contextmanager
def _hub_errors(repo_id: str) -> Iterator[None]:
    """Translate huggingface_hub / httpx failures into HfError; let local OSErrors through."""
    import httpx
    from huggingface_hub import errors as e

    try:
        yield
    except (e.RepositoryNotFoundError, e.RevisionNotFoundError, e.RemoteEntryNotFoundError,
            e.DisabledRepoError, e.HFValidationError) as x:  # GatedRepoError is a RepositoryNotFoundError
        raise HfError("NOT_FOUND", f"{repo_id}: {type(x).__name__} (missing, or not public)") from None
    except e.HfHubHTTPError as x:
        status = x.response.status_code if x.response is not None else None
        if status in (401, 403, 404):
            raise HfError("NOT_FOUND", f"{repo_id}: HTTP {status} (missing, or not public)") from None
        raise HfError("UNREACHABLE", f"{repo_id}: HTTP {status}", network=True) from None
    except (httpx.TransportError, e.LocalEntryNotFoundError, e.XetDownloadError) as x:
        raise HfError("UNREACHABLE", f"{repo_id}: {type(x).__name__}: {x}", network=True) from None


_backend: Backend = HubBackend()


def set_test_backend(backend: Optional[Backend] = None) -> None:
    """Tests only: replace the Hub. `set_test_backend()` restores the real one."""
    global _backend
    _backend = backend or HubBackend()


def upload(file: Path, repo_id: str, path_in_repo: str, *, message: str = "niome bundle") -> HfRef:
    """Upload `file` to the public repo `repo_id` (created if missing) at `path_in_repo`."""
    revision = _backend.upload(Path(file), repo_id, path_in_repo, message=message)
    return HfRef(repo_id=repo_id, revision=revision, path=path_in_repo)


def resolve(repo_id: str, path: str) -> HfFile:
    """The file `path` of `repo_id` at the repo's current head commit, read anonymously."""
    return _backend.info(HfRef(repo_id=repo_id, revision=_backend.head(repo_id), path=path))


def download(repo_id: str, path: str, dst: Path, *, max_bytes: int) -> HfDownload:
    """Download `path` of `repo_id` (head commit, pinned once) into the new file `dst` (0600; nothing is
    left behind on failure)."""
    meta = resolve(repo_id, path)
    if meta.size > max_bytes:
        raise HfError("TOO_LARGE", f"{repo_id}: {path} has {meta.size} bytes, above {max_bytes}")
    dst = Path(dst)
    tmp = dst.parent / f".hf-{secrets.token_hex(8)}"
    tmp.mkdir(mode=0o700)
    try:
        got = _backend.download(meta.ref, tmp)
        size, digest = _sha256(got)
        if size != meta.size or (meta.sha256 is not None and digest != meta.sha256):
            raise HfError("MISMATCH", f"{repo_id}: the download of {path} is not the file the Hub describes",
                          network=True)
        os.chmod(got, 0o600)
        os.link(got, dst)  # FileExistsError if dst exists
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return HfDownload(ref=meta.ref, size=size, sha256=digest)


def _sha256(path: Path) -> tuple[int, str]:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            size += len(chunk)
            h.update(chunk)
    return size, h.hexdigest()
