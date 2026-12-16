"""`niome owner submissions list|show|reverify`."""

from __future__ import annotations

from typing import Optional

import typer

from ..output import kv, run, table
from .common import WAIT_HELP, owner_env, operator

app = typer.Typer(help="Submissions of a round.", no_args_is_help=True)


@app.command("list")
def list_(ctx: typer.Context, round_id: Optional[str] = typer.Option(None, "--round")) -> None:
    """Submissions with status and rejection reason."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            return svc.submissions(round_id)

    run(ctx, "niome.owner.submissions/1", call,
        lambda d: f"round {d['round_id']} ({d['phase']})\n"
                  + table(d["submissions"], ["hotkey", "block", "xt_index", "pay_ref", "status", "reason"]))


@app.command()
def show(ctx: typer.Context, hotkey: str, round_id: Optional[str] = typer.Option(None, "--round")) -> None:
    """One submission with its evaluations."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            return svc.submission_view(round_id, hotkey)

    def human(d: dict) -> str:
        evs = d.pop("evaluations", [])
        return kv(d) + ("\n" + table(evs, ["track", "status", "final", "gate", "reward_over_baseline"]) if evs else "")

    run(ctx, "niome.owner.submission/1", call, human)


@app.command()
def reverify(ctx: typer.Context, hotkey: str, round_id: Optional[str] = typer.Option(None, "--round"),
             wait: bool = typer.Option(False, "--wait", help=WAIT_HELP)) -> None:
    """Re-run the payment check for one submission (verified rounds only); in bundle rounds, a bundle that
    was not taken in is fetched again."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            return await svc.reverify(round_id, hotkey, operator(), dry_run=st.dry_run, wait=wait or None)

    run(ctx, "niome.owner.submissions.reverify/1", call)
