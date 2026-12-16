"""`niome miner …`: submit (pay → commit), pay, commit, status, results, bundle init|check|pack|encrypt|upload
(doc §4, §9.4)."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer

from ..core.chain import open_chain
from .confirm import make_ask, make_confirm
from .output import CliState, kv, run, state, table, usage_error

app = typer.Typer(help="Miner: pay the fee in free TAO and commit on chain.", no_args_is_help=True)
bundle_app = typer.Typer(help="Bundles for rounds that take them: init, check, pack, encrypt, upload.",
                         no_args_is_help=True)
app.add_typer(bundle_app, name="bundle")

REPO_HELP = ("public Hugging Face repo <namespace>/<repo> for the encrypted bundle (rounds that take bundles; "
             "created public if missing; default: the repo of the last upload)")
VERIFY_FULL_HELP = "download the uploaded file and compare its sha256 (default: the Hub's sha256 metadata)"


def _service(st: CliState, cfg, chain):
    from ..miner.submit import MinerService

    return MinerService(chain, cfg, st.wallet(), confirm=make_confirm(st), ask=make_ask(st), dry_run=st.dry_run)


def _hotkey(st: CliState, chain) -> str:
    return chain.wallet_addresses(st.wallet())[1]


def _no_dry_run(ctx: typer.Context, command: str) -> None:
    """`bundle init|pack|encrypt|upload` write files (upload: to Hugging Face), not the chain: `--dry-run`
    would have nothing to preview."""
    if state(ctx).dry_run:
        usage_error(state(ctx), f"--dry-run is not supported by `miner bundle {command}` (it writes files, not "
                                f"the chain); `miner bundle check` shows what a bundle would be")


@app.command()
def submit(ctx: typer.Context,
           file: Path = typer.Argument(..., help="bundle source dir or bundle tar in rounds that take bundles, "
                                                 "else any file"),
           round_id: Optional[str] = typer.Option(None, "--round", help="round id (default: current)"),
           repo: Optional[str] = typer.Option(None, "--repo", help=REPO_HELP),
           verify_full: bool = typer.Option(False, "--verify-full", help=VERIFY_FULL_HELP)) -> None:
    """Everything from the bundle to the commit: pack a bundle dir, encrypt it to the round key, upload it to
    the public Hugging Face --repo (skipped when the repo already holds it), check it as the owner will read
    it, pay the fee, commit the repo id. Rounds without bundles: hash FILE, pay, commit. Resumable; never
    pays or uploads twice."""

    async def call(st, cfg):
        async with open_chain(cfg) as chain:
            return await _service(st, cfg, chain).submit(file, round_id, repo=repo, verify_full=verify_full)

    run(ctx, "niome.miner.submit/1", call)


@app.command()
def pay(ctx: typer.Context, round_id: Optional[str] = typer.Option(None, "--round")) -> None:
    """Pay the round fee (free TAO transfer to the target), or reuse an unused payment."""

    async def call(st, cfg):
        async with open_chain(cfg) as chain:
            return await _service(st, cfg, chain).pay(round_id)

    run(ctx, "niome.miner.pay/1", call)


@app.command()
def commit(ctx: typer.Context, file: Path = typer.Argument(...),
           round_id: Optional[str] = typer.Option(None, "--round"),
           pay_ref: Optional[str] = typer.Option(None, "--pay-ref", help="BLOCK-XT of the payment to reference"),
           repo: Optional[str] = typer.Option(None, "--repo", help=REPO_HELP),
           verify_full: bool = typer.Option(False, "--verify-full", help=VERIFY_FULL_HELP)) -> None:
    """Commit `n1|round|commit_hash|pay_ref` (bundle rounds: `n2|…|<namespace>/<repo>`) on chain, signed by
    the hotkey.

    In a bundle round, the committed bundle and payment with a new --repo update the repo (until the
    commit deadline + the round's fetch grace). commit never uploads: the repo must already hold the
    bundle (niome miner submit, or bundle upload)."""

    async def call(st, cfg):
        async with open_chain(cfg) as chain:
            return await _service(st, cfg, chain).commit(file, round_id, pay_ref, repo=repo,
                                                         verify_full=verify_full)

    run(ctx, "niome.miner.commit/1", call)


def _status_human(d: dict) -> str:
    owner = d.get("owner") or {}
    local = d.get("local") or {}
    info = {"round_id": d["round_id"], "round_phase": d["round_phase"], "hotkey": d["hotkey"],
            "status": owner.get("status"), "reason": owner.get("reason"), "detail": owner.get("detail"),
            "pay_ref": owner.get("pay_ref") or local.get("pay_ref"), "commit_block": owner.get("block")}
    if local.get("repo") or owner.get("bundle"):
        bundle = owner.get("bundle") or {}
        info.update(repo=bundle.get("repo") or local.get("repo"), source=bundle.get("source"),
                    bundle=bundle.get("status"), bundle_attempts=bundle.get("attempts"),
                    bundle_error=bundle.get("last_error"))
    lines = [kv(info)]
    if owner.get("evaluations"):
        lines.append(table(owner["evaluations"], ["track", "status", "final", "gate", "reward_over_baseline"]))
    return "\n".join(lines)


@app.command()
def status(ctx: typer.Context, round_arg: Optional[str] = typer.Argument(None, metavar="[ROUND]"),
           round_id: Optional[str] = typer.Option(None, "--round", help="same as ROUND")) -> None:
    """Commitment, payment check and evaluation state from the owner API, plus local progress."""

    async def call(st, cfg):
        async with open_chain(cfg) as chain:
            return await _service(st, cfg, chain).status(round_arg or round_id)

    run(ctx, "niome.miner.status/1", call, _status_human)


def _results_human(d: dict) -> str:
    lines = [f"round_id: {d['round_id']}"]
    king = d.get("king") or {}
    w = king.get("winner") or {}
    lines.append(f"king: {w.get('hotkey') or 'burn'}{' (you)' if w.get('hotkey') == d['hotkey'] else ''} "
                 f"total {w.get('final')} ({king.get('reason')})")
    for track, res in d["tracks"].items():
        lines.append(f"{track}:")
        rows = [{**row, "name": row["name"] + (" (you)" if row["name"] == d["hotkey"] else "")}
                for row in res["rows"]]
        lines.append(table(rows, ["name", "status", "gate", "final", "ci95", "reward_over_baseline"]))
    return "\n".join(lines)


@app.command()
def results(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None, metavar="[ROUND]")) -> None:
    """A published round's results (default: the latest closed round): baselines, scores, gates, decisions."""

    async def call(st, cfg):
        async with open_chain(cfg) as chain:
            return await _service(st, cfg, chain).results(round_id)

    run(ctx, "niome.miner.results/1", call, _results_human)


@bundle_app.command("init")
def bundle_init(ctx: typer.Context, dir: Path = typer.Argument(..., help="bundle source dir"),
                tracks: Optional[list[str]] = typer.Option(None, "--track", help="track to include (repeat; "
                                                                                 "default: every track)"),
                stock: bool = typer.Option(False, "--stock", help="start each track from the stock DeepVariant "
                                                                  "checkpoint (needs Docker and task.images)")) -> None:
    """Write DIR/manifest.json for this wallet's hotkey with a fresh nonce. Each track's checkpoint goes in
    DIR/<track>/ (model.ckpt.data-00000-of-00001, model.ckpt.index); --stock puts the stock one there."""
    from ..core.bundle import MODEL_TYPES
    from ..miner.bundle import init_bundle

    _no_dry_run(ctx, "init")

    async def call(st, cfg):
        async with open_chain(cfg) as chain:
            return init_bundle(dir, _hotkey(st, chain), tracks or list(MODEL_TYPES), stock=stock,
                               images=cfg.get("task.images"))

    run(ctx, "niome.miner.bundle.init/1", call)


@bundle_app.command("check")
def bundle_check(ctx: typer.Context, path: Path = typer.Argument(..., help="bundle source dir or bundle tar")) -> None:
    """Run the owner's checks (manifest, hotkey = this wallet's, file names) and print the hashes. The size is
    checked against this config's task.bundle_max_bytes; submit applies the round contract's limit."""
    from ..miner.bundle import check_bundle

    async def call(st, cfg):
        async with open_chain(cfg) as chain:
            return check_bundle(path, hotkey=_hotkey(st, chain), max_bytes=cfg.bundle_max_bytes)

    run(ctx, "niome.miner.bundle.check/1", call)


@bundle_app.command("pack")
def bundle_pack(ctx: typer.Context, dir: Path = typer.Argument(..., help="bundle source dir"),
                out: Path = typer.Option(..., "-o", "--out", help="bundle tar to write")) -> None:
    """Write the deterministic bundle tar of DIR; print its bundle_hash and commit_hash."""
    from ..miner.bundle import pack_bundle

    _no_dry_run(ctx, "pack")

    async def call(st, cfg):
        async with open_chain(cfg) as chain:
            return pack_bundle(dir, out, hotkey=_hotkey(st, chain))

    run(ctx, "niome.miner.bundle.pack/1", call)


@bundle_app.command("encrypt")
def bundle_encrypt(ctx: typer.Context, file: Path = typer.Argument(..., help="bundle tar"),
                   out: Path = typer.Option(..., "-o", "--out", help="encrypted file to write (must not exist)"),
                   round_id: Optional[str] = typer.Option(None, "--round", help="round id (default: current)")) -> None:
    """Encrypt the bundle to the round's key once the chain shows the subnet owner signed it, into OUT.
    `bundle upload` encrypts by itself; it uploads OUT instead if this command wrote it for the bundle."""
    _no_dry_run(ctx, "encrypt")

    async def call(st, cfg):
        async with open_chain(cfg) as chain:
            return await _service(st, cfg, chain).encrypt(file, out, round_id)

    run(ctx, "niome.miner.bundle.encrypt/1", call)


@bundle_app.command("upload")
def bundle_upload(ctx: typer.Context, file: Path = typer.Argument(..., help="bundle tar"),
                  repo: str = typer.Option(..., "--repo", help="your Hugging Face repo <namespace>/<repo>; "
                                                              "created public if it does not exist"),
                  round_id: Optional[str] = typer.Option(None, "--round", help="round id (default: current)")) -> None:
    """Encrypt the bundle to the round's key (once the chain shows the subnet owner signed it) and upload it
    to the public Hugging Face repo at niome/<round>/<hotkey>/<commit_hash>.enc. Needs HF_TOKEN (or
    `hf auth login`) with write access. Then: niome miner submit FILE (it commits the repo id)."""
    _no_dry_run(ctx, "upload")

    async def call(st, cfg):
        async with open_chain(cfg) as chain:
            return await _service(st, cfg, chain).upload(file, repo, round_id)

    run(ctx, "niome.miner.bundle.upload/1", call)
