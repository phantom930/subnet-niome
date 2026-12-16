"""`niome owner payments list|show`."""

from __future__ import annotations

from typing import Optional

import typer

from ..output import run, table
from .common import owner_env

app = typer.Typer(help="Fee payments recorded by the watcher.", no_args_is_help=True)


@app.command("list")
def list_(ctx: typer.Context, coldkey: Optional[str] = typer.Option(None, "--coldkey"),
          unused: bool = typer.Option(False, "--unused"),
          round_id: Optional[str] = typer.Option(None, "--round", help="only the round's payment window")) -> None:
    """Payments to the target."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            return svc.payments_view(coldkey=coldkey, unused=unused, round_id=round_id)

    run(ctx, "niome.owner.payments/1", call,
        lambda d: f"watched to block {d['watched_to']}\n"
                  + table(d["payments"], ["ref", "from_coldkey", "amount_tao", "used_by", "referenced_by"]))


@app.command()
def show(ctx: typer.Context, ref: str = typer.Argument(..., metavar="BLOCK-XT")) -> None:
    """What the watcher recorded for one extrinsic."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            return svc.payment_view(ref)

    run(ctx, "niome.owner.payment/1", call)
