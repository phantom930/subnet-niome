#!/usr/bin/env python
"""End-to-end test on the docker localnet: one full round with assertions, run with
commit-reveal off and then on. Throwaway wallets and state in a temp folder.

Three miners and one validator:
- miner A pays and commits; the owner precheck refuses miner B's commit with A's
  payment ref and miner C's with a ref that points at no payment, so neither commits;
- after the deadline A is evaluated (checked through `niome miner status`);
- mock_scores.yaml makes A win short_read in the first round (long_read goes to
  the burn UID) and both tracks in the second, so the second round's weight rows
  differ from the first and must land through commit-reveal; each time the
  owner's weight row on chain equals the policy vector;
- `niome validator once` sets the same row and `niome validator diff` reports no
  difference;
- with the owner API stopped, the validator re-sets its last good vector;
- in the first round the owner extends the commit window (`owner round extend`), and
  miner A pays and commits only after the original deadline: it must still be scored;
- with --bundle --hf-repo <namespace>/<repo>, one more round takes encrypted bundles on
  Hugging Face (the mock adapter in bundle mode): both miners upload to that public repo
  (HF_TOKEN with write access; the owner reads it anonymously) and commit only the repo
  id, A's own weights are scored, B's copy of the stock model is gated DUPLICATE_STOCK,
  the n2 commitments are read back from the chain, and the round is published with its
  seed and its key destroyed.

Usage: scripts/e2e_localnet.sh [--commit-reveal off|on|both] [--bundle --hf-repo REPO] [--dir DIR] [--keep]
                                [--netuid N  (reuse a subnet that DIR/wallets' owner owns)]
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from niome_subnet.core.chain import BtChain  # noqa: E402

NIOME = str(ROOT / ".venv" / "bin" / "niome")
PY = str(ROOT / ".venv" / "bin" / "python")
CHECKS: list[tuple[str, bool, str]] = []


class E2EFail(Exception):
    pass


def say(msg: str) -> None:
    print(f"[e2e {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, ok, detail))
    say(f"{'PASS' if ok else 'FAIL'} {name}{(' — ' + detail) if detail and not ok else ''}")
    if not ok:
        raise E2EFail(f"{name}: {detail}")


def wait_until(what: str, fn, timeout: float = 240.0, every: float = 1.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = fn()
            if last:
                return last
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(every)
    raise E2EFail(f"timed out waiting for {what} (last: {last!r})")


class Env:
    def __init__(self, d: Path, port: int):
        self.d = d
        self.port = port
        self.cfg = d / "subnet.yaml"
        self.wallets = d / "wallets"
        self.serve: subprocess.Popen | None = None
        self.netuid: int | None = None

    def niome(self, *args: str, wallet: str, check_exit: int | None = 0) -> tuple[int, dict]:
        env = {**os.environ, "NIOME_CONFIG": str(self.cfg)}
        for k in ("BT_WALLET", "BT_WALLET_HOTKEY", "NIOME_HOME", "NIOME_API", "NIOME_NETUID", "BT_NETWORK"):
            env.pop(k, None)
        p = subprocess.run([NIOME, *args, "-w", wallet, "--json", "--yes"], capture_output=True, text=True,
                           env=env, timeout=300)
        try:
            out = json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else {}
        except (ValueError, IndexError):
            out = {"raw": p.stdout}
        if check_exit is not None and p.returncode != check_exit:
            raise E2EFail(f"niome {' '.join(args)} -w {wallet}: exit {p.returncode}\n{p.stdout}\n{p.stderr[-2000:]}")
        return p.returncode, out

    def start_owner(self) -> None:
        log = open(self.d / "serve.log", "a")
        env = {**os.environ, "NIOME_CONFIG": str(self.cfg)}
        self.serve = subprocess.Popen([NIOME, "owner", "serve", "all", "-w", "owner", "-v"], stdout=log,
                                      stderr=subprocess.STDOUT, env=env, cwd=self.d)
        wait_until("owner API", lambda: httpx.get(f"http://127.0.0.1:{self.port}/v1/health", timeout=2)
                   .status_code == 200, timeout=60)
        say(f"owner services up (pid {self.serve.pid})")

    def stop_owner(self) -> int:
        assert self.serve is not None
        self.serve.send_signal(signal.SIGTERM)
        try:
            code = self.serve.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.serve.kill()
            code = -9
        self.serve = None
        return code

    def chain_call(self, coro_fn):
        async def run():
            c = BtChain("local")
            try:
                return await coro_fn(c)
            finally:
                await c.close()
        return asyncio.run(run())


def setup(env: Env, commit_reveal: str, netuid: int | None) -> int:
    args = [PY, str(ROOT / "scripts" / "localnet_setup.py"), "--wallet-path", str(env.wallets), "--owner", "owner",
            "--miners", "minerA,minerB,minerC", "--validators", "validator", "--commit-reveal", commit_reveal,
            "--config", str(env.cfg), "--api-url", f"http://127.0.0.1:{env.port}"]
    if netuid is not None:
        args += ["--netuid", str(netuid), "--stake", "0"]
    p = subprocess.run(args, capture_output=True, text=True, timeout=900)
    (env.d / "setup.log").open("a").write(p.stdout + p.stderr)
    if p.returncode != 0:
        raise E2EFail(f"localnet_setup failed:\n{p.stdout[-3000:]}\n{p.stderr[-3000:]}")
    for line in p.stdout.splitlines():
        if line.startswith("NETUID="):
            return int(line.split("=", 1)[1])
    raise E2EFail("setup printed no NETUID")


def addresses(env: Env, name: str) -> tuple[str, str]:
    base = env.wallets / name
    ck = json.loads((base / "coldkeypub.txt").read_text())["ss58Address"]
    hk = json.loads((base / "hotkeys" / "default").read_text())["ss58Address"]
    return ck, hk


EXTEND_BLOCKS = 120  # 30 s at fast blocks: room for A's pay + commit and B's and C's commits


def run_round(env: Env, label: str, sweep: bool = False) -> None:
    """One full round. sweep=False: A wins short_read only (A 0.5, burn 0.5).
    sweep=True: A wins both tracks (A 1.0), so the weight rows must change from the
    previous round's 0.5/0.5 and the new rows have to go through commit-reveal when on."""
    say(f"=== round with commit-reveal {label} ({'A wins both tracks' if sweep else 'A wins short_read'}) ===")
    _, a_hk = addresses(env, "minerA")
    _, owner_hk = addresses(env, "owner")
    scores = {"short_read": 0.9, "long_read": 0.9} if sweep else {"short_read": 0.9}
    (env.d / "mock_scores.yaml").write_text(yaml.safe_dump({"*": {a_hk: scores}}))
    env.start_owner()
    _, created = env.niome("owner", "round", "create", wallet="owner")
    rid = created["round_id"]

    def opened():  # the worker runs the prepare jobs, then `serve all` opens the round
        _, r = env.niome("owner", "round", "status", rid, wallet="owner")
        return r if r.get("phase") == "open" else None

    deadline = wait_until(f"{rid} prepared and opened", opened, timeout=120, every=1)["commit_deadline"]
    say(f"opened {rid}, commit deadline {deadline}")
    orig_deadline = deadline
    if not sweep:
        # Round extension: the owner moves the deadline later while commits are open; miner A
        # then pays and commits only after the ORIGINAL deadline, inside the extension.
        _, ext = env.niome("owner", "round", "extend", rid, "--blocks", str(EXTEND_BLOCKS), "--reason", "e2e",
                           wallet="owner")
        deadline = orig_deadline + EXTEND_BLOCKS
        check(f"[{label}] owner extended the commit window by {EXTEND_BLOCKS} blocks",
              ext.get("changed") is True and ext["commit_deadline"] == deadline, json.dumps(ext))
        _, shown = env.niome("round", "show", rid, wallet="minerA")
        check(f"[{label}] miners see the extended deadline", shown["commit_deadline"] == deadline
              and shown["extensions"][0]["from"] == orig_deadline, json.dumps(shown.get("extensions")))
        wait_until(f"past the original deadline {orig_deadline}",
                   lambda: env.chain_call(lambda c: c.block()) > orig_deadline, timeout=120, every=1)

    bundle = env.d / "bundle.tar"
    bundle.write_bytes(os.urandom(4096))
    _, a = env.niome("miner", "submit", str(bundle), wallet="minerA")
    a_ref = a["steps"]["pay"]["pay_ref"]
    check(f"[{label}] miner A paid and committed", a["steps"]["commit"]["committed"] is True, json.dumps(a))
    if not sweep:
        check(f"[{label}] A committed after the original deadline", int(a_ref.split("-")[0]) > orig_deadline
              and a["steps"]["commit"]["commit_block"] > orig_deadline, json.dumps(a["steps"]["commit"]))
    blk, _ = a_ref.split("-")
    _, b = env.niome("miner", "commit", str(bundle), "--pay-ref", a_ref, wallet="minerB", check_exit=4)
    check(f"[{label}] precheck refused B: PAYMENT_WRONG_SENDER", b["error"]["code"] == "PAYMENT_WRONG_SENDER",
          json.dumps(b))
    _, c = env.niome("miner", "commit", str(bundle), "--pay-ref", f"{blk}-99", wallet="minerC", check_exit=4)
    check(f"[{label}] precheck refused C: PAYMENT_NOT_FOUND", c["error"]["code"] == "PAYMENT_NOT_FOUND",
          json.dumps(c))
    _, st = env.niome("miner", "status", wallet="minerA")
    check(f"[{label}] status before deadline is pending", st["owner"].get("status") == "pending", json.dumps(st))

    def closed():
        _, r = env.niome("owner", "round", "status", rid, wallet="owner")
        return r if r.get("phase") == "closed" else None

    wait_until(f"{rid} closed", closed, timeout=300, every=2)
    _, sa = env.niome("miner", "status", "--round", rid, wallet="minerA")
    check(f"[{label}] A evaluated and scored", sa["owner"]["status"] == "scored", json.dumps(sa["owner"]))
    evs = {e["track"]: e for e in sa["owner"]["evaluations"]}
    long_scored = evs.get("long_read", {}).get("status") == "scored"
    check(f"[{label}] A scored {'both tracks' if sweep else 'short_read only'}",
          evs.get("short_read", {}).get("status") == "scored" and long_scored == sweep, json.dumps(evs))

    _, prev = env.niome("owner", "weights", "preview", rid, wallet="owner")
    want_shares = {a_hk: 1.0} if sweep else {a_hk: 0.5, owner_hk: 0.5}
    check(f"[{label}] policy shares {want_shares}", prev["shares"] == want_shares, json.dumps(prev["shares"]))
    want = {int(k): v for k, v in prev["uids"].items()}
    burn_uid = prev["burn_uid"]
    if sweep:
        check(f"[{label}] no burn: uid {burn_uid} gets nothing", not want.get(burn_uid), json.dumps(want))
    else:
        check(f"[{label}] empty track goes to burn uid {burn_uid}", want.get(burn_uid) == 0.5, json.dumps(want))

    def owner_row():
        row = env.chain_call(lambda c: c.weights_row(env.netuid, burn_uid))
        same = row and set(row) == set(want) and all(abs(row[k] - want[k]) < 1e-3 for k in want)
        return row if same else None

    row = wait_until("owner weight row == policy vector", owner_row, timeout=300, every=2)
    check(f"[{label}] owner weight row on chain equals the policy vector", True, json.dumps(row))

    def copy_once():
        _, r = env.niome("validator", "once", wallet="validator")
        return r if r.get("set") else None

    r = wait_until("validator once sets weights", copy_once, timeout=180, every=3)
    check(f"[{label}] validator copied the API vector", r["source"] == "api" and r["weights"] == prev["uids"],
          json.dumps(r))

    def diff_same():
        _, d = env.niome("validator", "diff", wallet="validator")
        return d if d.get("same") else None

    d = wait_until("validator diff reports no difference", diff_same, timeout=300, every=3)
    check(f"[{label}] validator diff: no difference", d["same"] is True, json.dumps(d))

    code = env.stop_owner()
    check(f"[{label}] owner services stop cleanly on SIGTERM", code == 0, f"exit {code}")

    def fallback_once():
        _, r = env.niome("validator", "once", "--force", wallet="validator")
        return r if r.get("set") or r.get("source") != "last_good" else None

    r = wait_until("validator re-sets last good vector", fallback_once, timeout=180, every=3)
    check(f"[{label}] API down: validator re-set its last good vector",
          r.get("set") is True and r.get("source") == "last_good" and r["weights"] == prev["uids"], json.dumps(r))


