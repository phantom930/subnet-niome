"""`niome validator …`: copy the owner's signed weight vector (doc §8.2)."""

from __future__ import annotations

import asyncio
import contextlib
import signal

import typer

from ..core.chain import open_chain
from .confirm import make_confirm
from .output import CliState, kv, run, state, table, usage_error

app = typer.Typer(help="Validator: weight copier.", no_args_is_help=True)


def _copier(st: CliState, cfg, chain):
    from ..validator.copier import Copier

    return Copier(chain, cfg, st.wallet())


@app.command("run")
def run_loop(ctx: typer.Context) -> None:
    """Weight-copy loop (foreground; stops on SIGTERM)."""
    if state(ctx).dry_run:
        usage_error(state(ctx), "--dry-run is not supported by `validator run`; use `validator once --dry-run`")

    async def call(st, cfg):
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, stop.set)
        async with open_chain(cfg) as chain:
            await _copier(st, cfg, chain).run(stop)
        return {"stopped": True}

    run(ctx, "niome.validator.run/1", call)


@app.command()
def once(ctx: typer.Context, force: bool = typer.Option(False, "--force", help="set even if not due")) -> None:
    """One copy pass, for cron or debugging."""

    async def call(st, cfg):
        async with open_chain(cfg) as chain:
            confirm = None if st.yes else make_confirm(st)
            r = await _copier(st, cfg, chain).once(dry_run=st.dry_run, force=force, confirm=confirm)
            if r.get("tx") and not r.get("set"):  # the chain refused or the call failed: not a success
                r["_exit"] = 3 if (r["tx"].get("error_code") == "RATE_LIMITED") else 5
            return r

    run(ctx, "niome.validator.once/1", call)


@app.command()
def status(ctx: typer.Context) -> None:
    """Owner API reachable, last accepted seq/issued_block, staleness, own last set."""

    async def call(st, cfg):
        async with open_chain(cfg) as chain:
            return await _copier(st, cfg, chain).status()

    run(ctx, "niome.validator.status/1", call)


@app.command()
def fetch(ctx: typer.Context) -> None:
    """Fetch and verify the current vector without setting it."""

    async def call(st, cfg):
        async with open_chain(cfg) as chain:
            return await _copier(st, cfg, chain).fetch_view()

    run(ctx, "niome.validator.fetch/1", call)


@app.command()
def diff(ctx: typer.Context) -> None:
    """Own weight row on chain vs the API's current vector."""

    async def call(st, cfg):
        async with open_chain(cfg) as chain:
            return await _copier(st, cfg, chain).diff()

    def human(d: dict) -> str:
        head = kv({k: d[k] for k in ("block", "uid", "seq", "same", "chain_row_empty", "commit_reveal")})
        rows = [{"uid": u, "api": d["api"].get(u, 0.0), "chain": d["chain"].get(u, 0.0)}
                for u in sorted(set(d["api"]) | set(d["chain"]), key=int)]
        return head + "\n" + table(rows, ["uid", "api", "chain"])

    run(ctx, "niome.validator.diff/1", call, human)
