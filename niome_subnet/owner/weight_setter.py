"""Weight-setter (doc §5, §7, §8.1).

- The current policy vector is the latest scored round's hotkey shares; before
  any round is scored it is 100 % burn (the owner hotkey).
- `publish` signs and stores the vector document. `seq` goes up whenever the
  shares or the round change; otherwise the same vector is re-issued with a
  fresh `issued_block` every `reissue_blocks` (default: tempo), so copiers can
  tell "unchanged" from "owner down".
- `set_on_chain` resolves hotkey -> UID on the current metagraph (unregistered
  -> burn UID) and calls SetWeights from the owner hotkey, at most once per
  `set_interval_blocks` (default max(tempo, weights_rate_limit + 1)), and
  handles RATE_LIMITED by waiting for the next tick.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

from ..config import Config
from ..core.chain import Chain, MetagraphView, WalletRef
from ..core.weights import build_doc, to_uids
from ..errors import ChainFailure, ConfigError, NotReady, Rejected
from .db import Db

log = logging.getLogger(__name__)


class WeightSetter:
    def __init__(self, db: Db, chain: Chain, cfg: Config, wallet: WalletRef):
        self.db = db
        self.chain = chain
        self.cfg = cfg
        self.wallet = wallet
        self.netuid = cfg.netuid
        self._checked = False

    def check_wallet(self) -> str:
        _, hotkey = self.chain.wallet_addresses(self.wallet)
        if hotkey != self.cfg.owner_hotkey:
            raise ConfigError("WALLET_MISMATCH",
                              f"wallet hotkey {hotkey} is not the configured owner_hotkey {self.cfg.owner_hotkey}",
                              hint="run the weight-setter with the owner's wallet (-w/-H)")
        self._checked = True
        return hotkey

    # ------------------------------------------------------------------ vector
    def current(self, round_id: Optional[str] = None) -> tuple[Optional[str], dict[str, float]]:
        pv = self.db.policy_vector(round_id)
        if round_id and pv is None:
            raise NotReady("NOT_SCORED", f"round {round_id} has no policy vector yet",
                           hint=f"niome owner score {round_id}")
        if pv is None:
            return None, {self.cfg.owner_hotkey: 1.0}
        latest = self.db.policy_vector()
        if round_id and latest and latest["round_id"] != round_id:
            raise Rejected("NOT_LATEST", f"{round_id} is not the latest scored round ({latest['round_id']})")
        return pv["round_id"], json.loads(pv["shares_json"])

    async def _mg(self) -> MetagraphView:
        mg = await self.chain.metagraph(self.netuid)
        if mg is None:
            raise ChainFailure("SUBNET_NOT_EXISTS", f"subnet {self.netuid} not found")
        if mg.owner_hotkey and mg.owner_hotkey != self.cfg.owner_hotkey:
            raise ConfigError("OWNER_MISMATCH",
                              f"chain owner hotkey {mg.owner_hotkey} != configured {self.cfg.owner_hotkey}")
        return mg

    async def _interval(self, key: str) -> tuple[int, int, int]:
        hp = await self.chain.hyperparams(self.netuid)
        set_iv = self.cfg.get("weights.set_interval_blocks")
        set_iv = int(set_iv) if set_iv else max(hp.tempo, hp.weights_rate_limit + 1)
        re_iv = self.cfg.get("weights.reissue_blocks")
        re_iv = int(re_iv) if re_iv else max(hp.tempo, 1)
        return set_iv, re_iv, hp.weights_rate_limit

    async def publish(self, *, force: bool = False) -> dict:
        if not self._checked:
            self.check_wallet()
        block = await self.chain.block()
        mg = await self._mg()
        _, reissue, _ = await self._interval("reissue")
        round_id, shares = self.current()
        last = self.db.latest_published()
        changed = (last is None or json.loads(last["shares_json"]) != shares or last["round_id"] != round_id)
        seq = 1 if last is None else (last["seq"] + 1 if changed else last["seq"])
        due = changed or force or (block - int(last["issued_block"]) >= reissue)
        if not due:
            return {"published": False, "seq": seq, "issued_block": last["issued_block"],
                    "next_reissue_block": int(last["issued_block"]) + reissue}
        doc = build_doc(netuid=self.netuid, mechid=self.cfg.mechid, seq=seq, round_id=round_id,
                        issued_block=block, valid_for_blocks=int(self.cfg.get("weights.valid_for_blocks")),
                        version_key=self.cfg.version_key, hotkey_shares=shares, mg=mg)
        body = doc.encode()
        sig = self.chain.sign(self.wallet, body)
        if not self.chain.verify(self.cfg.owner_hotkey, body, sig):
            raise ConfigError("SIGNATURE_MISMATCH", "the vector signature does not verify against owner_hotkey")
        self.db.add_published(seq=seq, round_id=round_id, issued_block=block,
                              valid_until_block=doc.valid_until_block, body=body,
                              signature_hex="0x" + sig.hex(), shares=shares)
        log.info("published weight vector seq=%d round=%s issued_block=%d", seq, round_id, block)
        return {"published": True, "seq": seq, "round_id": round_id, "issued_block": block,
                "valid_until_block": doc.valid_until_block, "changed": changed, "weights": doc.weights}

    def _burn_uid(self, mg: MetagraphView) -> Optional[int]:
        b = self.cfg.get("weights.burn_uid")
        return int(b) if b is not None else mg.owner_uid

    def _to_uids(self, shares: dict[str, float], mg: MetagraphView) -> dict[int, float]:
        """weights.force_uids overrides the computed vector; weights.burn_uid overrides the burn UID."""
        force = self.cfg.get("weights.force_uids")
        if force:
            out = {int(k): float(v) for k, v in force.items() if float(v) > 0}
            missing = [u for u in out if mg.by_uid(u) is None]
            if missing:
                raise ConfigError("FORCE_UID_UNKNOWN", f"weights.force_uids has UIDs not on the subnet: {missing}")
            return out
        return to_uids(shares, mg, burn_uid=self._burn_uid(mg))

    # ------------------------------------------------------------------ on chain
    async def plan(self, round_id: Optional[str] = None) -> dict:
        if not self._checked:
            self.check_wallet()
        mg = await self._mg()
        rid, shares = self.current(round_id)
        uids = self._to_uids(shares, mg)
        p = await self.chain.plan_set_weights(self.wallet, self.netuid, uids, mechid=self.cfg.mechid,
                                              version_key=self.cfg.version_key)
        return {"round_id": rid, "shares": shares, "uids": {str(k): v for k, v in sorted(uids.items())},
                "burn_uid": self._burn_uid(mg), "plan": p.to_dict(), "_plan": p}

    async def set_on_chain(self, *, force: bool = False, round_id: Optional[str] = None) -> dict:
        if not self._checked:
            self.check_wallet()
        block = await self.chain.block()
        mg = await self._mg()
        set_iv, _, rate_limit = await self._interval("set")
        rid, shares = self.current(round_id)
        uids = self._to_uids(shares, mg)
        _, hotkey = self.chain.wallet_addresses(self.wallet)
        me = mg.by_hotkey(hotkey)
        if me is None:
            raise Rejected("NOT_REGISTERED", f"owner hotkey {hotkey} is not registered on netuid {self.netuid}")
        # last_update == 0: this hotkey never set weights, so neither limit applies.
        since = block - int(me.last_update) if me.last_update else max(rate_limit, set_iv) + 1
        last = self.db.last_weights_set()
        last_vec = json.loads(last["vector_json"]) if last else None
        changed = last_vec != {str(k): v for k, v in uids.items()}
        if since <= rate_limit:
            return {"set": False, "reason": "rate_limited", "blocks_since_last_update": since,
                    "retry_after_block": int(me.last_update) + rate_limit + 1}
        if not force and not changed and since < set_iv:
            return {"set": False, "reason": "not_due", "blocks_since_last_update": since,
                    "next_block": int(me.last_update) + set_iv}
        res = await self.chain.set_weights(self.wallet, self.netuid, uids, mechid=self.cfg.mechid,
                                           version_key=self.cfg.version_key)
        pub = self.db.latest_published()
        self.db.add_weights_set(block=res.block, vector={str(k): v for k, v in uids.items()}, tx_hash=res.ref,
                                ok=res.ok, error_code=res.error_code, seq=pub["seq"] if pub else None)
        if res.ok:
            log.info("set weights on chain at %s: %s", res.ref, uids)
        elif res.error_code == "RATE_LIMITED":
            log.info("set weights rate limited; retrying next tick")
        else:
            log.warning("set weights failed: %s %s", res.error_code, res.message)
        return {"set": res.ok, "round_id": rid, "uids": {str(k): v for k, v in sorted(uids.items())},
                "tx": res.to_dict()}

    async def tick(self) -> dict:
        out = {"publish": await self.publish()}
        out["chain"] = await self.set_on_chain()
        return out

    async def run(self, stop: asyncio.Event, poll_seconds: float = 2.0) -> None:
        self.check_wallet()
        while not stop.is_set():
            try:
                await self.tick()
            except (ConfigError, Rejected) as e:
                log.error("weight-setter: %s", e.message)
            except Exception as e:  # noqa: BLE001  (keep the daemon alive)
                log.warning("weight-setter tick failed: %s", e)
            try:
                await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
            except asyncio.TimeoutError:
                pass
