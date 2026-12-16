"""`niome owner weights preview|set`."""

from __future__ import annotations

from typing import Optional

import typer

from ...core.chain import WalletRef
from ...owner.weight_setter import WeightSetter
from ..confirm import make_confirm
from ..output import run
from .common import audit, owner_env

app = typer.Typer(help="Owner weights: preview the policy vector, set it on chain.", no_args_is_help=True)


@app.command()
def preview(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None)) -> None:
    """Hotkey shares, UID mapping and the SetWeights plan, without writing anything."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            p = await WeightSetter(db, svc.chain, cfg, st.wallet()).plan(round_id)
            p.pop("_plan", None)
            return p

    run(ctx, "niome.owner.weights.preview/1", call)


@app.command("set")
def set_(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None)) -> None:
    """Publish the signed vector and set it on chain now (plan preview + confirmation)."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            ws = WeightSetter(db, svc.chain, cfg, st.wallet())
            p = await ws.plan(round_id)
            plan = p.pop("_plan")
            if st.dry_run:
                return {"dry_run": True, **p}
            make_confirm(st)("set weights", plan, {"round_id": p["round_id"], "uids": p["uids"]})
            audit(db, "weights set", {"round_id": round_id})
            pub = await ws.publish(force=True)
            res = await ws.set_on_chain(force=True, round_id=round_id)
            out = {"published": pub, "chain": res}
            if not res.get("set"):
                out["_exit"] = 3 if res.get("reason") == "rate_limited" else 5
            return out

    run(ctx, "niome.owner.weights.set/1", call)
