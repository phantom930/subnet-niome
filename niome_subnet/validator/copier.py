"""Validator weight copier (doc §8.2). Never reads the owner's row from chain.

One pass:
1. GET /v1/weights/latest from the owner API.
2. Verify the signature over the exact bytes against the configured owner
   hotkey, which must equal the metagraph's owner hotkey. Reject a wrong
   netuid/mechid, a lower seq than the last accepted one, or a bad schema.
3. Freshness: block - issued_block <= max_staleness and block <= valid_until_block.
   On any failure re-set the last good vector; burn only if none was ever accepted.
4. Map hotkeys to UIDs on the current metagraph (unregistered -> burn UID).
5. SetWeights (with the vector's version_key), at most once per interval and
   never inside the chain's weights rate limit.

The last accepted vector lives in <home>/validator/<netuid>/<hotkey>.json.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from ..api_client import OwnerApi
from ..config import Config
from ..core.chain import Chain, MetagraphView, WalletRef
from ..core.weights import VectorDoc, VectorError, normalize, parse_doc, to_uids
from ..errors import ChainFailure, ConfigError, NiomeError, Rejected

log = logging.getLogger(__name__)

# Reasons a fetched vector is not accepted.
MISSING_SIGNATURE = "MISSING_SIGNATURE"
BAD_SIGNATURE = "BAD_SIGNATURE"
OWNER_MISMATCH = "OWNER_MISMATCH"
BAD_SCHEMA = "BAD_SCHEMA"
WRONG_NETUID = "WRONG_NETUID"
SEQ_REGRESSED = "SEQ_REGRESSED"
STALE = "STALE"
EXPIRED = "EXPIRED"
API_UNREACHABLE = "API_UNREACHABLE"

DIFF_TOLERANCE = 2.0 / 65535


@dataclass
class CopierState:
    last_seq: Optional[int] = None
    last_issued_block: Optional[int] = None
    last_valid_until_block: Optional[int] = None
    last_doc: Optional[str] = None  # exact bytes as UTF-8 text
    last_signature: Optional[str] = None
    last_set_block: Optional[int] = None
    last_set_weights: dict = field(default_factory=dict)
    last_set_source: Optional[str] = None
    last_error: Optional[str] = None

    @classmethod
    def load(cls, path: Path) -> "CopierState":
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            log.warning("copier state %s unreadable; starting fresh", path)
            return cls()
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-")
        with os.fdopen(fd, "w") as f:
            json.dump(asdict(self), f, indent=2, sort_keys=True)
        os.replace(tmp, path)

    def last_good(self) -> Optional[VectorDoc]:
        if not self.last_doc:
            return None
        try:
            return parse_doc(self.last_doc.encode())
        except VectorError:
            return None


class VectorRejected(NiomeError):
    def __init__(self, code: str, message: str):
        super().__init__(code, message, exit_code=4)


class Copier:
    def __init__(self, chain: Chain, cfg: Config, wallet: WalletRef, api: Optional[OwnerApi] = None):
        self.chain = chain
        self.cfg = cfg
        self.wallet = wallet
        self.api = api or OwnerApi(cfg.api_url)
        self.netuid = cfg.netuid
        _, self.hotkey = chain.wallet_addresses(wallet)
        self.state_path = cfg.home / "validator" / str(self.netuid) / f"{self.hotkey}.json"
        self.state = CopierState.load(self.state_path)

    # ------------------------------------------------------------------ fetch
    async def _mg(self) -> MetagraphView:
        mg = await self.chain.metagraph(self.netuid)
        if mg is None:
            raise ChainFailure("SUBNET_NOT_EXISTS", f"subnet {self.netuid} not found")
        return mg

    async def fetch(self, *, mg: Optional[MetagraphView] = None, block: Optional[int] = None) -> tuple[VectorDoc, bytes, str]:
        """Fetch and verify the vector. Raises VectorRejected / ChainFailure."""
        mg = mg or await self._mg()
        block = block if block is not None else await self.chain.block()
        owner = self.cfg.owner_hotkey
        if mg.owner_hotkey != owner:
            raise VectorRejected(OWNER_MISMATCH,
                                 f"configured owner hotkey {owner} is not the subnet owner ({mg.owner_hotkey})")
        try:
            raw, sig_hex, _signer = await self.api.weights_latest()
        except ChainFailure as e:
            raise VectorRejected(API_UNREACHABLE, e.message) from e
        if not sig_hex:
            raise VectorRejected(MISSING_SIGNATURE, "response has no X-Niome-Signature header")
        try:
            sig = bytes.fromhex(sig_hex.removeprefix("0x"))
        except ValueError:
            raise VectorRejected(BAD_SIGNATURE, "signature is not hex") from None
        if not self.chain.verify(owner, raw, sig):
            raise VectorRejected(BAD_SIGNATURE, "signature does not verify against the owner hotkey")
        try:
            doc = parse_doc(raw)
        except VectorError as e:
            raise VectorRejected(BAD_SCHEMA, str(e)) from None
        if doc.netuid != self.netuid or doc.mechid != self.cfg.mechid:
            raise VectorRejected(WRONG_NETUID, f"vector is for netuid {doc.netuid}/mech {doc.mechid}")
        st = self.state
        if st.last_seq is not None:
            if doc.seq < st.last_seq:
                raise VectorRejected(SEQ_REGRESSED, f"seq {doc.seq} < last accepted {st.last_seq}")
            if doc.seq == st.last_seq and st.last_issued_block is not None and doc.issued_block < st.last_issued_block:
                raise VectorRejected(SEQ_REGRESSED, "older re-issue of the last accepted vector")
        max_stale = int(self.cfg.get("validator.max_staleness_blocks"))
        if block > doc.valid_until_block:
            raise VectorRejected(EXPIRED, f"block {block} is past valid_until_block {doc.valid_until_block}")
        if block - doc.issued_block > max_stale:
            raise VectorRejected(STALE, f"issued {block - doc.issued_block} blocks ago (max {max_stale})")
        return doc, raw, sig_hex

    def _accept(self, doc: VectorDoc, raw: bytes, sig_hex: str) -> None:
        st = self.state
        st.last_seq, st.last_issued_block = doc.seq, doc.issued_block
        st.last_valid_until_block = doc.valid_until_block
        st.last_doc, st.last_signature = raw.decode("utf-8"), sig_hex
        st.last_error = None

    async def choose(self, *, mg: MetagraphView, block: int, accept: bool = True) -> dict:
        """Pick the vector to set: fresh API vector, else last good, else burn.

        With accept=False (dry runs) the local state is left untouched."""
        burn_uid = mg.owner_uid
        if burn_uid is None:
            raise ChainFailure("OWNER_NOT_REGISTERED", "owner hotkey has no UID on this subnet")
        try:
            doc, raw, sig = await self.fetch(mg=mg, block=block)
            if accept:
                self._accept(doc, raw, sig)
            source, reason = "api", None
        except VectorRejected as e:
            log.warning("vector not accepted: %s %s", e.code, e.message)
            if accept:
                self.state.last_error = f"{e.code}: {e.message}"
            reason = {"code": e.code, "message": e.message}
            doc = self.state.last_good()
            if doc is not None:  # doc §8.2.3: re-set the last good vector, however old
                source = "last_good"
            else:
                doc, source = None, "burn"
        if doc is None:
            return {"source": source, "reason": reason, "seq": None, "version_key": self.cfg.version_key,
                    "weights": {burn_uid: 1.0}, "shares": {mg.owner_hotkey: 1.0}}
        return {"source": source, "reason": reason, "seq": doc.seq, "issued_block": doc.issued_block,
                "version_key": doc.version_key, "weights": to_uids(doc.shares(), mg, burn_uid=burn_uid),
                "shares": doc.shares()}

    # ------------------------------------------------------------------ set
    async def once(self, *, dry_run: bool = False, force: bool = False, confirm=None) -> dict:
        block = await self.chain.block()
        mg = await self._mg()
        me = mg.by_hotkey(self.hotkey)
        if me is None:
            raise Rejected("NOT_REGISTERED", f"validator hotkey {self.hotkey} is not registered on {self.netuid}")
        choice = await self.choose(mg=mg, block=block, accept=not dry_run)
        weights = choice["weights"]
        out = {"block": block, "uid": me.uid, **{k: v for k, v in choice.items() if k != "weights"},
               "weights": {str(k): v for k, v in sorted(weights.items())}}
        hp = await self.chain.hyperparams(self.netuid)
        iv = self.cfg.get("validator.set_interval_blocks")
        interval = int(iv) if iv else max(hp.tempo, hp.weights_rate_limit + 1)
        # last_update == 0 means this hotkey never set weights: no rate limit applies.
        since = block - int(me.last_update) if me.last_update else hp.weights_rate_limit + interval + 1
        same = {str(k): v for k, v in weights.items()} == self.state.last_set_weights
        if not dry_run:
            self.state.save(self.state_path)
        if since <= hp.weights_rate_limit and not dry_run:
            out.update(set=False, skipped="rate_limited", retry_after_block=int(me.last_update) + hp.weights_rate_limit + 1)
            return out
        if same and since < interval and not force and not dry_run:
            out.update(set=False, skipped="not_due", next_block=int(me.last_update) + interval)
            return out
        if dry_run or confirm is not None:
            plan = await self.chain.plan_set_weights(self.wallet, self.netuid, weights, mechid=self.cfg.mechid,
                                                     version_key=int(choice["version_key"]))
            out["plan"] = plan.to_dict()
            if dry_run:
                out.update(set=False, dry_run=True)
                return out
            confirm("set weights", plan, {"netuid": self.netuid, "source": choice["source"],
                                          "seq": choice.get("seq"), "weights": out["weights"]})
        res = await self.chain.set_weights(self.wallet, self.netuid, weights, mechid=self.cfg.mechid,
                                           version_key=int(choice["version_key"]))
        out["tx"] = res.to_dict()
        out["set"] = res.ok
        if res.ok:
            self.state.last_set_block = res.block or block
            self.state.last_set_weights = {str(k): v for k, v in weights.items()}
            self.state.last_set_source = choice["source"]
            self.state.save(self.state_path)
        return out

    async def run(self, stop: asyncio.Event) -> None:
        poll = float(self.cfg.get("validator.poll_seconds") or 2.0)
        while not stop.is_set():
            try:
                r = await self.once()
                if r.get("set"):
                    log.info("set weights from %s (seq %s): %s", r["source"], r.get("seq"), r["weights"])
                elif r.get("tx"):
                    log.warning("set weights failed: %s", r["tx"])
            except (ConfigError, Rejected) as e:
                log.error("copier: %s", e.message)
            except Exception as e:  # noqa: BLE001  (keep the daemon alive)
                log.warning("copier pass failed: %s", e)
            try:
                await asyncio.wait_for(stop.wait(), timeout=poll)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------------ status / diff
    async def status(self) -> dict:
        block = await self.chain.block()
        mg = await self._mg()
        me = mg.by_hotkey(self.hotkey)
        out: dict = {"block": block, "hotkey": self.hotkey, "uid": me.uid if me else None,
                     "owner_hotkey_ok": mg.owner_hotkey == self.cfg.owner_hotkey,
                     "last_update": me.last_update if me else None,
                     "blocks_since_last_update": (block - me.last_update) if me else None}
        try:
            doc, _, _ = await self.fetch(mg=mg, block=block)
            out["api"] = {"reachable": True, "valid": True, "seq": doc.seq, "issued_block": doc.issued_block,
                          "staleness_blocks": block - doc.issued_block}
        except VectorRejected as e:
            out["api"] = {"reachable": e.code != API_UNREACHABLE, "valid": False, "reason": e.code,
                          "message": e.message}
        st = self.state
        out["last_accepted"] = {"seq": st.last_seq, "issued_block": st.last_issued_block,
                                "valid_until_block": st.last_valid_until_block,
                                "staleness_blocks": (block - st.last_issued_block) if st.last_issued_block else None}
        out["last_set"] = {"block": st.last_set_block, "source": st.last_set_source, "weights": st.last_set_weights}
        return out

    async def fetch_view(self) -> dict:
        block = await self.chain.block()
        mg = await self._mg()
        doc, _, sig = await self.fetch(mg=mg, block=block)
        return {"block": block, "valid": True, "signature": sig, "vector": doc.to_json(),
                "uids": {str(k): v for k, v in sorted(to_uids(doc.shares(), mg).items())}}

    async def diff(self) -> dict:
        block = await self.chain.block()
        mg = await self._mg()
        me = mg.by_hotkey(self.hotkey)
        if me is None:
            raise Rejected("NOT_REGISTERED", f"validator hotkey {self.hotkey} is not registered")
        doc, _, _ = await self.fetch(mg=mg, block=block)
        want = normalize(to_uids(doc.shares(), mg))
        have = normalize(await self.chain.weights_row(self.netuid, me.uid, self.cfg.mechid))
        entries = []
        for uid in sorted(set(want) | set(have)):
            w, h = want.get(uid, 0.0), have.get(uid, 0.0)
            if abs(w - h) > DIFF_TOLERANCE:
                entries.append({"uid": uid, "api": w, "chain": h, "delta": h - w})
        hp = await self.chain.hyperparams(self.netuid)
        return {"block": block, "uid": me.uid, "seq": doc.seq, "same": not entries and bool(have),
                "chain_row_empty": not have, "commit_reveal": hp.commit_reveal,
                "api": {str(k): v for k, v in sorted(want.items())},
                "chain": {str(k): v for k, v in sorted(have.items())}, "differences": entries}
