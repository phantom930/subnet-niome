"""Miner side of bundle rounds: make, check, pack and encrypt a `niome-bundle/1` (core/bundle.py).

    bundle init DIR ──► (train: replace DIR/<track>/ checkpoints) ──► bundle check DIR
        ──► bundle pack DIR -o B.tar ──► bundle upload B.tar --repo <user>/<repo>
            (encrypts to the round key, uploads to the public Hugging Face repo)
        ──► miner submit B.tar          (commits only the repo id)

- The manifest written by `init_bundle` names the wallet's hotkey and a fresh nonce; the owner
  rejects a bundle whose manifest names another hotkey, so every step here checks it first.
- `check_bundle` runs the owner's own checks (`bundle.read_bundle`): a dir is packed into a temp
  file first, so a dir and its packed tar give the same report and hashes.
- `encrypt_bundle` encrypts only to a key the chain vouches for: the configured `owner_hotkey`
  must be the subnet owner's hotkey on chain and must have signed the round's public key
  (`crypto.key_message`), so an owner API that is not the subnet owner's cannot read the bundle.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from ..config import DEFAULTS, Config
from ..core import bundle, codec, crypto
from ..core.chain import Chain
from ..errors import ConfigError, NiomeError, Rejected

NOT_A_TAR_HINT = "pass the plaintext bundle tar (niome miner bundle pack DIR -o FILE), not the encrypted file"


def _check_hotkey(manifest: bundle.Manifest, hotkey: str) -> None:
    if manifest.hotkey != hotkey:
        raise Rejected("BUNDLE_HOTKEY_MISMATCH",
                       f"the manifest names hotkey {manifest.hotkey}, this wallet's hotkey is {hotkey}",
                       hint="the owner rejects a bundle made for another hotkey: set the manifest's hotkey "
                            "(niome miner bundle init with this wallet) and pack again")


def init_bundle(dir: Path, hotkey: str, tracks, *, stock: bool = False, runner=None,
                images: dict | None = None) -> dict:
    """Start a bundle source dir: manifest.json for `hotkey` with a fresh nonce and, with `stock`, each
    track's stock checkpoint, exported through the DeepVariant image, as a starting point."""
    tracks = sorted(set(tracks))
    if not tracks or not set(tracks) <= set(bundle.MODEL_TYPES):
        raise ConfigError("UNKNOWN_TRACK", f"tracks must be some of {sorted(bundle.MODEL_TYPES)}, got {tracks}")
    path = dir / bundle.MANIFEST
    if path.exists():
        raise ConfigError("BUNDLE_EXISTS", f"{path} exists", hint="edit it, or init another dir")
    dir.mkdir(parents=True, exist_ok=True)
    if stock:
        taken = [str(dir / t) for t in tracks if (dir / t).exists()]
        if taken:
            raise ConfigError("BUNDLE_EXISTS", f"{', '.join(taken)} exist; --stock would replace them")
        # Docker and the uc04 adapter are needed for --stock only.
        from ..tasks.runner import DockerRunner, RunnerError
        from ..tasks.uc04_v060.adapter import export_stock

        image = (images or DEFAULTS["task"]["images"])["deepvariant"]
        runner = runner or DockerRunner()
        for t in tracks:
            try:
                export_stock(runner, image, bundle.MODEL_TYPES[t], dir / t)
            except (RunnerError, RuntimeError) as e:
                raise NiomeError("STOCK_EXPORT_FAILED", f"{t}: {e}",
                                 hint=f"--stock needs Docker and the image {image} (docker pull {image})") from None
    manifest = bundle.make_manifest(hotkey, tracks)
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    return {"dir": str(dir), "manifest": str(path), "hotkey": hotkey, "nonce": manifest["nonce"],
            "tracks": tracks, "stock": stock}


def pack_bundle(dir: Path, out: Path, *, hotkey: str) -> dict:
    """Write the deterministic bundle tar of `dir` to `out`; its hashes as the commit will name them."""
    path = dir / bundle.MANIFEST
    if not path.is_file():
        raise ConfigError("MANIFEST_NOT_FOUND", f"{path} not found", hint="niome miner bundle init DIR")
    try:
        manifest = bundle.parse_manifest(path.read_bytes())
        _check_hotkey(manifest, hotkey)
        bundle_hash = bundle.pack(dir, out)
    except bundle.BundleError as e:
        raise Rejected(e.code, f"{dir}: {e.message}") from None
    return {"bundle": str(out), "bundle_hash": bundle_hash,
            "commit_hash": codec.commit_hash(bundle_hash, hotkey, manifest.nonce), "nonce": manifest.nonce,
            "tracks": list(manifest.tracks), "size_bytes": out.stat().st_size}


