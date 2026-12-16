"""Miner services: hash, pay, commit, status (doc §4, §9.4). Resumable; never pays twice.

Progress lives in <home>/miner/<netuid>/<round_id>/<hotkey>.json and is written
after every step:

    packed ──► pay_started ──► paid ──► committed

- The payment address and the most the miner will pay come from the miner's
  own config (`target`, `fee_tao`), never from the owner API alone: a round
  whose target differs, or whose fee is higher, is refused.
- Before paying: a recorded pay ref is reused. A `pay_started` marker without a
  ref means the outcome of a transfer is unknown: the owner API is asked for an
  unused payment of at least the fee from this coldkey since that block, and the
  CLI waits (exit 3) until the watcher has passed the transfer's short era
  (PAY_IN_FLIGHT_BLOCKS) instead of paying again. With no marker, the API is
  still asked for an unused payment in the round window and the miner is
  offered to reuse it.
- Balance check: free >= fee + tx fee + existential deposit (exit 4, "unstake first").
- Commit: refuses when the round is not open or fewer than
  `rounds.commit_margin_blocks` remain before the deadline (exit 3).
- Re-commit: the owner binds a pay ref to the hotkey's first commit that names
  it, so a commit of another bundle with an already committed ref is refused
  (PAY_REF_ALREADY_COMMITTED); a new bundle needs a new payment.
- Precheck: right before signing a commit (and in a dry run), the owner API is
  asked whether the commit would pass verification against the commits so far
  (`POST /v1/submissions/precheck`). A failed check refuses the commit (exit 4)
  with the owner's reason; a payment not finalized yet is waited for up to
  `miner.precheck_wait_seconds`, then exit 3. No answer from the API: no commit.

Rounds without `requires_bundle` take any file: it is only hashed, with a
random nonce, and the commit is `n1`. Bundle rounds (`miner/bundle.py`):
- FILE is the plaintext bundle tar; its manifest gives the nonce and must name
  the wallet's hotkey (exit 4 before paying).
- `submit DIR|FILE --repo <namespace>/<repo>` does it all: packs a bundle
  source dir (into the state dir; a tar is used as is), encrypts the bundle to
  the round's signed key and uploads it to the miner's public Hugging Face repo
  at `codec.bundle_path(round, hotkey, commit_hash)` (the repo is created public
  if missing; the token is huggingface_hub's, HF_TOKEN or `hf auth login`),
  checks it, pays and commits. Nothing is uploaded when the repo already holds
  a valid file for this bundle (a re-run, or `bundle upload` before), and
  `--repo` defaults to the repo of the last upload. `commit` never uploads: it
  needs the file there already.
- The check, before paying, reads the file as the owner reads it, anonymously at
  the repo's head: its sha256 (Hub metadata) must be the uploaded file's; when the
  Hub gives none, with `--verify-full`, or when this machine did not encrypt it,
  the file is downloaded and checked (sha256, else the round and key in its header).
- The commit is `n2` with the repo id, nothing more. A repo update (same bundle
  and payment, new repo) is a new commit, allowed until commit deadline +
  `fetch_grace_blocks`; the owner fetches from the latest repo of the submission.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

from ..api_client import OwnerApi
from ..config import PAY_IN_FLIGHT_BLOCKS, Config, rao_to_tao_str
from ..core import codec, crypto, hf
from ..core.chain import Chain, PlanView, WalletRef
from ..errors import ChainFailure, ConfigError, NiomeError, NotReady, Rejected
from .bundle import check_bundle, encrypt_bundle, pack_bundle, round_key

log = logging.getLogger(__name__)

STATE_SCHEMA = "niome.miner.state/1"
# Blocks after `pay_started` before an unseen transfer is considered dropped:
# the transfer's era (PAY_ERA_BLOCKS) plus finalization slack.
IN_FLIGHT_BLOCKS = PAY_IN_FLIGHT_BLOCKS
POLICY_MARGIN_RAO = 10_000_000  # 0.01 TAO above the fee for bt.Policy(max_spend_tao=...)
# State of the encrypted file of the packed bundle, written by `bundle encrypt` and `bundle upload`.
ENC_KEYS = ("enc_file", "cipher_hash", "enc_round", "hf_repo", "hf_ref")

PRECHECK_HINTS = {
    "PAYMENT_ALREADY_USED": "another submission already claims this payment; pay the fee for this hotkey "
                            "(niome miner commit FILE --pay-ref <block>-<xt> with a new payment)",
    "PAYMENT_WRONG_SENDER": "the fee must be paid by the coldkey that owns this hotkey",
    "PAY_REF_ALREADY_COMMITTED": "the first commit stays your submission; a new bundle needs a new payment",
    "PAYMENT_NOT_FOUND": "check the pay ref: it must be <block>-<xt_index> of your fee transfer",
    "PAYMENT_OUTSIDE_WINDOW": "a payment counts only in its round's window; pay again for this round",
    "PAYMENT_TOO_SMALL": "the transfer is below the round fee; pay the full fee",
}
HF_HINT = "niome miner submit FILE --repo <namespace>/<repo> uploads the bundle (or: niome miner bundle upload)"

ConfirmFn = Callable[[str, PlanView, dict], None]
AskFn = Callable[[str], bool]


def _yes(_q: str) -> bool:
    return True


def _no_confirm(_kind: str, _plan: PlanView, _ctx: dict) -> None:
    return None


class MinerService:
    def __init__(self, chain: Chain, cfg: Config, wallet: WalletRef, api: Optional[OwnerApi] = None, *,
                 confirm: ConfirmFn = _no_confirm, ask: AskFn = _yes, dry_run: bool = False):
        self.chain = chain
        self.cfg = cfg
        self.wallet = wallet
        self.api = api or OwnerApi(cfg.api_url)
        self.confirm = confirm
        self.ask = ask
        self.dry_run = dry_run
        self.coldkey, self.hotkey = chain.wallet_addresses(wallet)

    # ------------------------------------------------------------------ state
    def state_path(self, round_id: str) -> Path:
        return self.cfg.home / "miner" / str(self.cfg.netuid) / round_id / f"{self.hotkey}.json"

    def load_state(self, round_id: str) -> dict:
        p = self.state_path(round_id)
        if p.exists():
            st = json.loads(p.read_text())
            if st.get("hotkey") != self.hotkey:
                raise ConfigError("STATE_MISMATCH", f"state file {p} belongs to another hotkey")
            return st
        return {"schema": STATE_SCHEMA, "netuid": self.cfg.netuid, "round_id": round_id,
                "hotkey": self.hotkey, "coldkey": self.coldkey, "steps": []}

    def save_state(self, st: dict) -> None:
        if self.dry_run:
            return
        st["updated_at"] = time.time()
        p = self.state_path(st["round_id"])
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".state-")
        with os.fdopen(fd, "w") as f:
            json.dump(st, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)

    @staticmethod
    def _step(st: dict, name: str) -> None:
        if name not in st["steps"]:
            st["steps"].append(name)

    # ------------------------------------------------------------------ round
    async def contract(self, round_id: Optional[str] = None) -> dict:
        r = await (self.api.round(round_id) if round_id else self.api.current_round())
        c = r.get("contract") or {}
        if int(r.get("contract", {}).get("netuid", self.cfg.netuid)) != self.cfg.netuid:
            raise Rejected("WRONG_NETUID", f"round {r.get('round_id')} is for netuid {c.get('netuid')}",
                           hint=f"check api_url, or pass --netuid {c.get('netuid')} if that subnet is the one you mean")
        target = r.get("target")
        if self.cfg.get("target") and target != self.cfg.target:
            raise Rejected("TARGET_MISMATCH",
                           f"the owner API names target {target}, your config says {self.cfg.target}",
                           hint="check the config; never pay an address you did not configure")
        return r

    def _require_open(self, r: dict, block: int, *, margin: int = 0, deadline: Optional[int] = None) -> None:
        """`deadline`: the last block the commit counts at (default the commit deadline)."""
        if r.get("phase") != "open" or r.get("open_block") is None:
            raise NotReady("ROUND_NOT_OPEN", f"round {r['round_id']} is {r.get('phase')}",
                           details={"round_id": r["round_id"], "phase": r.get("phase")})
        if block < int(r["open_block"]):
            raise NotReady("ROUND_NOT_OPEN", f"round {r['round_id']} opens at block {r['open_block']}")
        deadline = int(r["commit_deadline"]) if deadline is None else deadline
        left = deadline - block
        if left < margin:
            raise NotReady("DEADLINE_TOO_CLOSE",
                           f"{max(left, 0)} blocks left before the commit deadline {deadline} "
                           f"(need {margin})", details={"block": block, "commit_deadline": deadline})

    @staticmethod
    def _bundle_round(r: dict) -> bool:
        return bool(r["contract"].get("requires_bundle"))

    @staticmethod
    def _grace(r: dict) -> int:
        return int(r["contract"].get("fetch_grace_blocks") or 0)

    @staticmethod
    def _require_hf(r: dict) -> None:
        """Bundle rounds made before Hugging Face took miner-hosted urls, which this version cannot submit."""
        if r["contract"].get("bundle_transport") != codec.TRANSPORT_HF:
            raise Rejected("UNSUPPORTED_ROUND", f"round {r['round_id']} takes bundles at miner-hosted urls; this "
                                                f"version of niome submits bundles through Hugging Face only",
                           hint="wait for a round whose contract names bundle_transport: hf")

    # ------------------------------------------------------------------ pack
    def pack(self, r: dict, st: dict, file: Path) -> dict:
        file = Path(file)
        if not file.is_file():
            raise ConfigError("BUNDLE_NOT_FOUND", f"bundle file not found: {file}")
        if self._bundle_round(r):
            # The owner checks the manifest after decrypting: its hotkey must be ours, its nonce is the commit's.
            b = check_bundle(file, hotkey=self.hotkey, max_bytes=int(r["contract"]["bundle_max_bytes"]))
            bh, nonce = b["bundle_hash"], b["nonce"]
        else:
            bh = codec.file_hash(file)
            done = st.get("committed") or {}
            if done.get("bundle_hash") == bh and done.get("nonce"):
                nonce = done["nonce"]  # the committed bundle again (e.g. after a refused re-commit): same hash
            elif st.get("bundle_hash") == bh and st.get("nonce"):
                nonce = st["nonce"]
            else:
                nonce = secrets.token_hex(16)
        if st.get("bundle_hash") != bh:  # an encrypted file of another bundle is not this one's
            for k in ENC_KEYS:
                st.pop(k, None)
        st.update(bundle_hash=bh, nonce=nonce, commit_hash=codec.commit_hash(bh, self.hotkey, nonce),
                  file=str(file.resolve()))
        self._step(st, "packed")
        return st

    def _set_repo(self, r: dict, st: dict, repo: Optional[str]) -> None:
        """Bundle rounds take the Hugging Face repo of the encrypted bundle (default: the one `bundle upload`
        used for this bundle); other rounds none."""
        rid = r["round_id"]
        if not self._bundle_round(r):
            if repo:
                raise ConfigError("REPO_NOT_TAKEN", f"round {rid} takes no bundle", hint="drop --repo")
            return
        self._require_hf(r)
        repo = repo or (st.get("hf_repo") if st.get("enc_round") == rid else None)
        if not repo:
            raise ConfigError("REPO_REQUIRED", f"round {rid} takes bundles on Hugging Face: pass --repo "
                                               f"<namespace>/<repo>", hint=HF_HINT)
        try:
            codec.check_repo_id(repo)
        except codec.CodecError as e:
            raise ConfigError("BAD_REPO", str(e)) from None
        st["repo"] = repo

    async def _check_hosted(self, r: dict, st: dict, *, full: bool) -> dict:
        """Before paying: the repo must hold this bundle, encrypted for this round, where the owner looks for
        it, readable without a token (see the module doc)."""
        rid, repo = r["round_id"], st["repo"]
        path = codec.bundle_path(rid, self.hotkey, st["commit_hash"])
        limit = crypto.max_ciphertext_size(int(r["contract"]["bundle_max_bytes"]))
        known = st.get("cipher_hash") if st.get("enc_round") == rid else None

        def mismatch(what: str) -> Rejected:
            return Rejected("BUNDLE_MISMATCH", f"{repo}: {path} {what}; nothing was committed", hint=HF_HINT)

        try:
            meta = await asyncio.to_thread(hf.resolve, repo, path)
            if meta.size > limit:
                raise mismatch(f"has {meta.size} bytes, above the round's {limit}")
            if known and meta.sha256 is not None and not full:
                if meta.sha256 != known:
                    raise mismatch("is not the bundle you encrypted (sha256 differs)")
                return {"checked": "sha256", "via": "hub metadata", "source": str(meta.ref), "size_bytes": meta.size}
            with tempfile.TemporaryDirectory(prefix="niome-verify-") as tmp:
                got = await asyncio.to_thread(hf.download, repo, path, Path(tmp) / "bundle.enc", max_bytes=limit)
                header = None if known else crypto.read_header(Path(tmp) / "bundle.enc")
        except hf.HfError as e:
            if e.network:
                raise ChainFailure(e.code, f"Hugging Face: {e.message}", hint="re-run; nothing was committed") from None
            raise Rejected("BUNDLE_NOT_READABLE", f"cannot read {path} from {repo} without a token ({e.message})",
                           hint=f"the owner reads it anonymously: the repo must be public and hold the file. "
                                f"{HF_HINT}; nothing was committed") from None
        except crypto.CryptoError as e:
            raise mismatch(f"is not an encrypted bundle ({e.message})") from None
        if known:
            if got.sha256 != known:
                raise mismatch("is not the bundle you encrypted (sha256 differs)")
            return {"checked": "sha256", "via": "download", "source": str(got.ref), "size_bytes": got.size}
        if header.round_id != rid or header.pubkey != await round_key(r, self.chain, self.cfg):
            raise mismatch(f"is not encrypted for round {rid}'s key")
        return {"checked": "header", "via": "download", "source": str(got.ref), "size_bytes": got.size}

    # ------------------------------------------------------------------ pay
    async def pay(self, round_id: Optional[str] = None) -> dict:
        r = await self.contract(round_id)
        st = self.load_state(r["round_id"])
        out = await self._pay(r, st)
        return {"round_id": r["round_id"], "hotkey": self.hotkey, "coldkey": self.coldkey, **out,
                "state_file": str(self.state_path(r["round_id"]))}

    async def _pay(self, r: dict, st: dict) -> dict:
        if st.get("pay_ref"):
            return {"step": "pay", "paid": True, "pay_ref": st["pay_ref"], "source": "state", "changed": False}
        if not self.cfg.get("target"):
            raise ConfigError("TARGET_NOT_CONFIGURED", "no payment address (target) in your config",
                              hint="set `target` to the address the subnet publishes; the miner never pays an "
                                   "address taken from the owner API alone")
        fee = int(r["fee_rao"])
        cap = self.cfg.fee_rao
        if fee > cap:
            raise Rejected("FEE_ABOVE_CONFIG",
                           f"round {r['round_id']} asks {rao_to_tao_str(fee)} TAO, your config allows "
                           f"{rao_to_tao_str(cap)} TAO", hint="raise fee_tao in your config if the fee is right",
                           details={"fee_rao": fee, "config_fee_rao": cap})
        target = self.cfg.target  # contract() checked the API names the same address
        window_start = int(r["window_start"])

        if st.get("pay_started_block") is not None:
            started = int(st["pay_started_block"])
            found, watched = await self._unused_payments(r, since=started)
            found = [p for p in found if int(p["amount_rao"]) >= fee]
            if found:
                if self.dry_run:
                    return {"step": "pay", "paid": False, "dry_run": True, "would_recover": found[0]["ref"]}
                return self._record_payment(st, found[0], "recovered")
            if watched < started + IN_FLIGHT_BLOCKS:
                raise NotReady("PAYMENT_IN_FLIGHT",
                               f"a transfer started at block {started} may still land; the owner watcher is at "
                               f"{watched}. Re-run after block {started + IN_FLIGHT_BLOCKS}.",
                               hint="re-run the same command; it will not pay twice")
            log.info("transfer started at %d never landed; paying again", started)
            st.pop("pay_started_block", None)
            self.save_state(st)

        found, _ = await self._unused_payments(r, since=window_start)
        found = [p for p in found if int(p["amount_rao"]) >= fee]
        if found:
            p = found[0]
            if self.dry_run:  # no prompt in a dry run: report what a real run would offer
                return {"step": "pay", "paid": False, "dry_run": True, "would_reuse": p["ref"]}
            if self.ask(f"Unused payment {p['ref']} ({p['amount_tao']} TAO) from this coldkey found. Reuse it?"):
                return self._record_payment(st, p, "reused")

        block = await self.chain.block()
        self._require_open(r, block, margin=int(self.cfg.get("rounds.commit_margin_blocks")))
        plan = await self.chain.plan_transfer(self.wallet, target, fee)
        free = await self.chain.balance(self.coldkey)
        ed = await self.chain.existential_deposit()
        need = fee + int(plan.fee_rao or 0) + ed
        ctx = {"amount_rao": fee, "amount_tao": rao_to_tao_str(fee), "target": target,
               "target_label": r.get("contract", {}).get("target_label") or self.cfg.get("target_label"),
               "tx_fee_rao": plan.fee_rao, "free_rao": free, "existential_deposit_rao": ed, "needed_rao": need}
        if free < need:
            raise Rejected("INSUFFICIENT_BALANCE",
                           f"free balance {rao_to_tao_str(free)} TAO < fee + tx fee + existential deposit "
                           f"({rao_to_tao_str(need)} TAO)",
                           hint="the fee is paid from free TAO only: unstake first (btcli tx remove-stake)",
                           details=ctx)
        if not plan.ok:
            raise Rejected("POLICY_VIOLATION", "; ".join(plan.violations), details=ctx,
                           hint="the transfer breaks the spend policy; check fee_tao in your config")
        if self.dry_run:
            return {"step": "pay", "paid": False, "dry_run": True, "plan": plan.to_dict(), **ctx}
        self.confirm("pay", plan, ctx)
        self.chain.unlock_coldkey(self.wallet)  # a password prompt or wrong password happens before the marker
        # The prompts may have taken a while: anchor the marker (and the deadline check) to the
        # block now. The transfer's era starts at the finalized head when it is signed, right
        # after this, so it is dead once the chain is PAY_IN_FLIGHT_BLOCKS past this block.
        block = await self.chain.block()
        self._require_open(r, block, margin=int(self.cfg.get("rounds.commit_margin_blocks")))
        st["pay_started_block"] = block
        self.save_state(st)
        try:
            res = await self.chain.transfer(self.wallet, target, fee, max_spend_rao=cap + POLICY_MARGIN_RAO)
        except (ConfigError, Rejected):
            self._clear_marker(st)  # refused before anything was sent
            raise
        except ChainFailure as e:
            if e.code == "POLICY_VIOLATION":  # bt.PolicyError: refused before signing
                self._clear_marker(st)
                raise Rejected(e.code, f"transfer refused by the spend policy: {e.message}",
                               hint="check fee_tao in your config") from None
            raise  # outcome unknown: keep the marker
        landed = res.ok and res.block is not None and res.xt_index is not None
        if not landed:
            # ok without an extrinsic id: it may have landed; keep the marker so the next run looks for it.
            if not res.outcome_unknown and not res.ok:
                self._clear_marker(st)
            code = res.error_code or ("NO_EXTRINSIC_ID" if res.ok else "UNKNOWN")
            if code in ("INSUFFICIENT_BALANCE", "POLICY_VIOLATION"):
                raise Rejected(code, f"transfer rejected: {res.message}",
                               hint="the fee is paid from free TAO only: unstake first (btcli tx remove-stake)"
                               if code == "INSUFFICIENT_BALANCE" else "check fee_tao in your config")
            raise ChainFailure(code, f"transfer failed: {res.message}",
                               hint="re-run the same command; it checks for the payment before paying again")
        st.update(pay_ref=f"{res.block}-{res.xt_index}", pay_amount_rao=fee, pay_fee_rao=res.fee_rao,
                  pay_source="paid")
        st.pop("pay_started_block", None)
        self._step(st, "paid")
        self.save_state(st)
        return {"step": "pay", "paid": True, "pay_ref": st["pay_ref"], "source": "paid", "changed": True,
                "tx": res.to_dict()}

    async def _unused_payments(self, r: dict, *, since: int) -> tuple[list[dict], int]:
        data = await self.api.payments(coldkey=self.coldkey, unused=True, round_id=r["round_id"])
        mine = self._sibling_refs(r["round_id"])
        rows = [p for p in data.get("payments", [])
                if int(p["block"]) >= since and not p.get("used_by") and p["ref"] not in mine
                and not [h for h in p.get("referenced_by") or [] if h != self.hotkey]]
        return rows, int(data.get("watched_to", -1))

    def _sibling_refs(self, round_id: str) -> set[str]:
        """Pay refs recorded by other hotkeys' state files for this round on this machine."""
        d = self.state_path(round_id).parent
        out: set[str] = set()
        if d.is_dir():
            for f in d.glob("*.json"):
                if f.name == f"{self.hotkey}.json":
                    continue
                try:
                    ref = json.loads(f.read_text()).get("pay_ref")
                except (OSError, ValueError):
                    continue
                if ref:
                    out.add(ref)
        return out

    def _clear_marker(self, st: dict) -> None:
        if st.pop("pay_started_block", None) is not None:
            self.save_state(st)

    def _record_payment(self, st: dict, p: dict, source: str) -> dict:
        st.update(pay_ref=p["ref"], pay_amount_rao=int(p["amount_rao"]), pay_source=source)
        st.pop("pay_started_block", None)
        self._step(st, "paid")
        self.save_state(st)
        return {"step": "pay", "paid": True, "pay_ref": p["ref"], "source": source, "changed": True}

    # ------------------------------------------------------------------ commit
    async def commit(self, file: Path, round_id: Optional[str] = None, pay_ref: Optional[str] = None, *,
                     repo: Optional[str] = None, verify_full: bool = False) -> dict:
        r = await self.contract(round_id)
        st = self.load_state(r["round_id"])
        if pay_ref:
            try:
                codec.PayRef.parse(pay_ref)
            except codec.CodecError as e:
                raise ConfigError("BAD_REF", str(e)) from None
            st.update(pay_ref=pay_ref, pay_source="manual")
            self._step(st, "paid")
        self.pack(r, st, file)
        self._set_repo(r, st, repo)
        checked = {}
        if st.get("repo") and not self._committed(r, st):
            checked["bundle_check"] = await self._check_hosted(r, st, full=verify_full)
        self.save_state(st)
        out = await self._commit(r, st)
        return {"round_id": r["round_id"], "hotkey": self.hotkey, **out, **checked,
                "state_file": str(self.state_path(r["round_id"]))}

    async def _commit(self, r: dict, st: dict) -> dict:
        if not st.get("pay_ref"):
            raise NotReady("NOT_PAID", "no payment recorded for this round",
                           hint=f"niome miner pay --round {r['round_id']}")
        payload = self._payload(r, st)
        done = st.get("committed") or {}
        if done.get("payload") == payload:
            return {"step": "commit", "committed": True, "changed": False, "payload": payload,
                    "commit_block": done.get("block"), "commit_hash": st["commit_hash"], "pay_ref": st["pay_ref"]}
        on_chain = (await self.chain.commitments(self.cfg.netuid)).get(self.hotkey)
        prior = self._prior_commit(r, st, on_chain)
        # A repo update (bundle rounds: the committed bundle and payment in a new repo) counts until the
        # commit deadline + fetch grace; the owner fetches from the submission's latest repo. A commitment
        # equal to this payload is no earlier commit: it may be this one, landed after the deadline.
        repo_update = (prior is not None and st.get("repo") is not None and prior["payload"] != payload
                       and prior["commit_hash"] == st["commit_hash"])
        end = int(r["commit_deadline"]) + (self._grace(r) if repo_update else 0)
        # A crash after the commit landed but before the state was saved: the chain already has it.
        if on_chain and on_chain[1] == payload and int(on_chain[0]) <= end:
            if not self.dry_run:
                st["committed"] = {"block": int(on_chain[0]), "xt_index": None, "payload": payload,
                                   "commit_hash": st["commit_hash"], "pay_ref": st["pay_ref"],
                                   "bundle_hash": st["bundle_hash"], "nonce": st["nonce"]}
                self._step(st, "committed")
                self.save_state(st)
            return {"step": "commit", "committed": True, "changed": False, "source": "chain", "payload": payload,
                    "commit_block": int(on_chain[0]), "commit_hash": st["commit_hash"], "pay_ref": st["pay_ref"]}
        if prior is not None and not repo_update:
            self._refuse_recommit(st, prior)
        block = await self.chain.block()
        self._require_open(r, block, margin=int(self.cfg.get("rounds.commit_margin_blocks")), deadline=end)
        pre = await self._precheck(r, payload)
        plan = await self.chain.plan_commit(self.wallet, self.cfg.netuid, payload)
        ctx = {"payload": payload, "bytes": len(payload), "commit_deadline": end, "block": block,
               "precheck": pre.get("detail")}
        if self.dry_run:
            return {"step": "commit", "committed": False, "dry_run": True, "plan": plan.to_dict(), **ctx}
        self.confirm("commit", plan, ctx)
        res = await self.chain.commit(self.wallet, self.cfg.netuid, payload)
        if not res.ok:
            code = res.error_code or "UNKNOWN"
            if code in ("NOT_REGISTERED", "NOT_AUTHORIZED", "LIMIT_EXCEEDED", "DISABLED", "INVALID_ARGUMENT"):
                hints = {
                    "NOT_REGISTERED": f"register the hotkey on netuid {self.cfg.netuid} first "
                                      f"(btcli subnets register --netuid {self.cfg.netuid}), then re-run",
                    "LIMIT_EXCEEDED": "this hotkey used its commitment quota for the epoch; re-run next tempo",
                }
                raise Rejected(code, f"commit rejected: {res.message}",
                               hint=hints.get(code, "fix the cause above and re-run the same command; "
                                                    "the payment is kept"))
            raise ChainFailure(code, f"commit failed: {res.message}", hint="re-run the same command")
        if res.block is not None and res.block > end:
            # The owner only reads commits up to the deadline (repo updates: + fetch grace): this one does not count.
            st["late_commit"] = {"block": res.block, "xt_index": res.xt_index, "payload": payload}
            self.save_state(st)
            raise NotReady("COMMIT_LATE",
                           f"the commitment landed at block {res.block}, after the deadline {end}; "
                           f"it does not count for {r['round_id']}",
                           hint="the earlier commit, with its repo, stays your submission" if repo_update else
                           "a payment counts only in its round's window: this fee is spent unless the owner "
                           "cancels the round, in which case the next round accepts it",
                           details={"commit_block": res.block, "commit_deadline": end, "pay_ref": st["pay_ref"]})
        st["committed"] = {"block": res.block, "xt_index": res.xt_index, "payload": payload,
                           "commit_hash": st["commit_hash"], "pay_ref": st["pay_ref"],
                           "bundle_hash": st["bundle_hash"], "nonce": st["nonce"]}
        self._step(st, "committed")
        self.save_state(st)
        return {"step": "commit", "committed": True, "changed": True, "payload": payload,
                "commit_block": res.block, "commit_hash": st["commit_hash"], "pay_ref": st["pay_ref"],
                "tx": res.to_dict()}

    @staticmethod
    def _payload(r: dict, st: dict) -> str:
        return codec.encode(r["round_id"], st["commit_hash"], codec.PayRef.parse(st["pay_ref"]), st.get("repo"))

    def _committed(self, r: dict, st: dict) -> bool:
        """This exact commitment is already made (the state records it)."""
        return bool(st.get("pay_ref")) and (st.get("committed") or {}).get("payload") == self._payload(r, st)

    async def _precheck(self, r: dict, payload: str) -> dict:
        """Owner-side check of this commit against the commits so far; refuse on failure."""
        wait = float(self.cfg.get("miner.precheck_wait_seconds") or 0)
        poll = max(float(self.cfg.get("miner.precheck_poll_seconds") or 1), 0.1)
        until = time.monotonic() + wait
        while True:
            try:
                res = await self.api.precheck(r["round_id"], self.hotkey, payload)
            except ChainFailure as e:  # the owner API sheds load: wait within the same budget
                if e.code not in ("RATE_LIMITED", "PRECHECK_BUSY") or time.monotonic() + poll > until:
                    raise
                log.info("precheck: %s; retrying in %.0fs", e.message, poll)
                await asyncio.sleep(poll)
                continue
            if res.get("ok"):
                return res
            if not res.get("retry") or time.monotonic() + poll > until:
                break
            log.info("precheck: %s; retrying in %.0fs", res.get("detail"), poll)
            await asyncio.sleep(poll)
        reason = str(res.get("reason") or "PRECHECK_FAILED")
        msg = f"owner precheck refused the commit: {res.get('detail') or reason}"
        details = {k: res.get(k) for k in ("reason", "detail", "block", "finalized", "watched_to", "payload")}
        if res.get("retry"):
            raise NotReady(reason, msg, hint="the payment is not finalized yet; re-run the same command shortly",
                           details=details)
        raise Rejected(reason, msg, hint=PRECHECK_HINTS.get(reason, "nothing was committed; fix the cause above "
                                                                    "and re-run"), details=details)

    @staticmethod
    def _prior_commit(r: dict, st: dict, on_chain: Optional[tuple]) -> Optional[dict]:
        """This hotkey's commit in this round with the same pay ref, from the state or else the chain."""
        done = st.get("committed") or {}
        if done.get("pay_ref") == st["pay_ref"]:
            return {"block": done.get("block"), "commit_hash": done.get("commit_hash"), "payload": done.get("payload")}
        if on_chain and int(on_chain[0]) >= int(r.get("open_block") or 0):
            try:
                c = codec.decode(on_chain[1])
            except codec.CodecError:
                return None
            if c.round_id == r["round_id"] and str(c.pay_ref) == st["pay_ref"]:
                return {"block": int(on_chain[0]), "commit_hash": c.commit_hash, "payload": on_chain[1]}
        return None

    @staticmethod
    def _refuse_recommit(st: dict, prior: dict) -> None:
        """The owner binds a pay ref to this hotkey's first commit that names it: a re-commit
        with the same ref is ignored, so refuse it here instead of signing a dead commit."""
        raise Rejected("PAY_REF_ALREADY_COMMITTED",
                       f"this hotkey already committed with payment {st['pay_ref']} at block {prior['block']} "
                       f"(commit_hash {prior['commit_hash']}); a re-commit with the same payment is ignored",
                       hint="the first commit stays your submission. To submit another bundle, pay the fee "
                            "again and pass the new payment: niome miner commit FILE --pay-ref <block>-<xt>",
                       details={"pay_ref": st["pay_ref"], "committed_block": prior["block"],
                                "committed_hash": prior["commit_hash"], "new_hash": st["commit_hash"]})

    # ------------------------------------------------------------------ submit
    async def submit(self, file: Path, round_id: Optional[str] = None, *, repo: Optional[str] = None,
                     verify_full: bool = False) -> dict:
        """Everything from the bundle to the commit (bundle rounds): pack a source dir, encrypt and upload to
        `repo`, check the upload, pay, commit. Other rounds: hash FILE, pay, commit."""
        r = await self.contract(round_id)
        st = self.load_state(r["round_id"])
        steps: dict[str, Any] = {}
        with tempfile.TemporaryDirectory(prefix="niome-submit-") as tmp:
            tar = Path(file)
            if tar.is_dir():
                tar, steps["pack"] = self._pack_dir(r, tar, Path(tmp))
            self.pack(r, st, tar)
            self._set_repo(r, st, repo)
            if st.get("repo") and not self._committed(r, st):  # a re-run of a finished submit checks nothing
                steps.update(await self._ensure_uploaded(r, st, tar, full=verify_full))
            self.save_state(st)
            steps["pay"] = await self._pay(r, st)
            if self.dry_run and not st.get("pay_ref"):
                fields = f"{r['round_id']}|{st['commit_hash']}|<pay_block>-<pay_xt>"
                steps["commit"] = {"step": "commit", "skipped": "dry_run: no payment yet",
                                   "payload_preview": f"n2|{fields}|{st['repo']}" if st.get("repo")
                                   else f"n1|{fields}"}
            else:
                steps["commit"] = await self._commit(r, st)
        return {"round_id": r["round_id"], "hotkey": self.hotkey, "coldkey": self.coldkey,
                "bundle_hash": st["bundle_hash"], "commit_hash": st["commit_hash"], "steps": steps,
                "dry_run": self.dry_run, "state_file": str(self.state_path(r["round_id"]))}

    def _pack_dir(self, r: dict, src: Path, tmp: Path) -> tuple[Path, dict]:
        """Pack the bundle source dir `src` into <state dir>/<hotkey>.tar (a dry run: into `tmp`)."""
        if not self._bundle_round(r):
            raise ConfigError("NOT_A_FILE", f"{src} is a directory; round {r['round_id']} takes no bundle: pass "
                                            f"a file")
        if self.dry_run:
            out = part = tmp / "bundle.tar"
        else:
            out = self.state_path(r["round_id"]).with_suffix(".tar")
            out.parent.mkdir(parents=True, exist_ok=True)
            part = out.with_name(f".{out.name}.{secrets.token_hex(4)}.part")  # same dir: the rename is atomic
        try:
            packed = pack_bundle(src, part, hotkey=self.hotkey)
            if part != out:
                os.replace(part, out)
        finally:
            if part != out:
                part.unlink(missing_ok=True)
        return out, {"step": "pack", "bundle": str(out), "bundle_hash": packed["bundle_hash"],
                     "size_bytes": packed["size_bytes"]}

    # ------------------------------------------------------------------ encrypt
    async def encrypt(self, file: Path, out: Path, round_id: Optional[str] = None) -> dict:
        """`bundle encrypt`: encrypt the bundle to the round's signed key and record the file, so that
        `bundle upload` uploads exactly it and submit can check the repo holds it."""
        r = await self.contract(round_id)
        st = self.load_state(r["round_id"])
        self.pack(r, st, file)
        res = await encrypt_bundle(Path(file), Path(out), round_view=r, chain=self.chain, cfg=self.cfg)
        st.pop("hf_repo", None)  # an upload of an earlier encryption is not this file
        st.pop("hf_ref", None)
        st.update(enc_file=str(Path(out).resolve()), cipher_hash=res["cipher_hash"], enc_round=res["round_id"])
        self.save_state(st)
        return {**res, "hotkey": self.hotkey, "bundle_hash": st["bundle_hash"], "commit_hash": st["commit_hash"],
                "state_file": str(self.state_path(r["round_id"]))}

    # ------------------------------------------------------------------ upload
    async def upload(self, file: Path, repo_id: str, round_id: Optional[str] = None) -> dict:
        """`bundle upload`: encrypt the bundle to the round's signed key (or reuse the file `bundle encrypt`
        wrote for it) and upload it to the public repo `repo_id` (created if missing) at
        `codec.bundle_path(...)`, without paying or committing; submit and commit then use that repo."""
        r = await self.contract(round_id)
        rid = r["round_id"]
        if not self._bundle_round(r):
            raise Rejected("NOT_A_BUNDLE_ROUND", f"round {rid} takes no bundles", hint="submit without a bundle")
        self._require_hf(r)
        try:
            codec.check_repo_id(repo_id)
        except codec.CodecError as e:
            raise ConfigError("BAD_REPO", str(e)) from None
        st = self.load_state(rid)
        self.pack(r, st, file)
        out = await self._upload(r, st, Path(file), repo_id)
        self.save_state(st)
        return {"round_id": rid, "hotkey": self.hotkey, **out, "bundle_hash": st["bundle_hash"],
                "commit_hash": st["commit_hash"], "state_file": str(self.state_path(rid))}

    async def _upload(self, r: dict, st: dict, tar: Path, repo_id: str) -> dict:
        """Encrypt the packed bundle `tar` (or reuse `bundle encrypt`'s file) and upload it to `repo_id`; the
        state records the repo, the pinned file and the encrypted file's sha256. The caller saves the state."""
        rid = r["round_id"]
        path = codec.bundle_path(rid, self.hotkey, st["commit_hash"])
        with tempfile.TemporaryDirectory(prefix="niome-upload-") as tmp:
            enc = Path(st["enc_file"]) if st.get("enc_file") and st.get("enc_round") == rid else None
            if enc is None or not enc.is_file() or codec.file_hash(enc) != st.get("cipher_hash"):
                enc = Path(tmp) / "bundle.enc"
                res = await encrypt_bundle(tar, enc, round_view=r, chain=self.chain, cfg=self.cfg)
                st.pop("enc_file", None)  # encrypted into a temporary file: the Hub keeps it
                st.update(cipher_hash=res["cipher_hash"], enc_round=rid)
            size = enc.stat().st_size
            try:
                ref = await asyncio.to_thread(hf.upload, enc, repo_id, path,
                                              message=f"niome {rid} bundle {st['commit_hash'][:16]}")
            except hf.HfError as e:
                raise (ChainFailure if e.network else Rejected)(
                    e.code, f"upload to Hugging Face: {e.message}",
                    hint="check HF_TOKEN (or `hf auth login`): it needs write access to the repo") from None
        st.update(hf_repo=repo_id, hf_ref=str(ref))
        return {"step": "upload", "repo": repo_id, "path": path, "revision": ref.revision, "source": str(ref),
                "size_bytes": size, "cipher_hash": st["cipher_hash"]}

    async def _ensure_uploaded(self, r: dict, st: dict, tar: Path, *, full: bool) -> dict:
        """submit: upload the bundle to `st["repo"]` unless the repo already holds a valid file for it, then
        check it as the owner will read it. Returns the `upload` and `bundle_check` steps."""
        recorded = st.get("hf_repo") == st["repo"] and st.get("enc_round") == r["round_id"]
        try:
            check = await self._check_hosted(r, st, full=full)
            return {"upload": {"step": "upload", "uploaded": False, "reason": "the repo holds this bundle"},
                    "bundle_check": check}
        except Rejected as e:
            # Our own upload that the owner cannot read (private repo, file deleted): uploading again would
            # not help a private repo, so say so instead of sending the bundle again.
            if e.code not in ("BUNDLE_NOT_READABLE", "BUNDLE_MISMATCH") or (
                    recorded and e.code == "BUNDLE_NOT_READABLE"):
                raise
        if self.dry_run:
            return {"upload": {"step": "upload", "uploaded": False, "dry_run": True, "repo": st["repo"],
                               "path": codec.bundle_path(r["round_id"], self.hotkey, st["commit_hash"])}}
        up = await self._upload(r, st, tar, st["repo"])
        self.save_state(st)  # uploaded: a failed check or payment below must not upload it again
        return {"upload": {**up, "uploaded": True}, "bundle_check": await self._check_hosted(r, st, full=full)}

    # ------------------------------------------------------------------ status
    async def status(self, round_id: Optional[str] = None) -> dict:
        r = await self.api.round(round_id) if round_id else await self.api.current_round()
        rid = r["round_id"]
        local = self.load_state(rid) if self.state_path(rid).exists() else None
        try:
            remote = await self.api.submission(rid, self.hotkey)
        except NiomeError as e:
            remote = {"error": e.to_dict()}
        return {"round_id": rid, "round_phase": r.get("phase"), "commit_deadline": r.get("commit_deadline"),
                "hotkey": self.hotkey, "local": local, "owner": remote}

    async def results(self, round_id: Optional[str] = None) -> dict:
        """A published round's results (default: the latest closed round), from the owner API."""
        if round_id is None:
            closed = [x for x in (await self.api.rounds())["rounds"] if x["phase"] == "closed"]
            if not closed:
                raise NotReady("NOT_PUBLISHED", "no round has closed yet")
            round_id = closed[0]["round_id"]
        res = await self.api.results(round_id)
        return {"round_id": res["round_id"], "hotkey": self.hotkey, "tracks": res["tracks"]}