def run_bundle_round(env: Env, label: str, repo: str) -> None:
    """A round of encrypted bundles on Hugging Face (both miners upload to `repo`): A's own weights, B's copy
    of the stock model."""
    from niome_subnet.core import codec
    from niome_subnet.core.bundle import CKPT_FILES
    from niome_subnet.tasks.mock import MOCK_STOCK_FILES

    say(f"=== bundle round ({label}, Hugging Face repo {repo}) ===")
    _, a_hk = addresses(env, "minerA")
    (env.d / "mock_scores.yaml").write_text(yaml.safe_dump({"*": {a_hk: {"short_read": 0.9}}}))
    cfg = yaml.safe_load(env.cfg.read_text())
    cfg["owner"]["mock_requires_bundle"] = True
    cfg["rounds"]["commit_blocks"] = 400  # two miners encrypt, upload, check the upload, pay and commit
    env.cfg.write_text(yaml.safe_dump(cfg, sort_keys=False))
    env.start_owner()
    _, created = env.niome("owner", "round", "create", wallet="owner")
    rid = created["round_id"]
    check(f"[{label}] the round takes bundles on Hugging Face", created["contract"]["requires_bundle"] is True
          and created["contract"]["bundle_transport"] == "hf"
          and created["contract"]["payload_format"].endswith("|<namespace>/<repo>"), json.dumps(created["contract"]))

    def opened():
        _, r = env.niome("owner", "round", "status", rid, wallet="owner")
        return r if r.get("phase") == "open" else None

    wait_until(f"{rid} prepared and opened", opened, timeout=120, every=1)
    for wallet, content in (("minerA", dict.fromkeys(CKPT_FILES, os.urandom(4096))), ("minerB", MOCK_STOCK_FILES)):
        src, tar = env.d / f"src-{wallet}", env.d / f"{wallet}.tar"
        env.niome("miner", "bundle", "init", str(src), "--track", "short_read", wallet=wallet)
        (src / "short_read").mkdir(exist_ok=True)
        for name, data in content.items():
            (src / "short_read" / name).write_bytes(data)
        env.niome("miner", "bundle", "pack", str(src), "-o", str(tar), wallet=wallet)
        _, up = env.niome("miner", "bundle", "upload", str(tar), "--repo", repo, wallet=wallet)
        _, hk = addresses(env, wallet)
        check(f"[{label}] {wallet} uploaded to {repo} at niome/<round>/<hotkey>/<commit_hash>.enc",
              up["path"] == codec.bundle_path(rid, hk, up["commit_hash"])
              and up["source"].startswith(f"hf://{repo}@"), json.dumps(up))
        _, sub = env.niome("miner", "submit", str(tar), wallet=wallet)
        commit = sub["steps"]["commit"]
        check(f"[{label}] {wallet} checked its upload and committed only the repo id",
              sub["steps"]["bundle_check"]["checked"] == "sha256" and commit["committed"] is True
              and commit["payload"].startswith("n2|") and commit["payload"].endswith(f"|{repo}"),
              json.dumps(sub))
        on_chain = env.chain_call(lambda c: c.commitments(env.netuid)).get(hk)
        check(f"[{label}] {wallet}'s n2 commitment reads back from chain storage",
              bool(on_chain) and on_chain[1] == commit["payload"], json.dumps(on_chain))

    def published():
        _, r = env.niome("owner", "round", "status", rid, wallet="owner")
        return r if r.get("published_at") else None

    wait_until(f"{rid} closed and published", published, timeout=400, every=2)
    _, sa = env.niome("miner", "status", "--round", rid, wallet="minerA")
    _, sb = env.niome("miner", "status", "--round", rid, wallet="minerB")
    ea, eb = sa["owner"]["evaluations"][0], sb["owner"]["evaluations"][0]
    check(f"[{label}] A's bundle fetched from Hugging Face, validated and scored",
          sa["owner"]["bundle"]["status"] == "ok" and ea["status"] == "scored"
          and sa["owner"]["bundle"]["source"].startswith(f"hf://{repo}@"), json.dumps(sa["owner"]))
    check(f"[{label}] B's stock copy gated DUPLICATE_STOCK", eb["gate"] == "DUPLICATE_STOCK",
          json.dumps(sb["owner"]))
    api = f"http://127.0.0.1:{env.port}/v1/rounds/{rid}"
    _, keys = env.niome("owner", "keys", "show", rid, wallet="owner")
    check(f"[{label}] the round key is destroyed", keys["key_destroyed_at"] is not None, json.dumps(keys))
    code = env.stop_owner()
    check(f"[{label}] owner services stop cleanly on SIGTERM", code == 0, f"exit {code}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--commit-reveal", choices=["off", "on", "both"], default="both")
    ap.add_argument("--dir", default=None)
    ap.add_argument("--port", type=int, default=18055)
    ap.add_argument("--keep", action="store_true", help="keep the temp folder")
    ap.add_argument("--bundle", action="store_true", help="then one round of encrypted bundles on Hugging Face")
    ap.add_argument("--hf-repo", default=None, help="--bundle: public Hugging Face repo <namespace>/<repo> the "
                                                    "miners upload to (HF_TOKEN needs write access)")
    ap.add_argument("--netuid", type=int, default=None,
                    help="reuse this subnet (its owner wallet in DIR/wallets) instead of registering one")
    args = ap.parse_args()
    if args.bundle and not args.hf_repo:
        ap.error("--bundle needs --hf-repo <namespace>/<repo> (and HF_TOKEN with write access to it)")

    d = Path(args.dir) if args.dir else Path(tempfile.mkdtemp(prefix="niome-e2e-"))
    d.mkdir(parents=True, exist_ok=True)
    env = Env(d, args.port)
    say(f"workdir {d}")
    cfg = yaml.safe_load((ROOT / "config" / "subnet.local.yaml").read_text())
    cfg.update(home=str(d / "home"), api_url=f"http://127.0.0.1:{args.port}")
    cfg["rounds"].update(auto_create=False, auto_advance=True, commit_blocks=160)
    cfg["owner"].update(api_port=args.port, mock_scores="mock_scores.yaml", rate_limit_per_minute=0)
    cfg["wallet"] = {"name": "default", "hotkey": "default", "path": str(env.wallets)}
    env.cfg.write_text(yaml.safe_dump(cfg, sort_keys=False))

    up = subprocess.run(["bash", str(ROOT / "scripts" / "localnet_up.sh")], capture_output=True, text=True)
    say(up.stdout.strip())
    if up.returncode != 0:
        print(up.stderr, file=sys.stderr)
        return 1

    modes = ["off", "on"] if args.commit_reveal == "both" else [args.commit_reveal]
    ok = True
    try:
        for i, mode in enumerate(modes):
            env.netuid = setup(env, mode, env.netuid if i else args.netuid)
            say(f"subnet {env.netuid} ready (commit-reveal {mode})")
            run_round(env, f"commit-reveal {mode}", sweep=i > 0)
        if args.bundle:
            run_bundle_round(env, f"commit-reveal {modes[-1]}", args.hf_repo)
    except E2EFail as e:
        ok = False
        say(f"FAILED: {e}")
    finally:
        if env.serve is not None:
            env.stop_owner()
    passed = sum(1 for _, k, _ in CHECKS if k)
    say(f"{passed}/{len(CHECKS)} checks passed{'' if ok else ' (stopped at first failure)'}")
    if ok and not args.keep and not args.dir:
        shutil.rmtree(d, ignore_errors=True)
    else:
        say(f"logs and state kept in {d}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
