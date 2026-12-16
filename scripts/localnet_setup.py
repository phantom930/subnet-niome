#!/usr/bin/env python
"""Prepare a localnet subnet for NIOME, through niome_subnet.core.chain (BtChain).

- create wallets if missing (unencrypted, in --wallet-path) and fund them from Alice;
- register the subnet (or reuse --netuid) and start it after the start delay;
- register the miner and validator hotkeys;
- stake the owner and validator hotkeys so they can set weights;
- optionally turn commit-reveal on or off;
- write netuid, owner_hotkey, target (= owner coldkey) and api_url into the config.

Wallet names are arguments, so existing wallets can be used:

    .venv/bin/python scripts/localnet_setup.py --owner owner --miners miner:m_king,miner:m_pert \\
        --validators validator --config config/subnet.local.yaml

Each wallet is NAME or NAME:HOTKEY. Never run this against testnet or mainnet.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from niome_subnet.core.chain import BtChain, WalletRef  # noqa: E402

ALICE_SEED = "0xe5be9a5092b81bca64be81d212e7f2f9eba183bb7a90954f7b76361f6edb5c0a"
TAO = 10**9


def wref(spec: str, path: str) -> WalletRef:
    name, _, hotkey = spec.partition(":")
    return WalletRef(name, hotkey or "default", path)


def log(msg: str) -> None:
    print(msg, flush=True)


async def wait_blocks(chain: BtChain, n: int) -> None:
    start = await chain.block()
    while await chain.block() < start + n:
        await asyncio.sleep(0.25)


async def register(chain: BtChain, netuid: int, w: WalletRef, tries: int = 8) -> int:
    _, hk = chain.wallet_addresses(w)
    for i in range(tries):
        mg = await chain.metagraph(netuid)
        n = mg.by_hotkey(hk) if mg else None
        if n is not None:
            return n.uid
        r = await chain.burned_register(w, netuid, max_burn_tao=100.0)
        # MEV-shielded registration can report EXPIRED although the inner call landed:
        # the next loop iteration re-checks the metagraph before retrying.
        log(f"  register {w.name}/{w.hotkey}: {'ok' if r.ok else r.error_code + ' ' + r.message[:90]}")
        await wait_blocks(chain, 2)
    raise SystemExit(f"could not register {w.name}/{w.hotkey}")


async def set_commit_reveal(chain: BtChain, owner: WalletRef, netuid: int, on: bool) -> None:
    for _ in range(120):
        hp = await chain.hyperparams(netuid)
        if hp.commit_reveal == on:
            log(f"  commit-reveal is {'on' if on else 'off'}")
            return
        r = await chain.set_hyperparameter(owner, netuid, "commit_reveal_weights_enabled", on)
        if not r.ok and r.error_code != "TOO_EARLY":
            log(f"  set commit_reveal: {r.error_code} {r.message[:120]}")
        await asyncio.sleep(0.5)
    raise SystemExit("could not change commit_reveal_weights_enabled (protected window?)")


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--network", default="local")
    ap.add_argument("--wallet-path", default="~/.bittensor/wallets")
    ap.add_argument("--owner", default="owner", help="owner wallet NAME[:HOTKEY]")
    ap.add_argument("--miners", default="", help="comma-separated NAME[:HOTKEY]")
    ap.add_argument("--validators", default="", help="comma-separated NAME[:HOTKEY]")
    ap.add_argument("--netuid", type=int, default=None, help="reuse this subnet instead of registering one")
    ap.add_argument("--fund", type=float, default=3000.0, help="TAO from Alice to each coldkey below half of this")
    ap.add_argument("--stake", type=float, default=1000.0, help="TAO staked on owner and validator hotkeys")
    ap.add_argument("--commit-reveal", choices=["on", "off", "keep"], default="keep")
    ap.add_argument("--config", default=str(ROOT / "config" / "subnet.local.yaml"), help="config file to update")
    ap.add_argument("--api-url", default=None)
    args = ap.parse_args()

    if args.network not in ("local",) and not args.network.startswith(("ws://127.", "ws://localhost")):
        raise SystemExit("refusing to run outside a local chain")

    chain = BtChain(args.network)
    try:
        path = args.wallet_path
        alice = WalletRef("alice", "default", path)
        owner = wref(args.owner, path)
        miners = [wref(s, path) for s in args.miners.split(",") if s]
        validators = [wref(s, path) for s in args.validators.split(",") if s]

        log("wallets")
        chain.create_wallet(alice, coldkey_seed=ALICE_SEED)
        for w in [owner, *miners, *validators]:
            ck, hk = chain.create_wallet(w)
            log(f"  {w.name}/{w.hotkey}: coldkey {ck} hotkey {hk}")

        log("funding from Alice")
        seen = set()
        for w in [owner, *miners, *validators]:
            ck, _ = chain.wallet_addresses(w)
            if ck in seen:
                continue
            seen.add(ck)
            if await chain.balance(ck) < args.fund * TAO / 2:
                r = await chain.transfer(alice, ck, int(args.fund * TAO), max_spend_rao=int(args.fund * TAO) + TAO)
                log(f"  {w.name}: {'funded' if r.ok else r.error_code} {args.fund} TAO")

        netuid = args.netuid
        if netuid is None:
            cost = await chain.subnet_registration_cost()
            owner_ck, _ = chain.wallet_addresses(owner)
            need = cost + int((args.stake + 10) * TAO)
            have = await chain.balance(owner_ck)
            if have < need:
                r = await chain.transfer(alice, owner_ck, need - have, max_spend_rao=need - have + TAO)
                log(f"  owner: topped up {(need - have) / TAO:.1f} TAO for the subnet lock cost "
                    f"({cost / TAO:.1f} TAO): {'ok' if r.ok else r.error_code}")
            log("registering subnet")
            r, netuid = await chain.register_subnet(owner)
            if not r.ok or netuid is None:
                raise SystemExit(f"register_subnet failed: {r.error_code} {r.message}")
            log(f"  netuid {netuid}")
        mg = await chain.metagraph(netuid)
        if mg is None:
            raise SystemExit(f"subnet {netuid} does not exist")
        _, owner_hk = chain.wallet_addresses(owner)
        if mg.owner_hotkey != owner_hk:
            raise SystemExit(f"{owner.name}/{owner.hotkey} is not the owner of subnet {netuid}")

        sched = await chain.start_schedule(netuid)
        earliest = int(sched.get("earliest_start_block") or 0)
        while await chain.block() < earliest:
            await asyncio.sleep(1)
        r = await chain.start_call(owner, netuid)
        log(f"start call: {'ok' if r.ok else r.error_code + ' (already started?)'}")

        log("registering neurons")
        for w in [*miners, *validators]:
            uid = await register(chain, netuid, w)
            log(f"  {w.name}/{w.hotkey}: uid {uid}")
            await wait_blocks(chain, 1)

        log("staking")
        mg = await chain.metagraph(netuid)
        for w in ([owner, *validators] if args.stake > 0 else []):
            _, hk = chain.wallet_addresses(w)
            n = mg.by_hotkey(hk)
            r = await chain.add_stake(w, netuid, args.stake)
            log(f"  {w.name}/{w.hotkey} (uid {n.uid if n else '?'}): {'ok' if r.ok else r.error_code + ' ' + r.message[:80]}")

        if args.commit_reveal != "keep":
            await set_commit_reveal(chain, owner, netuid, args.commit_reveal == "on")

        cfg_path = Path(args.config)
        data = yaml.safe_load(cfg_path.read_text()) if cfg_path.exists() else {}
        data = data or {}
        owner_ck, owner_hk = chain.wallet_addresses(owner)
        data.update(network=args.network, netuid=netuid, owner_hotkey=owner_hk, target=owner_ck)
        if args.api_url:
            data["api_url"] = args.api_url
        data.setdefault("wallet", {})["path"] = path
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(yaml.safe_dump(data, sort_keys=False))
        log(f"wrote {cfg_path}: netuid={netuid} owner_hotkey={owner_hk} target={owner_ck}")
        print(f"NETUID={netuid}")
    finally:
        await chain.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
