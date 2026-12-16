"""Round secrets: key, seed and signature on disk and in the DB, idempotent create, destruction, the salt."""

from __future__ import annotations

import hashlib
import json
import re
import stat

import pytest
import yaml

from niome_subnet.config import load_config
from niome_subnet.core import crypto
from niome_subnet.errors import ConfigError, NiomeError, NotReady
from niome_subnet.owner.db import Db
from niome_subnet.owner.secrets import RoundSecrets

from .fakechain import FakeChain

NETUID = 7


@pytest.fixture
def chain():
    return FakeChain()


@pytest.fixture
def db(tmp_path):
    d = Db(tmp_path / "owner.sqlite")
    yield d
    d.close()


def make_secrets(tmp_path, db, chain, wallet: str = "owner") -> RoundSecrets:
    owner_hotkey = chain.wallet_addresses(chain.wallet("owner"))[1]
    path = tmp_path / f"{wallet}.yaml"
    path.write_text(yaml.safe_dump({"netuid": NETUID, "owner_hotkey": owner_hotkey, "home": str(tmp_path / "home"),
                                    "wallet": {"name": wallet, "hotkey": "default", "path": "/fake"}}))
    return RoundSecrets(db, load_config(path, env={}), chain)


@pytest.fixture
def secrets(tmp_path, db, chain):
    return make_secrets(tmp_path, db, chain)


def mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_create_writes_private_files_and_returns_public_data_only(secrets, db, chain):
    out = secrets.create("r0001")
    enc, owner = out["encryption"], secrets.cfg.owner_hotkey
    assert (enc["alg"], enc["signer"]) == (crypto.ALG, owner)
    assert chain.verify(owner, crypto.key_message(NETUID, "r0001", enc["pubkey"]), bytes.fromhex(enc["signature"]))

    keys = secrets.cfg.owner_keys_dir
    assert mode(keys) == mode(keys / "r0001") == 0o700
    assert "seed_sha256" not in out and not (keys / "r0001" / "seed").exists()  # made when evaluation starts
    with pytest.raises(NotReady) as e:
        secrets.seed_path("r0001")
    assert e.value.code == "NO_SEED"
    digest = secrets.create_seed("r0001")
    assert mode(keys / "r0001" / "enc.key") == mode(keys / "r0001" / "seed") == 0o600
    private = secrets.private_key("r0001")
    assert crypto.public_key_of(private) == secrets.public_key("r0001") == bytes.fromhex(enc["pubkey"])
    seed = secrets.seed_path("r0001").read_text()
    assert re.fullmatch(r"[0-9a-f]{64}\n", seed)
    assert digest == db.round_secrets("r0001")["seed_sha256"] == hashlib.sha256(seed.strip().encode()).hexdigest()

    text = json.dumps(out) + json.dumps(db.round_secrets("r0001"))
    assert private.hex() not in text and seed.strip() not in text


def test_create_is_idempotent_and_replaces_a_dir_left_without_a_row(secrets):
    stale = secrets.cfg.owner_keys_dir / "r0002"
    stale.mkdir(parents=True)
    (stale / "enc.key").write_bytes(b"x" * 32)
    first = secrets.create("r0002")
    assert secrets.create("r0002") == first
    assert crypto.public_key_of(secrets.private_key("r0002")).hex() == first["encryption"]["pubkey"]


def test_create_seed_is_idempotent_and_replaces_a_seed_left_without_a_hash(secrets, db):
    with pytest.raises(NiomeError) as e:
        secrets.create_seed("r0009")  # no key, no round secrets
    assert e.value.code == "ROUND_SECRETS_NOT_FOUND"
    secrets.create("r0003")
    stale = secrets.cfg.owner_keys_dir / "r0003" / "seed"
    stale.write_text("0" * 64 + "\n")  # a crash after the file, before the hash
    digest = secrets.create_seed("r0003")
    assert stale.read_text() != "0" * 64 + "\n"
    assert secrets.create_seed("r0003") == digest == hashlib.sha256(stale.read_text().strip().encode()).hexdigest()


def test_old_databases_get_a_nullable_seed_hash(tmp_path):
    import sqlite3
    path = tmp_path / "old.sqlite"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE round_secrets (round_id TEXT PRIMARY KEY, enc_pubkey TEXT NOT NULL, signature TEXT "
                "NOT NULL, signer TEXT NOT NULL, seed_sha256 TEXT NOT NULL, created_at REAL NOT NULL, "
                "key_destroyed_at REAL)")
    con.execute("INSERT INTO round_secrets VALUES ('r0001', 'pk', 'sig', 'me', 'h', 1.0, NULL)")
    con.commit()
    con.close()
    d = Db(path)
    assert d.round_secrets("r0001")["seed_sha256"] == "h"
    d.put_round_secrets({"round_id": "r0002", "enc_pubkey": "pk", "signature": "sig", "signer": "me",
                         "seed_sha256": None, "created_at": 2.0})
    assert d.round_secrets("r0002")["seed_sha256"] is None
    d.close()


def test_create_refuses_a_wallet_that_is_not_the_owner(tmp_path, db, chain):
    other = make_secrets(tmp_path, db, chain, wallet="minerA")
    with pytest.raises(ConfigError) as e:
        other.create("r0001")
    assert e.value.code == "OWNER_WALLET_MISMATCH"
    assert db.round_secrets("r0001") is None
    assert not (other.cfg.owner_keys_dir / "r0001").exists()


def test_destroy_removes_only_the_private_key(secrets):
    out = secrets.create("r0001")
    assert secrets.destroy("r0001") is True
    assert not (secrets.cfg.owner_keys_dir / "r0001" / "enc.key").exists()
    with pytest.raises(NotReady) as e:
        secrets.private_key("r0001")
    assert e.value.code == "KEY_DESTROYED"
    assert secrets.destroy("r0001") is False
    assert secrets.public_key("r0001").hex() == out["encryption"]["pubkey"]
    secrets.create_seed("r0001")
    assert secrets.seed_path("r0001").is_file()
    assert secrets.create("r0001") == out


def test_salt_is_made_once(secrets, tmp_path, db, chain):
    salt = secrets.salt()
    assert len(salt) == 32 and secrets.salt() == salt
    assert make_secrets(tmp_path, db, chain).salt() == salt
    assert mode(secrets.cfg.owner_keys_dir / "sketch.salt") == 0o600


def test_a_short_salt_is_refused(secrets):
    secrets.cfg.owner_keys_dir.mkdir(parents=True)
    (secrets.cfg.owner_keys_dir / "sketch.salt").write_bytes(b"")  # a crash while it was first written
    with pytest.raises(NiomeError) as e:
        secrets.salt()
    assert e.value.code == "SALT_CORRUPT"