def check_bundle(path: Path, *, hotkey: str, max_bytes: int) -> dict:
    """What the owner would refuse in the bundle tar or source dir `path`, and the manifest hotkey."""
    if path.is_dir():
        with tempfile.TemporaryDirectory(prefix="niome-check-") as tmp:
            tar = Path(tmp) / "bundle.tar"
            pack_bundle(path, tar, hotkey=hotkey)
            return _check_tar(tar, path, hotkey=hotkey, max_bytes=max_bytes)
    if not path.is_file():
        raise ConfigError("BUNDLE_NOT_FOUND", f"bundle file not found: {path}")
    return _check_tar(path, path, hotkey=hotkey, max_bytes=max_bytes)


def _check_tar(tar: Path, path: Path, *, hotkey: str, max_bytes: int) -> dict:
    """Check `tar`, the bundle of `path` (itself, or the source dir it was packed from)."""
    try:
        b = bundle.read_bundle(tar, max_bytes=max_bytes)
    except bundle.BundleError as e:
        raise Rejected(e.code, f"{path}: {e.message}",
                       hint=NOT_A_TAR_HINT if e.code == "BUNDLE_FORMAT" else None) from None
    _check_hotkey(b.manifest, hotkey)
    bundle_hash = codec.file_hash(tar)
    return {"path": str(path), "hotkey": hotkey, "nonce": b.manifest.nonce, "tracks": list(b.manifest.tracks),
            "bundle_hash": bundle_hash, "commit_hash": codec.commit_hash(bundle_hash, hotkey, b.manifest.nonce),
            "size_bytes": tar.stat().st_size, "members": {name: size for name, (_, size) in b.members.items()}}


async def round_key(round_view: dict, chain: Chain, cfg: Config) -> bytes:
    """The round's public key from the owner API, once the chain vouches for it: the configured owner_hotkey
    must be the subnet owner's hotkey and must have signed `crypto.key_message(...)` for this key."""
    rid, contract = round_view["round_id"], round_view.get("contract") or {}
    if not contract.get("requires_bundle"):
        raise Rejected("NOT_A_BUNDLE_ROUND", f"round {rid} takes no bundles", hint="submit without a bundle")
    owner = cfg.owner_hotkey
    mg = await chain.metagraph(cfg.netuid)
    if mg is None or mg.owner_hotkey != owner:
        raise Rejected("OWNER_MISMATCH", f"owner_hotkey {owner} (your config) is not the owner hotkey of subnet "
                                         f"{cfg.netuid} on chain ({mg.owner_hotkey if mg else 'no such subnet'})",
                       hint="check owner_hotkey and netuid in your config")
    enc = contract.get("encryption") or {}
    try:
        pubkey, signature = bytes.fromhex(enc["pubkey"]), bytes.fromhex(enc["signature"])
    except (KeyError, TypeError, ValueError):
        pubkey, signature = b"", b""
    if (enc.get("alg") != crypto.ALG or len(pubkey) != 32
            or not chain.verify(owner, crypto.key_message(cfg.netuid, rid, pubkey.hex()), signature)):
        raise Rejected("ROUND_KEY_NOT_SIGNED", f"the owner API's key for round {rid} is not signed by "
                                               f"owner_hotkey {owner}",
                       hint="do not encrypt to it: check api_url (it may not be the subnet owner's API)")
    return pubkey


async def encrypt_bundle(tar: Path, out: Path, *, round_view: dict, chain: Chain, cfg: Config) -> dict:
    """Encrypt the bundle `tar` into the new file `out` for the round's key, once the chain vouches for it."""
    pubkey = await round_key(round_view, chain, cfg)
    try:
        cipher_hash = crypto.encrypt_file(tar, out, round_id=round_view["round_id"], pubkey=pubkey)
    except FileExistsError:
        raise ConfigError("OUTPUT_EXISTS", f"{out} exists", hint="remove it or choose another -o") from None
    return {"round_id": round_view["round_id"], "cipher_hash": cipher_hash, "file": str(out),
            "size_bytes": out.stat().st_size}
