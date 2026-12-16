"""Owner database: SQLite with the tables of doc §10, plus the watcher's raw
records, champions (doc §7) and an audit log (doc §9.5).

"The chain says X" lives in `extrinsics`, `payments`, `chain_commitments` and
`watcher_state`; "we decided Y" lives in `rounds`, `commitments`,
`evaluations`, `champions`, `policy_vectors`, `weights_set` and
`weights_published`.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from ..core.payments import ExtrinsicRecord
from ..core.weights import Champion

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
    round_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL UNIQUE,
    adapter TEXT NOT NULL,
    adapter_version TEXT NOT NULL,
    phase TEXT NOT NULL,
    created_block INTEGER NOT NULL,
    window_start INTEGER NOT NULL,
    open_block INTEGER,
    commit_deadline INTEGER,
    commit_blocks INTEGER NOT NULL,
    close_block INTEGER,
    fee_rao INTEGER NOT NULL,
    target TEXT NOT NULL,
    contract_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    published_at REAL,
    published_block INTEGER
);
CREATE TABLE IF NOT EXISTS round_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id TEXT NOT NULL,
    from_phase TEXT,
    to_phase TEXT NOT NULL,
    block INTEGER,
    actor TEXT NOT NULL,
    detail_json TEXT,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS extrinsics (
    block INTEGER NOT NULL,
    xt_index INTEGER NOT NULL,
    signer TEXT NOT NULL,
    module TEXT NOT NULL,
    function TEXT NOT NULL,
    success INTEGER NOT NULL,
    dest TEXT,
    amount_rao INTEGER NOT NULL,
    PRIMARY KEY (block, xt_index)
);
CREATE TABLE IF NOT EXISTS payments (
    block INTEGER NOT NULL,
    xt_index INTEGER NOT NULL,
    from_coldkey TEXT NOT NULL,
    amount INTEGER NOT NULL,
    used_by TEXT,
    PRIMARY KEY (block, xt_index)
);
CREATE INDEX IF NOT EXISTS payments_from ON payments(from_coldkey);
CREATE TABLE IF NOT EXISTS chain_commitments (
    block INTEGER NOT NULL,
    xt_index INTEGER NOT NULL,
    hotkey TEXT NOT NULL,
    netuid INTEGER NOT NULL,
    payload TEXT,
    success INTEGER NOT NULL,
    owner_coldkey TEXT,
    PRIMARY KEY (block, xt_index)
);
CREATE INDEX IF NOT EXISTS chain_commitments_hotkey ON chain_commitments(hotkey, block);
CREATE TABLE IF NOT EXISTS commitments (
    round_id TEXT NOT NULL,
    hotkey TEXT NOT NULL,
    block INTEGER NOT NULL,
    xt_index INTEGER NOT NULL,
    commit_hash TEXT,
    pay_ref TEXT,
    status TEXT NOT NULL,
    reason TEXT,
    detail TEXT,
    owner_coldkey TEXT,
    payload TEXT,
    PRIMARY KEY (round_id, hotkey)
);
-- Bundle rounds: the download and intake of each accepted submission's encrypted bundle.
-- status: waiting (not final; may have failed attempts) | ok (intake passed) | rejected (reason).
CREATE TABLE IF NOT EXISTS bundles (
    round_id TEXT NOT NULL,
    hotkey TEXT NOT NULL,
    bundle_hash TEXT,
    tracks TEXT,
    commit_hash TEXT,
    url TEXT,  -- unused: bundle urls before Hugging Face
    repo TEXT,  -- the committed Hugging Face repo id
    source TEXT,  -- what was downloaded: hf://<repo>@<commit sha>/<path>
    status TEXT,
    reason TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    first_attempt_at REAL,
    last_error TEXT,
    cipher_hash TEXT,
    size_bytes INTEGER,
    fetched_at REAL,
    PRIMARY KEY (round_id, hotkey)
);
-- Background work of the owner node (owner/jobs.py).
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    track TEXT,
    hotkey TEXT,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL,
    not_before REAL NOT NULL DEFAULT 0,
    error TEXT,
    result_json TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, not_before);
CREATE INDEX IF NOT EXISTS jobs_round ON jobs(round_id, kind);
-- Per bundle round: the public half of the bundle key and the master seed's hash (NULL until the
-- seed is made, when evaluation starts). The private key and the seed itself are files under owner.keys_dir.
CREATE TABLE IF NOT EXISTS round_secrets (
    round_id TEXT PRIMARY KEY,
    enc_pubkey TEXT NOT NULL,
    signature TEXT NOT NULL,
    signer TEXT NOT NULL,
    seed_sha256 TEXT,
    created_at REAL NOT NULL,
    key_destroyed_at REAL
);
-- One row per accepted (pending) track of a bundle round: what the duplicate gate compares later
-- submissions against.
CREATE TABLE IF NOT EXISTS fingerprints (
    round_id TEXT NOT NULL,
    track TEXT NOT NULL,
    hotkey TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    sketch_path TEXT NOT NULL,
    PRIMARY KEY (round_id, track, hotkey)
);
CREATE INDEX IF NOT EXISTS fingerprints_track ON fingerprints(track);
CREATE TABLE IF NOT EXISTS evaluations (
    round_id TEXT NOT NULL,
    track TEXT NOT NULL,
    hotkey TEXT NOT NULL,
    status TEXT NOT NULL,
    final REAL,
    ci_low REAL,
    ci_high REAL,
    gate TEXT,
    reward_over_baseline REAL,
    details_json TEXT,
    PRIMARY KEY (round_id, track, hotkey)
);
CREATE TABLE IF NOT EXISTS champions (
    track TEXT PRIMARY KEY,
    hotkey TEXT NOT NULL,
    final REAL NOT NULL,
    ci_low REAL,
    ci_high REAL,
    commit_block INTEGER NOT NULL,
    commit_xt INTEGER NOT NULL,
    round_id TEXT NOT NULL,
    won_round_seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS policy_vectors (
    round_id TEXT PRIMARY KEY,
    round_seq INTEGER NOT NULL,
    shares_json TEXT NOT NULL,
    decisions_json TEXT NOT NULL,
    created_block INTEGER,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS weights_set (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    block INTEGER,
    vector_json TEXT NOT NULL,
    tx_hash TEXT,
    ok INTEGER NOT NULL,
    error_code TEXT,
    seq INTEGER,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS weights_published (
    seq INTEGER NOT NULL,
    round_id TEXT,
    issued_block INTEGER NOT NULL,
    valid_until_block INTEGER NOT NULL,
    vector_json BLOB NOT NULL,
    signature TEXT NOT NULL,
    shares_json TEXT NOT NULL,
    at REAL NOT NULL,
    PRIMARY KEY (seq, issued_block)
);
CREATE TABLE IF NOT EXISTS watcher_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS watcher_gaps (
    block INTEGER PRIMARY KEY,
    reason TEXT NOT NULL,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    operator TEXT NOT NULL,
    command TEXT NOT NULL,
    args_json TEXT NOT NULL
);
"""

