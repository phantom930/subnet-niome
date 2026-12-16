"""In-memory chain implementing `niome_subnet.core.chain.Chain` for tests.

Blocks, balances, extrinsics with events, hotkey ownership history,
commitments (latest per hotkey, like the real pallet), weights with the rate
limit and an optional commit-reveal delay, and fake signatures. Every write
lands in a new block. Hooks let tests fail or "crash" a write after it landed.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Optional

from niome_subnet.core.chain import (
    Event,
    Extrinsic,
    Hyperparams,
    MetagraphView,
    Neuron,
    PlanView,
    StateUnavailable,
    TxResult,
    WalletRef,
)

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
TX_FEE = 100_000
ED = 500


def fake_ss58(seed: str) -> str:
    h = hashlib.sha256(seed.encode()).digest() * 2
    return "5" + "".join(B58[b % 58] for b in h[:47])


class Crash(RuntimeError):
    """Raised by a hook after a write has landed, to simulate a client crash."""


@dataclass
class Subnet:
    netuid: int
    owner_hotkey: str
    owner_coldkey: str
    tempo: int = 10
    rate_limit: int = 100
    version_key: int = 0
    commit_reveal: bool = False
    reveal_delay: int = 10
    neurons: list[Neuron] = field(default_factory=list)
    weights: dict[int, dict[int, float]] = field(default_factory=dict)
    pending: list[tuple[int, int, dict[int, float]]] = field(default_factory=list)  # (reveal_block, uid, row)


class FakeChain:
    def __init__(self, *, finality_lag: int = 0, prune_depth: Optional[int] = None):
        self.head = 1
        self.finality_lag = finality_lag
        self.prune_depth = prune_depth
        self.balances: dict[str, int] = {}
        self.blocks: dict[int, list[Extrinsic]] = {1: []}
        self.wallets: dict[tuple[str, str], tuple[str, str]] = {}
        self.owner_history: dict[str, list[tuple[int, str]]] = {}
        self.subnets: dict[int, Subnet] = {}
        self.commit_store: dict[tuple[int, str], tuple[int, str]] = {}
        self.fail_next: dict[str, tuple[str, str]] = {}  # op -> (error_code, message)
        self.crash_after: set[str] = set()
        self.calls: list[tuple[str, tuple]] = []
        self.closed = 0

    # ------------------------------------------------------------- test setup
    def wallet(self, name: str, hotkey: str = "default", path: str = "/fake") -> WalletRef:
        ref = WalletRef(name, hotkey, path)
        self._addr(ref)
        return ref

    def _addr(self, ref: WalletRef) -> tuple[str, str]:
        key = (ref.name, ref.hotkey)
        if key not in self.wallets:
            ck = fake_ss58(f"cold:{ref.name}")
            hk = fake_ss58(f"hot:{ref.name}:{ref.hotkey}")
            self.wallets[key] = (ck, hk)
            self.owner_history.setdefault(hk, []).append((self.head, ck))
        return self.wallets[key]

    def fund(self, ss58: str, rao: int) -> None:
        self.balances[ss58] = self.balances.get(ss58, 0) + rao

    def create_subnet(self, netuid: int, owner: WalletRef, **kw) -> Subnet:
        ck, hk = self._addr(owner)
        sn = Subnet(netuid=netuid, owner_hotkey=hk, owner_coldkey=ck, **kw)
        sn.neurons.append(Neuron(uid=0, hotkey=hk, coldkey=ck, validator_permit=True, last_update=0))
        self.subnets[netuid] = sn
        return sn

    def register(self, netuid: int, ref: WalletRef, *, permit: bool = False) -> int:
        ck, hk = self._addr(ref)
        sn = self.subnets[netuid]
        n = Neuron(uid=len(sn.neurons), hotkey=hk, coldkey=ck, validator_permit=permit, last_update=0)
        sn.neurons.append(n)
        return n.uid

    def deregister(self, netuid: int, hotkey: str) -> None:
        sn = self.subnets[netuid]
        sn.neurons = [n for n in sn.neurons if n.hotkey != hotkey]

    def set_owner(self, hotkey: str, coldkey: str) -> None:
        self.owner_history.setdefault(hotkey, []).append((self.head + 1, coldkey))

    def advance(self, n: int = 1) -> int:
        for _ in range(n):
            self.head += 1
            self.blocks[self.head] = []
            self._reveal()
        return self.head

    def _reveal(self) -> None:
        for sn in self.subnets.values():
            keep = []
            for reveal_block, uid, row in sn.pending:
                if self.head >= reveal_block:
                    sn.weights[uid] = row
                else:
                    keep.append((reveal_block, uid, row))
            sn.pending = keep

    def add_extrinsic(self, signer: Optional[str], module: str, function: str, args: dict,
                      events: list[Event], *, success: bool = True) -> tuple[int, int]:
        """Append a raw extrinsic in a new block (for batch/proxy/failed cases)."""
        self.advance()
        evs = list(events) + [Event("System", "ExtrinsicSuccess" if success else "ExtrinsicFailed", {})]
        idx = len(self.blocks[self.head]) + 1  # index 0 is the timestamp inherent
        self.blocks[self.head].append(Extrinsic(index=idx, signer=signer, module=module, function=function,
                                                args=args, events=evs))
        return self.head, idx

    # ------------------------------------------------------------- Chain reads
    def _check_state(self, block: Optional[int]) -> None:
        if block is not None and self.prune_depth is not None and block < self.head - self.prune_depth:
            raise StateUnavailable(f"block {block}")

    async def block(self) -> int:
        return self.head

    async def finalized_block(self) -> int:
        return max(self.head - self.finality_lag, 0)

    async def block_extrinsics(self, block: int) -> list[Extrinsic]:
        self._check_state(block)
        ts = Extrinsic(index=0, signer=None, module="Timestamp", function="set", args={},
                       events=[Event("System", "ExtrinsicSuccess", {})])
        return [ts] + list(self.blocks.get(block, []))

    async def metagraph(self, netuid: int) -> Optional[MetagraphView]:
        sn = self.subnets.get(netuid)
        if sn is None:
            return None
        return MetagraphView(netuid=netuid, block=self.head, owner_hotkey=sn.owner_hotkey,
                             owner_coldkey=sn.owner_coldkey, tempo=sn.tempo,
                             neurons=[Neuron(**vars(n)) for n in sn.neurons])

    async def hotkey_owner(self, hotkey: str, block: Optional[int] = None) -> Optional[str]:
        self._check_state(block)
        at = self.head if block is None else block
        owner = None
        for start, ck in self.owner_history.get(hotkey, []):
            if start <= at:
                owner = ck
        return owner

    async def balance(self, ss58: str) -> int:
        return self.balances.get(ss58, 0)

    async def existential_deposit(self) -> int:
        return ED

    async def hyperparams(self, netuid: int) -> Hyperparams:
        sn = self.subnets[netuid]
        return Hyperparams(tempo=sn.tempo, weights_rate_limit=sn.rate_limit, version_key=sn.version_key,
                           commit_reveal=sn.commit_reveal, reveal_period=1, activity_cutoff=5000)

    def wallet_addresses(self, wallet: WalletRef) -> tuple[str, str]:
        return self._addr(wallet)

    def unlock_coldkey(self, wallet: WalletRef) -> None:
        self._addr(wallet)

    async def commitments(self, netuid: int) -> dict[str, tuple[int, str]]:
        return {hk: v for (n, hk), v in self.commit_store.items() if n == netuid}

    async def weights_row(self, netuid: int, uid: int, mechid: int = 0) -> dict[int, float]:
        return dict(self.subnets[netuid].weights.get(uid, {}))

    def sign(self, wallet: WalletRef, data: bytes) -> bytes:
        _, hk = self._addr(wallet)
        return hashlib.sha512(b"fakesig:" + hk.encode() + b":" + data).digest()

    def verify(self, ss58: str, data: bytes, signature: bytes) -> bool:
        return hashlib.sha512(b"fakesig:" + ss58.encode() + b":" + data).digest() == bytes(signature)

    async def close(self) -> None:
        self.closed += 1

    # ------------------------------------------------------------- Chain writes
    def _hook(self, op: str) -> Optional[TxResult]:
        if op in self.fail_next:
            code, msg = self.fail_next.pop(op)
            return TxResult(ok=False, error_code=code, message=msg)
        return None

    def _land(self, signer: str, module: str, function: str, args: dict, events: list[Event],
              success: bool = True) -> TxResult:
        block, idx = self.add_extrinsic(signer, module, function, args, events, success=success)
        return TxResult(ok=success, block=block, xt_index=idx, fee_rao=TX_FEE,
                        error_code=None if success else "INVALID_ARGUMENT", message="Success" if success else "failed")

    def _maybe_crash(self, op: str) -> None:
        if op in self.crash_after:
            self.crash_after.discard(op)
            raise Crash(f"simulated crash after {op}")

    async def plan_transfer(self, wallet: WalletRef, dest: str, amount_rao: int) -> PlanView:
        ck, _ = self._addr(wallet)
        return PlanView(op="transfer", summary=f"transfer {amount_rao} rao to {dest}", signer="coldkey",
                        signer_address=ck, fee_rao=TX_FEE, effects=[f"transfer {amount_rao} rao"])

    async def transfer(self, wallet: WalletRef, dest: str, amount_rao: int, *, max_spend_rao: int) -> TxResult:
        self.calls.append(("transfer", (wallet, dest, amount_rao)))
        hooked = self._hook("transfer")
        if hooked:
            return hooked
        if amount_rao > max_spend_rao:
            return TxResult(ok=False, error_code="POLICY_VIOLATION", message="max_spend")
        ck, _ = self._addr(wallet)
        if self.balances.get(ck, 0) < amount_rao + TX_FEE + ED:
            return TxResult(ok=False, error_code="INSUFFICIENT_BALANCE", message="balance too low")
        self.balances[ck] -= amount_rao + TX_FEE
        self.balances[dest] = self.balances.get(dest, 0) + amount_rao
        res = self._land(ck, "Balances", "transfer_keep_alive", {"dest": dest, "value": amount_rao},
                         [Event("Balances", "Transfer", {"from": ck, "to": dest, "amount": amount_rao})])
        self._maybe_crash("transfer")
        return res

    async def plan_commit(self, wallet: WalletRef, netuid: int, payload: str) -> PlanView:
        _, hk = self._addr(wallet)
        return PlanView(op="set_commitment", summary=f"commit {len(payload)} B", signer="hotkey",
                        signer_address=hk, fee_rao=None, effects=[payload])

    async def commit(self, wallet: WalletRef, netuid: int, payload: str) -> TxResult:
        self.calls.append(("commit", (wallet, netuid, payload)))
        hooked = self._hook("commit")
        if hooked:
            return hooked
        _, hk = self._addr(wallet)
        sn = self.subnets.get(netuid)
        if sn is None or not any(n.hotkey == hk for n in sn.neurons):
            return TxResult(ok=False, error_code="NOT_REGISTERED", message="AccountNotAllowedCommit")
        # As the node decodes them: a Raw<len> array to 0x-hex, a BigRaw byte vector to its text.
        field = {f"Raw{len(payload)}": "0x" + payload.encode().hex()} if len(payload) <= 128 else {"BigRaw": payload}
        info = {"fields": [field]}
        res = self._land(hk, "Commitments", "set_commitment", {"netuid": netuid, "info": info},
                         [Event("Commitments", "Commitment", {"netuid": netuid, "who": hk})])
        self.commit_store[(netuid, hk)] = (res.block, payload)
        self._maybe_crash("commit")
        return res

    async def plan_set_weights(self, wallet: WalletRef, netuid: int, weights: dict[int, float], *,
                               mechid: int = 0, version_key: int = 0) -> PlanView:
        _, hk = self._addr(wallet)
        return PlanView(op="set_weights", summary=f"set weights on netuid {netuid} for {len(weights)} uids",
                        signer="hotkey", signer_address=hk, fee_rao=0, effects=[str(weights)])

    async def set_weights(self, wallet: WalletRef, netuid: int, weights: dict[int, float], *,
                          mechid: int = 0, version_key: int = 0) -> TxResult:
        self.calls.append(("set_weights", (wallet, netuid, dict(weights), version_key)))
        hooked = self._hook("set_weights")
        if hooked:
            return hooked
        _, hk = self._addr(wallet)
        sn = self.subnets[netuid]
        me = next((n for n in sn.neurons if n.hotkey == hk), None)
        if me is None:
            return TxResult(ok=False, error_code="NOT_REGISTERED", message="not registered")
        if version_key < sn.version_key:
            return TxResult(ok=False, error_code="INVALID_ARGUMENT", message="IncorrectWeightVersionKey")
        if me.last_update and self.head + 1 - me.last_update <= sn.rate_limit:
            return TxResult(ok=False, error_code="RATE_LIMITED", message="SettingWeightsTooFast")
        total = sum(weights.values())
        row = {int(k): v / total for k, v in weights.items() if v > 0}
        res = self._land(hk, "SubtensorModule", "set_weights", {"netuid": netuid}, [])
        me.last_update = res.block
        if sn.commit_reveal:
            sn.pending.append((res.block + sn.reveal_delay, me.uid, row))
        else:
            sn.weights[me.uid] = row
        return res
