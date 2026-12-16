"""Shared test helpers for bundle rounds: weights dirs, packed and encrypted bundles, and `FakeHub`, an
in-memory Hugging Face Hub for core/hf."""

from __future__ import annotations

import hashlib
import json
import secrets
import tempfile
from pathlib import Path

from niome_subnet.core import bundle, codec, crypto, hf

WEIGHTS = b"niome-test-weights"


def make_weights_dir(dir: Path, hotkey: str, tracks, *, content: bytes | dict[str, bytes] = WEIGHTS) -> Path:
    """A bundle source dir: manifest.json + <track>/<checkpoint files>.

    `content` is the bytes of every checkpoint file, or {checkpoint file name: bytes}
    (`tasks.mock.MOCK_STOCK_FILES` makes a stock copy for the mock adapter).
    """
    files = content if isinstance(content, dict) else dict.fromkeys(bundle.CKPT_FILES, content)
    dir.mkdir(parents=True, exist_ok=True)
    (dir / bundle.MANIFEST).write_text(json.dumps(bundle.make_manifest(hotkey, tracks)))
    for track in tracks:
        (dir / track).mkdir()
        for name, data in files.items():
            (dir / track / name).write_bytes(data)
    return dir


def build_bundle(tmp: Path, hotkey: str, tracks, *,
                 content: bytes | dict[str, bytes] = WEIGHTS) -> tuple[Path, str, str, str]:
    """Pack a new bundle in a fresh dir under `tmp`: (tar path, bundle_hash, nonce, commit_hash)."""
    work = Path(tempfile.mkdtemp(prefix="bundle-", dir=tmp))
    src = make_weights_dir(work / "src", hotkey, tracks, content=content)
    tar = work / "bundle.tar"
    bundle_hash = bundle.pack(src, tar)
    nonce = bundle.parse_manifest((src / bundle.MANIFEST).read_bytes()).nonce
    return tar, bundle_hash, nonce, codec.commit_hash(bundle_hash, hotkey, nonce)


def encrypt_for(tar: Path, round_id: str, pubkey: bytes) -> Path:
    """Encrypt `tar` to a round key, into a new file next to it."""
    out = tar.with_name(f"{tar.name}.{secrets.token_hex(4)}.enc")
    crypto.encrypt_file(tar, out, round_id=round_id, pubkey=pubkey)
    return out


class FakeHub:
    """An in-memory Hugging Face Hub behind core/hf (`hf.set_test_backend`).

    Each repo is a list of commits, each a full snapshot {path: bytes}; the head is the last one. Reads are
    anonymous, so a repo in `private` reads as missing; a repo in `down` fails as the network would.
    `lfs=False` makes the Hub give no sha256 (plain git files). `downloads` lists the (repo, path) downloaded.
    """

    def __init__(self) -> None:
        self.repos: dict[str, list[tuple[str, dict[str, bytes]]]] = {}
        self.private: set[str] = set()
        self.down: set[str] = set()
        self.lfs = True
        self.downloads: list[tuple[str, str]] = []

    # -- test helpers
    def put(self, repo_id: str, path: str, data: bytes) -> str:
        """A new commit with `path` set to `data`; returns its sha."""
        commits = self.repos.setdefault(repo_id, [])
        files = dict(commits[-1][1]) if commits else {}
        files[path] = data
        sha = hashlib.sha1(secrets.token_bytes(16)).hexdigest()
        commits.append((sha, files))
        return sha

    def remove(self, repo_id: str, path: str) -> str:
        files = dict(self.repos[repo_id][-1][1])
        del files[path]
        sha = hashlib.sha1(secrets.token_bytes(16)).hexdigest()
        self.repos[repo_id].append((sha, files))
        return sha

    def put_bundle(self, repo_id: str, round_id: str, hotkey: str, commit_hash: str, data: bytes) -> str:
        """Upload `data` where the owner looks for `hotkey`'s bundle `commit_hash`; returns its path."""
        path = codec.bundle_path(round_id, hotkey, commit_hash)
        self.put(repo_id, path, data)
        return path

    def head_files(self, repo_id: str) -> dict[str, bytes]:
        return self.repos[repo_id][-1][1]

    def install(self) -> FakeHub:
        hf.set_test_backend(self)
        return self

    def uninstall(self) -> None:
        hf.set_test_backend()

    # -- core/hf backend
    def upload(self, file: Path, repo_id: str, path_in_repo: str, *, message: str) -> str:
        return self.put(repo_id, path_in_repo, Path(file).read_bytes())

    def _readable(self, repo_id: str) -> list[tuple[str, dict[str, bytes]]]:
        if repo_id in self.down:
            raise hf.HfError("UNREACHABLE", f"{repo_id}: ConnectError", network=True)
        if repo_id not in self.repos or repo_id in self.private:
            raise hf.HfError("NOT_FOUND", f"{repo_id}: RepositoryNotFoundError (missing, or not public)")
        return self.repos[repo_id]

    def head(self, repo_id: str) -> str:
        return self._readable(repo_id)[-1][0]

    def _file(self, ref: hf.HfRef) -> bytes:
        files = next((f for sha, f in self._readable(ref.repo_id) if sha == ref.revision), None)
        if files is None or ref.path not in files:
            raise hf.HfError("NOT_FOUND", f"{ref.repo_id}: no file {ref.path} at commit {ref.revision}")
        return files[ref.path]

    def info(self, ref: hf.HfRef) -> hf.HfFile:
        data = self._file(ref)
        return hf.HfFile(ref=ref, size=len(data), sha256=hashlib.sha256(data).hexdigest() if self.lfs else None)

    def download(self, ref: hf.HfRef, local_dir: Path) -> Path:
        data = self._file(ref)
        self.downloads.append((ref.repo_id, ref.path))
        out = Path(local_dir) / ref.path
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        return out