# Columns added after a table was first released: added to older databases on open.
ADDED_COLUMNS = {
    "rounds": {"published_at": "REAL", "published_block": "INTEGER"},
    "bundles": {"commit_hash": "TEXT", "url": "TEXT", "status": "TEXT", "reason": "TEXT",
                "attempts": "INTEGER NOT NULL DEFAULT 0", "first_attempt_at": "REAL", "last_error": "TEXT",
                "cipher_hash": "TEXT", "size_bytes": "INTEGER", "fetched_at": "REAL", "repo": "TEXT",
                "source": "TEXT"},
}


def _row(cur: sqlite3.Cursor, row: tuple) -> dict:
    return {d[0]: row[i] for i, d in enumerate(cur.description)}


class Db:
    def __init__(self, path: Path | str):
        self.path = Path(path) if str(path) != ":memory:" else path
        if isinstance(self.path, Path):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = _row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self._add_columns()
        self._seed_nullable()

    def _add_columns(self) -> None:
        for table, cols in ADDED_COLUMNS.items():
            have = {r["name"] for r in self.q(f"PRAGMA table_info({table})")}
            for name, decl in cols.items():
                if name not in have:
                    try:
                        self.x(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                    except sqlite3.OperationalError as e:  # another process added it first
                        if "duplicate column" not in str(e):
                            raise

    def _seed_nullable(self) -> None:
        """Databases made when the seed was created with the key have `seed_sha256 NOT NULL`: rebuild the table."""
        col = next((r for r in self.q("PRAGMA table_info(round_secrets)") if r["name"] == "seed_sha256"), None)
        if col is None or not col["notnull"]:
            return
        with self.tx():
            self.x("ALTER TABLE round_secrets RENAME TO round_secrets_old")
            self.conn.execute(SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS round_secrets"):].split(";")[0])
            cols = "round_id, enc_pubkey, signature, signer, seed_sha256, created_at, key_destroyed_at"
            self.x(f"INSERT INTO round_secrets({cols}) SELECT {cols} FROM round_secrets_old")
            self.x("DROP TABLE round_secrets_old")

    def close(self) -> None:
        self.conn.close()

    # -- transactions -----------------------------------------------------------
    def tx(self):
        return _Tx(self.conn)

    def q(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        return list(self.conn.execute(sql, tuple(params)).fetchall())

    def one(self, sql: str, params: Iterable[Any] = ()) -> Optional[dict]:
        return self.conn.execute(sql, tuple(params)).fetchone()

    def x(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, tuple(params))

    # -- watcher state ---------------------------------------------------------
    def get_state(self, key: str) -> Optional[str]:
        r = self.one("SELECT value FROM watcher_state WHERE key=?", (key,))
        return r["value"] if r else None

    def set_state(self, key: str, value: Any) -> None:
        self.x("INSERT INTO watcher_state(key, value) VALUES(?, ?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))

    def watched_to(self) -> int:
        v = self.get_state("cursor")
        return int(v) if v is not None else -1

    # -- watcher records -------------------------------------------------------
    def put_extrinsic(self, r: ExtrinsicRecord) -> None:
        self.x("INSERT OR REPLACE INTO extrinsics(block, xt_index, signer, module, function, success, dest, "
               "amount_rao) VALUES(?,?,?,?,?,?,?,?)",
               (r.block, r.xt_index, r.signer, r.module, r.function, int(r.success), r.dest, r.amount_rao))
        if r.qualifies:
            self.x("INSERT OR IGNORE INTO payments(block, xt_index, from_coldkey, amount, used_by) "
                   "VALUES(?,?,?,?,NULL)", (r.block, r.xt_index, r.signer, r.amount_rao))

    def get_extrinsic(self, block: int, xt_index: int) -> Optional[ExtrinsicRecord]:
        r = self.one("SELECT * FROM extrinsics WHERE block=? AND xt_index=?", (block, xt_index))
        if not r:
            return None
        return ExtrinsicRecord(block=r["block"], xt_index=r["xt_index"], signer=r["signer"], module=r["module"],
                               function=r["function"], success=bool(r["success"]), dest=r["dest"],
                               amount_rao=int(r["amount_rao"]))

    def put_chain_commitment(self, *, block: int, xt_index: int, hotkey: str, netuid: int,
                             payload: Optional[str], success: bool, owner_coldkey: Optional[str]) -> None:
        self.x("INSERT OR REPLACE INTO chain_commitments(block, xt_index, hotkey, netuid, payload, success, "
               "owner_coldkey) VALUES(?,?,?,?,?,?,?)",
               (block, xt_index, hotkey, netuid, payload, int(success), owner_coldkey))

    def window_commitments(self, netuid: int, start: int, end: int) -> list[dict]:
        """Every successful commitment with start <= block <= end, in chain order."""
        return self.q("SELECT * FROM chain_commitments WHERE netuid=? AND success=1 AND block BETWEEN ? AND ? "
                      "ORDER BY block, xt_index", (netuid, start, end))

    def add_gap(self, block: int, reason: str) -> None:
        self.x("INSERT OR REPLACE INTO watcher_gaps(block, reason, at) VALUES(?,?,?)", (block, reason, time.time()))

    # -- payments --------------------------------------------------------------
    def payment(self, block: int, xt_index: int) -> Optional[dict]:
        return self.one("SELECT * FROM payments WHERE block=? AND xt_index=?", (block, xt_index))

    def payments(self, *, coldkey: Optional[str] = None, unused: bool = False,
                 start: Optional[int] = None, end: Optional[int] = None, limit: int = 500) -> list[dict]:
        sql = "SELECT * FROM payments WHERE 1=1"
        p: list[Any] = []
        if coldkey:
            sql += " AND from_coldkey=?"
            p.append(coldkey)
        if unused:
            sql += " AND used_by IS NULL"
        if start is not None:
            sql += " AND block>=?"
            p.append(start)
        if end is not None:
            sql += " AND block<=?"
            p.append(end)
        sql += " ORDER BY block, xt_index LIMIT ?"
        p.append(limit)
        return self.q(sql, p)

    def claim_payment(self, block: int, xt_index: int, claimant: str) -> bool:
        """Atomically mark a payment used. True if this claimant now holds it."""
        cur = self.x("UPDATE payments SET used_by=? WHERE block=? AND xt_index=? AND used_by IS NULL",
                     (claimant, block, xt_index))
        if cur.rowcount == 1:
            return True
        r = self.payment(block, xt_index)
        return bool(r and r["used_by"] == claimant)

    def release_payment(self, block: int, xt_index: int, claimant: str) -> None:
        self.x("UPDATE payments SET used_by=NULL WHERE block=? AND xt_index=? AND used_by=?",
               (block, xt_index, claimant))

    # -- rounds -------------------------------------------------------------------
    def round(self, round_id: str) -> Optional[dict]:
        return self.one("SELECT * FROM rounds WHERE round_id=?", (round_id,))

    def rounds(self, limit: int = 100) -> list[dict]:
        return self.q("SELECT * FROM rounds ORDER BY seq DESC LIMIT ?", (limit,))

    def latest_round(self) -> Optional[dict]:
        return self.one("SELECT * FROM rounds ORDER BY seq DESC LIMIT 1")

    def current_round(self) -> Optional[dict]:
        """The newest round that is not closed or cancelled, else the newest round."""
        r = self.one("SELECT * FROM rounds WHERE phase NOT IN ('closed','cancelled') ORDER BY seq DESC LIMIT 1")
        return r or self.latest_round()

    def insert_round(self, row: dict) -> None:
        cols = ",".join(row)
        self.x(f"INSERT INTO rounds({cols}) VALUES({','.join('?' * len(row))})", list(row.values()))

    def update_round(self, round_id: str, **fields: Any) -> None:
        fields["updated_at"] = time.time()
        sets = ",".join(f"{k}=?" for k in fields)
        self.x(f"UPDATE rounds SET {sets} WHERE round_id=?", [*fields.values(), round_id])

    def log_transition(self, round_id: str, src: Optional[str], dst: str, block: Optional[int],
                       actor: str, detail: Optional[dict] = None) -> None:
        self.x("INSERT INTO round_transitions(round_id, from_phase, to_phase, block, actor, detail_json, at) "
               "VALUES(?,?,?,?,?,?,?)", (round_id, src, dst, block, actor,
                                         json.dumps(detail or {}, sort_keys=True), time.time()))

    def transitions(self, round_id: str) -> list[dict]:
        return self.q("SELECT * FROM round_transitions WHERE round_id=? ORDER BY id", (round_id,))

    # -- submissions -----------------------------------------------------------
    def upsert_commitment(self, row: dict) -> None:
        cols = list(row)
        updates = ",".join(f"{c}=excluded.{c}" for c in cols if c not in ("round_id", "hotkey"))
        self.x(f"INSERT INTO commitments({','.join(cols)}) VALUES({','.join('?' * len(cols))}) "
               f"ON CONFLICT(round_id, hotkey) DO UPDATE SET {updates}", list(row.values()))

    def commitment(self, round_id: str, hotkey: str) -> Optional[dict]:
        return self.one("SELECT * FROM commitments WHERE round_id=? AND hotkey=?", (round_id, hotkey))

    def commitments(self, round_id: str, status: Optional[str] = None) -> list[dict]:
        if status:
            return self.q("SELECT * FROM commitments WHERE round_id=? AND status=? ORDER BY block, xt_index",
                          (round_id, status))
        return self.q("SELECT * FROM commitments WHERE round_id=? ORDER BY block, xt_index", (round_id,))

    # -- evaluations -------------------------------------------------------------
    def upsert_evaluation(self, row: dict) -> None:
        cols = list(row)
        updates = ",".join(f"{c}=excluded.{c}" for c in cols if c not in ("round_id", "track", "hotkey"))
        self.x(f"INSERT INTO evaluations({','.join(cols)}) VALUES({','.join('?' * len(cols))}) "
               f"ON CONFLICT(round_id, track, hotkey) DO UPDATE SET {updates}", list(row.values()))

    def evaluations(self, round_id: str, *, hotkey: Optional[str] = None, track: Optional[str] = None) -> list[dict]:
        sql, p = "SELECT * FROM evaluations WHERE round_id=?", [round_id]
        if hotkey:
            sql += " AND hotkey=?"
            p.append(hotkey)
        if track:
            sql += " AND track=?"
            p.append(track)
        return self.q(sql + " ORDER BY track, hotkey", p)

    # -- bundles (bundle rounds) -------------------------------------------------
    def bundle(self, round_id: str, hotkey: str) -> Optional[dict]:
        return self.one("SELECT * FROM bundles WHERE round_id=? AND hotkey=?", (round_id, hotkey))

    def bundles(self, round_id: str) -> list[dict]:
        return self.q("SELECT * FROM bundles WHERE round_id=? ORDER BY hotkey", (round_id,))

    def upsert_bundle(self, row: dict) -> None:
        cols = list(row)
        updates = ",".join(f"{c}=excluded.{c}" for c in cols if c not in ("round_id", "hotkey"))
        self.x(f"INSERT INTO bundles({','.join(cols)}) VALUES({','.join('?' * len(cols))}) "
               f"ON CONFLICT(round_id, hotkey) DO UPDATE SET {updates}", list(row.values()))

    # -- round secrets / fingerprints --------------------------------
    def put_round_secrets(self, row: dict) -> None:
        cols = list(row)
        self.x(f"INSERT INTO round_secrets({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
               list(row.values()))

    def round_secrets(self, round_id: str) -> Optional[dict]:
        return self.one("SELECT * FROM round_secrets WHERE round_id=?", (round_id,))

    def put_fingerprint(self, row: dict) -> None:
        self.x("INSERT OR REPLACE INTO fingerprints(round_id, track, hotkey, fingerprint, sketch_path) "
               "VALUES(?,?,?,?,?)",
               (row["round_id"], row["track"], row["hotkey"], row["fingerprint"], row["sketch_path"]))

    def prior_fingerprints(self, track: str, before_round: str) -> list[dict]:
        """Accepted models of this track from earlier rounds that were scored (cancelled rounds do not count)."""
        return self.q("SELECT f.* FROM fingerprints f JOIN rounds r ON r.round_id=f.round_id "
                      "WHERE f.track=? AND f.round_id<>? AND r.phase IN ('scored','closed') "
                      "ORDER BY r.seq, f.hotkey", (track, before_round))

    # -- champions / policy ---------------------------------------------------
    def champions(self) -> dict[str, Champion]:
        out = {}
        for r in self.q("SELECT * FROM champions"):
            out[r["track"]] = Champion(track=r["track"], hotkey=r["hotkey"], final=r["final"],
                                       commit_block=r["commit_block"], commit_xt=r["commit_xt"],
                                       round_id=r["round_id"], won_round_seq=r["won_round_seq"],
                                       ci_low=r["ci_low"], ci_high=r["ci_high"])
        return out

    def set_champion(self, track: str, champ: Optional[Champion]) -> None:
        if champ is None:
            self.x("DELETE FROM champions WHERE track=?", (track,))
            return
        self.x("INSERT OR REPLACE INTO champions(track, hotkey, final, ci_low, ci_high, commit_block, commit_xt, "
               "round_id, won_round_seq) VALUES(?,?,?,?,?,?,?,?,?)",
               (track, champ.hotkey, champ.final, champ.ci_low, champ.ci_high, champ.commit_block,
                champ.commit_xt, champ.round_id, champ.won_round_seq))

    def put_policy_vector(self, round_id: str, round_seq: int, shares: dict, decisions: list, block: Optional[int]) -> None:
        self.x("INSERT OR REPLACE INTO policy_vectors(round_id, round_seq, shares_json, decisions_json, "
               "created_block, at) VALUES(?,?,?,?,?,?)",
               (round_id, round_seq, json.dumps(shares, sort_keys=True), json.dumps(decisions, sort_keys=True),
                block, time.time()))

    def policy_vector(self, round_id: Optional[str] = None) -> Optional[dict]:
        if round_id:
            return self.one("SELECT * FROM policy_vectors WHERE round_id=?", (round_id,))
        return self.one("SELECT * FROM policy_vectors ORDER BY round_seq DESC LIMIT 1")

    # -- weights -----------------------------------------------------------------
    def add_weights_set(self, *, block: Optional[int], vector: dict, tx_hash: Optional[str], ok: bool,
                        error_code: Optional[str], seq: Optional[int]) -> None:
        self.x("INSERT INTO weights_set(block, vector_json, tx_hash, ok, error_code, seq, at) VALUES(?,?,?,?,?,?,?)",
               (block, json.dumps({str(k): v for k, v in vector.items()}, sort_keys=True), tx_hash, int(ok),
                error_code, seq, time.time()))

    def last_weights_set(self, *, ok_only: bool = True) -> Optional[dict]:
        sql = "SELECT * FROM weights_set" + (" WHERE ok=1" if ok_only else "") + " ORDER BY id DESC LIMIT 1"
        return self.one(sql)

    def add_published(self, *, seq: int, round_id: Optional[str], issued_block: int, valid_until_block: int,
                      body: bytes, signature_hex: str, shares: dict) -> None:
        self.x("INSERT OR REPLACE INTO weights_published(seq, round_id, issued_block, valid_until_block, "
               "vector_json, signature, shares_json, at) VALUES(?,?,?,?,?,?,?,?)",
               (seq, round_id, issued_block, valid_until_block, body, signature_hex,
                json.dumps(shares, sort_keys=True), time.time()))

    def latest_published(self) -> Optional[dict]:
        return self.one("SELECT * FROM weights_published ORDER BY seq DESC, issued_block DESC LIMIT 1")

    # -- audit -----------------------------------------------------------------------
    def audit(self, operator: str, command: str, args: dict) -> None:
        self.x("INSERT INTO audit_log(at, operator, command, args_json) VALUES(?,?,?,?)",
               (time.time(), operator, command, json.dumps(args, sort_keys=True, default=str)))


class _Tx:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.execute("COMMIT")
        else:
            self.conn.execute("ROLLBACK")
        return False
