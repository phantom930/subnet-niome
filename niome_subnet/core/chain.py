"""Chain access. This is the ONLY module in the package that imports bittensor.

Everything else talks to the `Chain` protocol in plain domain types, so tests can
inject a fake and an SDK change touches one file.

SDK facts settled against bittensor 11.3.11 and the `subtensor-localnet:devnet`
image (2026-12-14); see README "SDK notes":
- Plaintext commitment field: {"Raw<len>": bytes} for <= 128 bytes, else "BigRaw"
  (built by `bittensor.intents.commitments.commitment_info`). Read back (call args and
  storage), a Raw<len> value is 0x-hex but a BigRaw value is its utf-8 text; the SDK's
  `subnets.commitments` renders BigRaw as "bigraw:<text>", so `commitments` decodes the
  fields itself (`decode_commitment_fields`).
- `client.block_info(n).extrinsics[i]` is a dict: "address" (signer SS58, absent on
  inherents), "call": {"call_module", "call_function", "call_args": [{"name","value"}]}.
  It carries no events: read `System.Events` at the block and match `extrinsic_idx`.
- `ExtrinsicResult.extrinsic_id` is "<block>-<index zero-padded to 4>", e.g. "104-0002".
- `Keypair.sign(bytes) -> 64 bytes`; `Keypair(ss58_address=...).verify(data, sig_bytes)`.
- `bt.Wallet(name, hotkey, path=...)` takes a custom wallet folder.
- Localnet nodes run with default pruning: state (events, block bodies via
  block_info, `client.at(n)`) older than ~256 blocks raises StateDiscardedError.
- `neurons.hotkey_owner` returns the all-zero account for an unknown hotkey.
- `client.blocks()` is an async generator (not awaitable); we poll finalized_block.
- BurnedRegister is always MEV-shielded in 11.3.x; a shielded submission can report
  EXPIRED even though the inner call landed, so callers re-check the metagraph.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Optional, Protocol, runtime_checkable

from ..config import PAY_ERA_BLOCKS
from ..errors import ChainFailure, ConfigError, NiomeError

log = logging.getLogger(__name__)

ZERO_ACCOUNT = "5C4hrfjw9DjXZTzV3MwzrrAr9P1MJhSrvWGWqi1eSuyUpnhM"
RAO_PER_TAO = 10**9
TRANSFER_CALLS = ("transfer_keep_alive", "transfer_allow_death")


# --------------------------------------------------------------------------- types


@dataclass(frozen=True)
class WalletRef:
    name: str
    hotkey: str = "default"
    path: str = "~/.bittensor/wallets"


@dataclass
class Event:
    module: str
    name: str
    attrs: dict


@dataclass
class Extrinsic:
    index: int
    signer: Optional[str]
    module: str
    function: str
    args: dict
    events: list[Event] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return any(e.module == "System" and e.name == "ExtrinsicSuccess" for e in self.events)


@dataclass
class Neuron:
    uid: int
    hotkey: str
    coldkey: str
    validator_permit: bool = False
    last_update: int = 0
    stake: str = "0"


@dataclass
class MetagraphView:
    netuid: int
    block: int
    owner_hotkey: Optional[str]
    owner_coldkey: Optional[str]
    tempo: int
    neurons: list[Neuron]

    def by_hotkey(self, hotkey: str) -> Optional[Neuron]:
        for n in self.neurons:
            if n.hotkey == hotkey:
                return n
        return None

    def by_uid(self, uid: int) -> Optional[Neuron]:
        for n in self.neurons:
            if n.uid == uid:
                return n
        return None

    @property
    def owner_uid(self) -> Optional[int]:
        n = self.by_hotkey(self.owner_hotkey) if self.owner_hotkey else None
        return n.uid if n else None


@dataclass
class Hyperparams:
    tempo: int
    weights_rate_limit: int
    version_key: int
    commit_reveal: bool
    reveal_period: int
    activity_cutoff: int


@dataclass
class PlanView:
    op: str
    summary: str
    signer: str
    signer_address: Optional[str]
    fee_rao: Optional[int]
    effects: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations

    def to_dict(self) -> dict:
        return {"op": self.op, "summary": self.summary, "signer": self.signer,
                "signer_address": self.signer_address, "fee_rao": self.fee_rao,
                "effects": self.effects, "warnings": self.warnings, "violations": self.violations}


@dataclass
class TxResult:
    ok: bool
    block: Optional[int] = None
    xt_index: Optional[int] = None
    fee_rao: Optional[int] = None
    error_code: Optional[str] = None
    message: str = ""
    outcome_unknown: bool = False

    @property
    def ref(self) -> Optional[str]:
        if self.block is None or self.xt_index is None:
            return None
        return f"{self.block}-{self.xt_index}"

    def to_dict(self) -> dict:
        return {"ok": self.ok, "block": self.block, "xt_index": self.xt_index,
                "fee_rao": self.fee_rao, "error_code": self.error_code, "message": self.message,
                "outcome_unknown": self.outcome_unknown}


class StateUnavailable(NiomeError):
    """The node has pruned the state needed for this read (use an archive node)."""

    def __init__(self, what: str):
        super().__init__("STATE_UNAVAILABLE", f"state pruned on this node: {what}")


# ------------------------------------------------------------------------ protocol


@runtime_checkable
class Chain(Protocol):
    async def block(self) -> int: ...
    async def finalized_block(self) -> int: ...
    async def block_extrinsics(self, block: int) -> list[Extrinsic]: ...
    async def metagraph(self, netuid: int) -> Optional[MetagraphView]: ...
    async def hotkey_owner(self, hotkey: str, block: Optional[int] = None) -> Optional[str]: ...
    async def balance(self, ss58: str) -> int: ...
    async def existential_deposit(self) -> int: ...
    async def hyperparams(self, netuid: int) -> Hyperparams: ...
    def wallet_addresses(self, wallet: WalletRef) -> tuple[str, str]: ...
    async def plan_transfer(self, wallet: WalletRef, dest: str, amount_rao: int) -> PlanView: ...
    async def transfer(self, wallet: WalletRef, dest: str, amount_rao: int, *,
                       max_spend_rao: int) -> TxResult: ...
    async def plan_commit(self, wallet: WalletRef, netuid: int, payload: str) -> PlanView: ...
    async def commit(self, wallet: WalletRef, netuid: int, payload: str) -> TxResult: ...
    async def commitments(self, netuid: int) -> dict[str, tuple[int, str]]: ...
    async def plan_set_weights(self, wallet: WalletRef, netuid: int, weights: dict[int, float], *,
                               mechid: int = 0, version_key: int = 0) -> PlanView: ...
    async def set_weights(self, wallet: WalletRef, netuid: int, weights: dict[int, float], *,
                          mechid: int = 0, version_key: int = 0) -> TxResult: ...
    async def weights_row(self, netuid: int, uid: int, mechid: int = 0) -> dict[int, float]: ...
    def unlock_coldkey(self, wallet: WalletRef) -> None: ...
    def sign(self, wallet: WalletRef, data: bytes) -> bytes: ...
    def verify(self, ss58: str, data: bytes, signature: bytes) -> bool: ...
    async def close(self) -> None: ...


# --------------------------------------------------------------------- helpers


def parse_extrinsic_id(extrinsic_id: Optional[str]) -> tuple[Optional[int], Optional[int]]:
    """'104-0002' -> (104, 2)."""
    if not extrinsic_id or "-" not in str(extrinsic_id):
        return None, None
    a, _, b = str(extrinsic_id).partition("-")
    try:
        return int(a), int(b)
    except ValueError:
        return None, None


def account_of(value: Any) -> Optional[str]:
    """Normalise a decoded AccountId / MultiAddress into an SS58 string."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("Id", "id", "Address32", "AccountId"):
            if key in value:
                return account_of(value[key])
        if len(value) == 1:
            return account_of(next(iter(value.values())))
    return str(value)


