"""Chain watcher (doc §5): follows finalized blocks from a stored cursor.

For every finalized block it records
- each signed extrinsic that touches the fee target (`core.payments.classify`),
  and the qualifying ones as `payments`;
- each `Commitments.set_commitment` on our netuid: hotkey, block, payload and the
  coldkey that owned the hotkey at that block.

The chain keeps only the latest commitment per hotkey, and the node prunes
state after ~256 blocks, so these tables are the only commit and payment
history. A block whose state is already pruned is recorded in `watcher_gaps`.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from ..core.chain import Chain, StateUnavailable, decode_commitment_fields
from ..core.payments import classify
from .db import Db

log = logging.getLogger(__name__)


class Watcher:
    def __init__(self, db: Db, chain: Chain, *, netuid: int, target: str,
                 start_block: Optional[int] = None, max_blocks_per_tick: int = 500):
        self.db = db
        self.chain = chain
        self.netuid = netuid
        self.target = target
        self.start_block = start_block
        self.max_blocks_per_tick = max_blocks_per_tick
        self._owner_gaps: list[int] = []  # blocks whose commit-time owner could not be read

    async def _init_cursor(self) -> int:
        cur = self.db.watched_to()
        if cur >= 0:
            return cur
        start = self.start_block
        if start is None:
            start = await self.chain.finalized_block()
        cur = max(int(start) - 1, 0)
        self.db.set_state("cursor", cur)
        self.db.set_state("start_block", cur + 1)
        log.info("watcher starts at block %d", cur + 1)
        return cur

    async def tick(self) -> dict:
        """Process finalized blocks after the cursor. Returns a summary."""
        cur = await self._init_cursor()
        fin = await self.chain.finalized_block()
        end = min(fin, cur + self.max_blocks_per_tick)
        stats = {"from": cur + 1, "to": cur, "finalized": fin, "payments": 0, "commitments": 0, "gaps": 0}
        for b in range(cur + 1, end + 1):
            n_pay, n_com, gap = await self._process(b)
            stats["to"] = b
            stats["payments"] += n_pay
            stats["commitments"] += n_com
            stats["gaps"] += int(gap)
        return stats

    async def _process(self, block: int) -> tuple[int, int, bool]:
        try:
            exts = await self.chain.block_extrinsics(block)
        except StateUnavailable as e:
            log.error("watcher fell behind pruning at block %d: %s", block, e.message)
            with self.db.tx():
                self.db.add_gap(block, e.message)
                self.db.set_state("cursor", block)
            return 0, 0, True

        records = []
        commits = []
        for x in exts:
            rec = classify(block, x, self.target)
            if rec is not None:
                records.append(rec)
            if (x.signer and x.module == "Commitments" and x.function == "set_commitment"
                    and _int(x.args.get("netuid")) == self.netuid):
                payload = decode_commitment_fields(x.args.get("info"))
                owner = await self._owner_at(x.signer, block)
                commits.append((x, payload, owner))

        with self.db.tx():
            for rec in records:
                self.db.put_extrinsic(rec)
            for x, payload, owner in commits:
                self.db.put_chain_commitment(block=block, xt_index=x.index, hotkey=x.signer, netuid=self.netuid,
                                             payload=payload, success=x.success, owner_coldkey=owner)
            for b in self._owner_gaps:
                self.db.add_gap(b, "hotkey owner at the commit block pruned; recorded no owner")
            self._owner_gaps.clear()
            self.db.set_state("cursor", block)
        n_pay = sum(1 for r in records if r.qualifies)
        if records or commits:
            log.info("block %d: %d target extrinsics (%d payments), %d commitments",
                     block, len(records), n_pay, len(commits))
        return n_pay, len(commits), False

    async def _owner_at(self, hotkey: str, block: int) -> Optional[str]:
        try:
            return await self.chain.hotkey_owner(hotkey, block=block)
        except StateUnavailable:
            # Do not guess (the current owner may differ): record no owner and note the gap. The
            # verifier then needs the owner at the pay block, or rejects with PAYMENT_OWNER_UNKNOWN.
            log.warning("owner of %s at block %d pruned; recording no owner", hotkey, block)
            self._owner_gaps.append(block)
            return None

    async def run(self, stop: asyncio.Event, poll_seconds: float = 1.0) -> None:
        while not stop.is_set():
            try:
                s = await self.tick()
                caught_up = s["to"] >= s["finalized"]
            except Exception as e:  # noqa: BLE001  (keep the daemon alive; log and retry)
                log.warning("watcher tick failed: %s", e)
                caught_up = True
            if caught_up:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
                except asyncio.TimeoutError:
                    pass


def _int(v) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None
