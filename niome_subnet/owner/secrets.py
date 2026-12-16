"""Round secrets: each bundle round's X25519 key and master seed, and the owner's sketch salt.

Miners encrypt their bundles to the round's public key (`core/crypto.py`), so bundles stay private until
the round closes; the owner hotkey signs `crypto.key_message(netuid, round_id, pubkey_hex)` so nobody can
swap in another key. uc04sim designs the round from the seed, which is made only when evaluation starts (after
verify), so no evaluation data can exist while miners commit, and is published at close. The salt keys
the duplicate gate's sketches and is never mounted or published.

Files under `owner.keys_dir` (0700, outside the work dir: config validate checks that)::

    sketch.salt        32 random bytes, made once
    .lock              held while a round's secrets are created
    <round_id>/        0700
        enc.key        the 32-byte private key; unlinked after publication
        seed           64 lowercase hex + "\\n"; made when evaluation starts

Every file is created O_EXCL with mode 0600. The `round_secrets` row holds the public half (pubkey,
signature, signer, and once `create_seed` ran the sha256 of the seed hex) and is the commit point: `create`
writes the key first, so a round dir without a row is debris of a crash before the insert and is replaced, and
`create` on a round with a row returns that row's public data. Likewise a seed file without `seed_sha256` is
debris of a crash and is replaced. Nothing private is ever logged or returned.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import secrets
import shutil
import time
from pathlib import Path

from ..config import Config
from ..core import crypto
from ..core.chain import Chain, WalletRef
from ..errors import EXIT_USAGE, ConfigError, NiomeError, NotReady
from .db import Db

ENC_KEY = "enc.key"
SEED = "seed"
SALT = "sketch.salt"


def _write_new(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with open(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())  # on disk before anything depends on it (keys, seed, salt)


class RoundSecrets:
    def __init__(self, db: Db, cfg: Config, chain: Chain):
        self.db = db
        self.cfg = cfg
        self.chain = chain

    def _keys_dir(self) -> Path:
        keys = self.cfg.owner_keys_dir
        keys.mkdir(mode=0o700, parents=True, exist_ok=True)
        keys.chmod(0o700)
        return keys

    def create(self, round_id: str) -> dict:
        """Make the round's key (or return the existing one): the contract's public data. No seed yet:
        `create_seed` makes it when evaluation starts."""
        keys = self._keys_dir()
        with open(keys / ".lock", "a") as lock:  # another process creating the same round waits here
            fcntl.flock(lock, fcntl.LOCK_EX)
            row = self.db.round_secrets(round_id) or self._make(keys, round_id)
        return {"encryption": {"alg": crypto.ALG, "pubkey": row["enc_pubkey"], "signature": row["signature"],
                               "signer": row["signer"]}}

    def create_seed(self, round_id: str) -> str:
        """Make the round's master seed ; returns the sha256 of its hex."""
        self._row(round_id)
        keys = self._keys_dir()
        with open(keys / ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            row = self._row(round_id)
            if row["seed_sha256"] is not None:
                return row["seed_sha256"]
            path = keys / round_id / SEED
            path.unlink(missing_ok=True)  # left by a crash before the hash was written: never used
            seed_hex = secrets.token_hex(32)
            _write_new(path, (seed_hex + "\n").encode())
            digest = hashlib.sha256(seed_hex.encode()).hexdigest()
            self.db.x("UPDATE round_secrets SET seed_sha256=? WHERE round_id=?", (digest, round_id))
        return digest

    def _make(self, keys: Path, round_id: str) -> dict:
        wallet = WalletRef(self.cfg.wallet_name, self.cfg.wallet_hotkey, self.cfg.wallet_path)
        signer = self.cfg.owner_hotkey
        hotkey = self.chain.wallet_addresses(wallet)[1]
        if hotkey != signer:
            raise ConfigError("OWNER_WALLET_MISMATCH",
                              f"wallet {wallet.name}/{wallet.hotkey} has hotkey {hotkey}, not owner_hotkey {signer}",
                              hint="the round key is signed by the owner hotkey: configure the owner's wallet")
        private, public = crypto.generate_keypair()
        signature = self.chain.sign(wallet, crypto.key_message(self.cfg.netuid, round_id, public.hex()))
        d = keys / round_id
        if d.exists():  # left by a crash before the row was written: never used
            shutil.rmtree(d)
        d.mkdir(mode=0o700)
        _write_new(d / ENC_KEY, private)
        row = {"round_id": round_id, "enc_pubkey": public.hex(), "signature": signature.hex(),
               "signer": signer, "seed_sha256": None, "created_at": time.time()}
        self.db.put_round_secrets(row)
        return row

    def _row(self, round_id: str) -> dict:
        row = self.db.round_secrets(round_id)
        if row is None:
            raise NiomeError("ROUND_SECRETS_NOT_FOUND", f"round {round_id} has no round secrets", exit_code=EXIT_USAGE,
                             hint="only rounds whose task takes encrypted bundles have them")
        return row

    def public_key(self, round_id: str) -> bytes:
        return bytes.fromhex(self._row(round_id)["enc_pubkey"])

    def private_key(self, round_id: str) -> bytes:
        if self._row(round_id)["key_destroyed_at"] is not None:
            raise NotReady("KEY_DESTROYED", f"round {round_id}'s private key was destroyed after publication")
        return (self.cfg.owner_keys_dir / round_id / ENC_KEY).read_bytes()

    def seed_path(self, round_id: str) -> Path:
        if self._row(round_id)["seed_sha256"] is None:
            raise NotReady("NO_SEED", f"round {round_id} has no seed yet: it is made when evaluation starts")
        return self.cfg.owner_keys_dir / round_id / SEED

    def destroy(self, round_id: str) -> bool:
        """Delete the round's private key; False when it already was."""
        if self._row(round_id)["key_destroyed_at"] is not None:
            return False
        (self.cfg.owner_keys_dir / round_id / ENC_KEY).unlink(missing_ok=True)
        self.db.x("UPDATE round_secrets SET key_destroyed_at=? WHERE round_id=?", (time.time(), round_id))
        return True

    def salt(self) -> bytes:
        """The owner's secret sketch salt: 32 random bytes, made on first use."""
        path = self._keys_dir() / SALT
        with contextlib.suppress(FileExistsError):
            _write_new(path, secrets.token_bytes(32))
        salt = path.read_bytes()
        if len(salt) != 32:  # a crash while it was first written: never sketch with a short (guessable) salt
            raise NiomeError("SALT_CORRUPT", f"{path} holds {len(salt)} bytes, not 32",
                             hint="no sketch was made with it: delete the file and retry the validate jobs")
        return salt