def decode_commitment_fields(info: Any) -> Optional[str]:
    """Return the UTF-8 text of a single plaintext field, or None if not plaintext."""
    fields = (info or {}).get("fields") if isinstance(info, dict) else None
    if not fields or len(fields) != 1 or not isinstance(fields[0], dict) or len(fields[0]) != 1:
        return None
    key, value = next(iter(fields[0].items()))
    if not (str(key).startswith("Raw") or key == "BigRaw"):
        return None
    if key == "BigRaw" and isinstance(value, str):  # a byte vector comes decoded to its text
        return value
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    elif isinstance(value, str):
        try:
            raw = bytes.fromhex(value.removeprefix("0x"))
        except ValueError:
            return None
    elif isinstance(value, (list, tuple)):
        try:
            raw = bytes(value)
        except (TypeError, ValueError):
            return None
    else:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _is_state_discarded(exc: BaseException) -> bool:
    seen = 0
    cur: Optional[BaseException] = exc
    while cur is not None and seen < 8:
        if type(cur).__name__ == "StateDiscardedError" or "State discarded" in str(cur):
            return True
        cur = cur.__cause__ or cur.__context__
        seen += 1
    return False


# --------------------------------------------------------------------- BtChain


class BtChain:
    """`Chain` implemented with the bittensor v11 async client."""

    def __init__(self, network: str, *, endpoint: Optional[str] = None):
        import bittensor as bt  # noqa: PLC0415  (the one place bittensor is imported)

        self._bt = bt
        self.network = network
        # Awaiting a bt.Subtensor locks it into async mode and returns the async Client.
        self._sub = bt.Subtensor(endpoint or network)
        self._client = None
        self._connected = False
        self._wallets: dict[WalletRef, Any] = {}
        self._signers: dict[WalletRef, Any] = {}  # unlocked coldkey signers (see unlock_coldkey)
        self._lock = asyncio.Lock()

    # -- lifecycle ---------------------------------------------------------
    async def _c(self):
        if not self._connected:
            async with self._lock:
                if not self._connected:
                    try:
                        self._client = await self._sub
                    except Exception as e:  # noqa: BLE001
                        raise ChainFailure("CONNECTION_FAILED",
                                           f"cannot connect to {self.network}: {e}") from e
                    self._connected = True
        return self._client

    async def close(self) -> None:
        if self._connected:
            with contextlib.suppress(Exception):
                await self._sub.__aexit__(None, None, None)
            self._connected = False
            self._client = None

    async def _call(self, what: str, coro_fn: Callable[[], Any]):
        try:
            return await coro_fn()
        except NiomeError:
            raise
        except Exception as e:  # noqa: BLE001
            if _is_state_discarded(e):
                raise StateUnavailable(what) from e
            code = getattr(getattr(e, "code", None), "name", None) or "UNKNOWN"
            raise ChainFailure(code, f"{what}: {e}") from e

    # -- wallets -------------------------------------------------------------
    def _wallet(self, ref: WalletRef):
        w = self._wallets.get(ref)
        if w is None:
            path = str(Path(ref.path).expanduser())
            w = self._bt.Wallet(ref.name, ref.hotkey, path=path)
            if not (Path(path) / ref.name).exists():
                raise ConfigError("WALLET_NOT_FOUND", f"wallet {ref.name!r} not found in {path}")
            self._wallets[ref] = w
        return w

    def wallet_addresses(self, wallet: WalletRef) -> tuple[str, str]:
        w = self._wallet(wallet)
        try:
            return w.coldkeypub.ss58_address, w.hotkey.ss58_address
        except Exception as e:  # noqa: BLE001
            raise ConfigError("WALLET_NOT_FOUND",
                              f"cannot read wallet {wallet.name}/{wallet.hotkey}: {e}") from e

    def unlock_coldkey(self, wallet: WalletRef) -> None:
        """Decrypt the coldkey now (may prompt for its password), so signing later cannot fail on it."""
        # The SDK signs through a WalletSigner that decrypts on first use; unlock one now and
        # sign with it in transfer(), so no password prompt happens after the miner's marker.
        if wallet in self._signers:
            return
        try:
            from bittensor.signing import resolve_signer  # noqa: PLC0415

            signer = resolve_signer(self._wallet(wallet), "coldkey")
            signer.sign(b"niome: unlock coldkey")
            self._signers[wallet] = signer
        except NiomeError:
            raise
        except Exception as e:  # noqa: BLE001
            raise ConfigError("WALLET_LOCKED", f"cannot unlock coldkey of wallet {wallet.name}: {e}") from e

    def sign(self, wallet: WalletRef, data: bytes) -> bytes:
        return bytes(self._wallet(wallet).hotkey.sign(data))

    def verify(self, ss58: str, data: bytes, signature: bytes) -> bool:
        from bittensor.keyfiles import Keypair  # noqa: PLC0415

        try:
            return bool(Keypair(ss58_address=ss58).verify(data, bytes(signature)))
        except Exception:  # noqa: BLE001
            return False

    # -- reads ---------------------------------------------------------------
    async def block(self) -> int:
        c = await self._c()
        return int(await self._call("block", c.block))

    async def finalized_block(self) -> int:
        c = await self._c()
        return int(await self._call("finalized_block", c.finalized_block))

    async def block_extrinsics(self, block: int) -> list[Extrinsic]:
        c = await self._c()
        info = await self._call(f"block_info({block})", lambda: c.block_info(block))
        if info is None:
            return []
        events = await self._call(f"System.Events@{block}",
                                  lambda: c.query(("System", "Events"), [], block=block))
        by_idx: dict[int, list[Event]] = {}
        for e in events or []:
            idx = e.get("extrinsic_idx")
            if idx is None:
                continue
            by_idx.setdefault(int(idx), []).append(
                Event(str(e.get("module_id")), str(e.get("event_id")), dict(e.get("attributes") or {})
                      if isinstance(e.get("attributes"), dict) else {"value": e.get("attributes")}))
        out: list[Extrinsic] = []
        for i, x in enumerate(info.extrinsics or []):
            if not x:
                continue
            call = x.get("call") or {}
            args = {a.get("name"): a.get("value") for a in call.get("call_args") or []}
            out.append(Extrinsic(index=i, signer=account_of(x.get("address")),
                                 module=str(call.get("call_module")),
                                 function=str(call.get("call_function")),
                                 args=args, events=by_idx.get(i, [])))
        return out

    async def metagraph(self, netuid: int) -> Optional[MetagraphView]:
        c = await self._c()
        mg = await self._call("metagraph", lambda: c.subnets.metagraph(netuid=netuid, commitments=False))
        if mg is None:
            return None
        neurons = [Neuron(uid=int(n.uid), hotkey=str(n.hotkey), coldkey=str(n.coldkey),
                          validator_permit=bool(n.validator_permit), last_update=int(n.last_update or 0),
                          stake=str(n.total_stake)) for n in mg]
        return MetagraphView(netuid=netuid, block=int(mg.block), owner_hotkey=mg.owner_hotkey,
                             owner_coldkey=mg.owner_coldkey, tempo=int(mg.tempo), neurons=neurons)

    async def hotkey_owner(self, hotkey: str, block: Optional[int] = None) -> Optional[str]:
        c = await self._c()

        async def _read():
            view = c if block is None else await c.at(block)
            return await view.neurons.hotkey_owner(hotkey_ss58=hotkey)

        owner = await self._call(f"hotkey_owner@{block}", _read)
        owner = account_of(owner)
        return None if (not owner or owner == ZERO_ACCOUNT) else owner

    async def balance(self, ss58: str) -> int:
        c = await self._c()
        b = await self._call("balance", lambda: c.balances.get(ss58))
        return int(b.rao)

    async def existential_deposit(self) -> int:
        c = await self._c()
        b = await self._call("existential_deposit", c.balances.existential_deposit)
        return int(b.rao)

    async def hyperparams(self, netuid: int) -> Hyperparams:
        c = await self._c()
        hp = await self._call("hyperparameters", lambda: c.subnets.subnet_hyperparameters(netuid=netuid))
        if not hp:
            raise ChainFailure("SUBNET_NOT_EXISTS", f"subnet {netuid} not found")
        return Hyperparams(tempo=int(hp["tempo"]), weights_rate_limit=int(hp["weights_rate_limit"]),
                           version_key=int(hp.get("weights_version") or 0),
                           commit_reveal=bool(hp.get("commit_reveal_weights_enabled")),
                           reveal_period=int(hp.get("commit_reveal_period") or 0),
                           activity_cutoff=int(hp.get("activity_cutoff") or 0))

    async def commitments(self, netuid: int) -> dict[str, tuple[int, str]]:
        c = await self._c()
        cm = await self._call("commitments", lambda: c.subnets.commitments(netuid))
        return {hk: (int(v.block), decode_commitment_fields({"fields": v.fields}) or "")
                for hk, v in (cm or {}).items()}

    async def weights_row(self, netuid: int, uid: int, mechid: int = 0) -> dict[int, float]:
        c = await self._c()
        W = await self._call("weights", lambda: c.weights.weights(netuid=netuid, mechid=mechid))
        return {int(k): float(v) for k, v in (W or {}).get(uid, {}).items()}

    # -- writes ----------------------------------------------------------------
    def _plan_view(self, p) -> PlanView:
        fee = int(p.fee.rao) if getattr(p, "fee", None) is not None else None
        return PlanView(op=p.op, summary=p.summary, signer=p.signer, signer_address=p.signer_address,
                        fee_rao=fee, effects=list(p.effects or []), warnings=list(p.warnings or []),
                        violations=list(p.violations or []))

    def _tx(self, r) -> TxResult:
        block, idx = parse_extrinsic_id(r.extrinsic_id)
        fee = int(r.fee.rao) if getattr(r, "fee", None) is not None else None
        code = None
        if not r.success:
            code = r.error.code.name if (r.error is not None and getattr(r.error, "code", None)) else "UNKNOWN"
        return TxResult(ok=bool(r.success), block=block, xt_index=idx, fee_rao=fee, error_code=code,
                        message=str(r.message or ""),
                        outcome_unknown=bool((r.data or {}).get("submission_outcome_unknown")))

    async def _execute(self, what: str, intent, wallet: WalletRef, **kw) -> TxResult:
        c = await self._c()
        w = self._wallet(wallet)
        r = await self._call(what, lambda: c.execute(intent, w, **kw))
        return self._tx(r)

    async def plan_transfer(self, wallet: WalletRef, dest: str, amount_rao: int) -> PlanView:
        c = await self._c()
        intent = self._bt.Transfer(dest_ss58=dest, amount_tao=self._bt.rao(int(amount_rao)))
        p = await self._call("plan transfer", lambda: c.plan(intent, self._wallet(wallet)))
        return self._plan_view(p)

    async def transfer(self, wallet: WalletRef, dest: str, amount_rao: int, *,
                       max_spend_rao: int) -> TxResult:
        bt = self._bt
        intent = bt.Transfer(dest_ss58=dest, amount_tao=bt.rao(int(amount_rao)))
        policy = bt.Policy(max_spend_tao=Decimal(int(max_spend_rao)) / RAO_PER_TAO)
        # Short era: an unknown-outcome transfer is dead after PAY_ERA_BLOCKS (see miner/submit.py).
        # Not shielded: the owner watcher must see the Balances call itself.
        c = await self._c()
        signer = self._signers.get(wallet) or self._wallet(wallet)
        r = await self._call("transfer", lambda: c.execute(
            intent, signer, policy=policy, period=PAY_ERA_BLOCKS, shielded=False,
            wait_for_inclusion=True, wait_for_finalization=True))
        return self._tx(r)

    async def plan_commit(self, wallet: WalletRef, netuid: int, payload: str) -> PlanView:
        # set_commitment has no intent in v11, so no client.plan(); build the preview here.
        _, hotkey = self.wallet_addresses(wallet)
        size = len(payload.encode())
        raw_field = f"Raw{size}" if size <= 128 else "BigRaw"
        return PlanView(op="set_commitment", summary=f"commit {size} B on netuid {netuid}",
                        signer="hotkey", signer_address=hotkey, fee_rao=None,
                        effects=[f"Commitments.set_commitment(netuid={netuid}, {raw_field}={payload!r})",
                                 "uses >= 100 B of this epoch's commitment quota"],
                        warnings=[])

    async def commit(self, wallet: WalletRef, netuid: int, payload: str) -> TxResult:
        from bittensor.intents.commitments import commitment_info  # noqa: PLC0415

        c = await self._c()
        info, _ = commitment_info(payload)
        call = self._bt.calls.Commitments.set_commitment(netuid=netuid, info=info)
        w = self._wallet(wallet)
        r = await self._call("set_commitment", lambda: c.submit_call(
            call, w, signer="hotkey", wait_for_inclusion=True, wait_for_finalization=True))
        return self._tx(r)

    def _weights_intent(self, netuid, weights, mechid, version_key):
        return self._bt.SetWeights(netuid=netuid, weights={int(k): float(v) for k, v in weights.items()},
                                   mechid=mechid, version_key=version_key)

    async def plan_set_weights(self, wallet: WalletRef, netuid: int, weights: dict[int, float], *,
                               mechid: int = 0, version_key: int = 0) -> PlanView:
        c = await self._c()
        intent = self._weights_intent(netuid, weights, mechid, version_key)
        try:
            p = await self._call("plan set_weights", lambda: c.plan(intent, self._wallet(wallet)))
        except ChainFailure as e:
            # client.plan() preflights the rate limit and raises; a preview should still render.
            if e.code != "RATE_LIMITED":
                raise
            _, hotkey = self.wallet_addresses(wallet)
            return PlanView(op="set_weights", summary=f"set weights on netuid {netuid} for {len(weights)} uids",
                            signer="hotkey", signer_address=hotkey, fee_rao=None,
                            effects=[f"weights {dict(sorted(weights.items()))}"], warnings=[e.message])
        return self._plan_view(p)

    async def set_weights(self, wallet: WalletRef, netuid: int, weights: dict[int, float], *,
                          mechid: int = 0, version_key: int = 0) -> TxResult:
        intent = self._weights_intent(netuid, weights, mechid, version_key)
        return await self._execute("set_weights", intent, wallet,
                                   wait_for_inclusion=True, wait_for_finalization=False)

    # -- admin (scripts/localnet_setup.py only) ------------------------------
    def create_wallet(self, wallet: WalletRef, *, coldkey_seed: Optional[str] = None) -> tuple[str, str]:
        path = str(Path(wallet.path).expanduser())
        w = self._bt.Wallet(wallet.name, wallet.hotkey, path=path)
        base = Path(path) / wallet.name
        if not (base / "coldkey").exists():
            if coldkey_seed:
                w.regenerate_coldkey(seed=coldkey_seed, use_password=False, overwrite=False, suppress=True)
            else:
                w.create_new_coldkey(use_password=False, overwrite=False, suppress=True)
        if not (base / "hotkeys" / wallet.hotkey).exists():
            if coldkey_seed:
                w.regenerate_hotkey(seed=coldkey_seed, use_password=False, overwrite=False, suppress=True)
            else:
                w.create_new_hotkey(use_password=False, overwrite=False, suppress=True)
        self._wallets.pop(wallet, None)
        return self.wallet_addresses(wallet)

    async def register_subnet(self, wallet: WalletRef) -> tuple[TxResult, Optional[int]]:
        c = await self._c()
        w = self._wallet(wallet)
        r = await self._call("register_subnet", lambda: c.execute(
            self._bt.RegisterSubnet(hotkey_ss58=w.hotkey.ss58_address), w))
        netuid = None
        for e in r.events or []:
            if e.get("event_id") == "NetworkAdded":
                attrs = e.get("attributes")
                netuid = int(attrs[0] if isinstance(attrs, (list, tuple)) else attrs.get("netuid", attrs))
        return self._tx(r), netuid

    async def subnet_registration_cost(self) -> int:
        c = await self._c()
        b = await self._call("subnet registration cost", c.subnets.subnet_registration_cost)
        return int(b.rao)

    async def start_schedule(self, netuid: int) -> dict:
        c = await self._c()
        return dict(await self._call("start schedule", lambda: c.subnets.subnet_start_schedule(netuid)) or {})

    async def start_call(self, wallet: WalletRef, netuid: int) -> TxResult:
        return await self._execute("start_call", self._bt.StartCall(netuid=netuid), wallet)

    async def burned_register(self, wallet: WalletRef, netuid: int, *, max_burn_tao: float) -> TxResult:
        _, hotkey = self.wallet_addresses(wallet)
        intent = self._bt.BurnedRegister(netuid=netuid, hotkey_ss58=hotkey, max_burn_tao=max_burn_tao)
        return await self._execute("burned_register", intent, wallet)

    async def add_stake(self, wallet: WalletRef, netuid: int, amount_tao: float) -> TxResult:
        _, hotkey = self.wallet_addresses(wallet)
        intent = self._bt.AddStake(hotkey_ss58=hotkey, netuid=netuid, amount_tao=amount_tao,
                                   slippage_protection=False)
        return await self._execute("add_stake", intent, wallet)

    async def set_hyperparameter(self, wallet: WalletRef, netuid: int, name: str, value: Any) -> TxResult:
        intent = self._bt.SetHyperparameter(netuid=netuid, name=name, value=value)
        return await self._execute(f"set {name}", intent, wallet)

    async def is_fast_blocks(self) -> bool:
        c = await self._c()
        return bool(await self._call("is_fast_blocks", c.is_fast_blocks))


# ---------------------------------------------------------------------- factory

ChainFactory = Callable[[Any], Chain]
_factory: Optional[ChainFactory] = None


def set_chain_factory(factory: Optional[ChainFactory]) -> None:
    """Tests inject a fake chain here; None restores BtChain."""
    global _factory
    _factory = factory


def make_chain(cfg: Any) -> Chain:
    if _factory is not None:
        return _factory(cfg)
    network = str(cfg.network)
    return BtChain(network)


@contextlib.asynccontextmanager
async def open_chain(cfg: Any) -> AsyncIterator[Chain]:
    chain = make_chain(cfg)
    try:
        yield chain
    finally:
        await chain.close()


def sdk_version() -> str:
    try:
        from importlib.metadata import version  # noqa: PLC0415

        return version("bittensor")
    except Exception:  # noqa: BLE001
        return "unknown"
