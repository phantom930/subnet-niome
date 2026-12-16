"""`niome owner eval run|list|show|retry` (evaluation and its jobs) and `niome owner score`."""

from __future__ import annotations

from typing import Optional

import typer

from ..output import kv, run, table
from .common import WAIT_HELP, audit, owner_env, operator

app = typer.Typer(help="Evaluation through the task adapter, and the round jobs.", no_args_is_help=True)


@app.command("run")
def run_(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None),
         track: Optional[str] = typer.Option(None, "--track"),
         miner: Optional[str] = typer.Option(None, "--miner", help="only this submission's hotkey"),
         wait: bool = typer.Option(False, "--wait", help=WAIT_HELP)) -> None:
    """Run accepted submissions through the adapter. Without filters this moves the round to `evaluated`."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            if not st.dry_run:
                audit(db, "eval run", {"round_id": round_id, "track": track, "miner": miner})
            return await svc.evaluate_round(round_id, operator(), track=track, hotkey=miner, dry_run=st.dry_run,
                                            wait=wait or None)

    run(ctx, "niome.owner.eval/1", call)


@app.command("list")
def list_(ctx: typer.Context, round_id: Optional[str] = typer.Option(None, "--round"),
          kind: Optional[str] = typer.Option(None, "--kind", help="prepare|baseline|fetch|validate|run"),
          status: Optional[str] = typer.Option(None, "--status",
                                               help="queued|running|done|failed|cancelled")) -> None:
    """Jobs of a round (default: the current round) with their status and last error."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            return svc.jobs_view(round_id, kind=kind, status=status)

    run(ctx, "niome.owner.jobs/1", call,
        lambda d: f"round {d['round_id']}\n"
                  + table(d["jobs"], ["id", "kind", "track", "hotkey", "status", "attempts", "error"]))


@app.command()
def show(ctx: typer.Context, job_id: int = typer.Argument(..., metavar="JOB")) -> None:
    """One job: its key, status, attempts, error and result."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            return {"job": svc.job_view(job_id)}  # nested: a job's own "error" is not a CLI error

    run(ctx, "niome.owner.job/1", call)


@app.command()
def retry(ctx: typer.Context, job_id: int = typer.Argument(..., metavar="JOB")) -> None:
    """Queue a failed job again with a fresh attempt budget (once its cause is fixed)."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            if st.dry_run:
                return {"dry_run": True, "job": svc.job_view(job_id)}
            return {"job": svc.retry_job(job_id, operator())}

    run(ctx, "niome.owner.eval.retry/1", call)


def score(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None),
          track: Optional[str] = typer.Option(None, "--track", help="score this track only (no phase change)")) -> None:
    """Score every track, pick the king on the weighted total (§7), store the new vector.

    With --track, only that track is scored and its evaluation rows stored; the
    round stays `evaluated` and no king or vector changes until a full score."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            if not st.dry_run:
                audit(db, "score", {"round_id": round_id, "track": track})
            return await svc.score_round(round_id, operator(), dry_run=st.dry_run, track=track)

    def human(d: dict) -> str:
        decisions = d.get("decisions", [])
        king = next((x for x in decisions if x["track"] == "king"), None)
        rows = [{"hotkey": c["hotkey"], "total": c["total"], **c.get("finals", {}),
                 "king": "yes" if c.get("king") else ""} for c in (king or {}).get("contenders", [])]
        out = kv({k: d.get(k) for k in ("round_id", "phase", "changed", "shares")})
        if king is not None:
            w = king.get("winner") or {}
            out += f"\nking: {w.get('hotkey') or 'burn'} total {w.get('final')} ({king['reason']}); " \
                   f"stock total {king.get('stock_total')}"
            if rows:
                out += "\n" + table(rows, ["hotkey", "total", *king.get("track_shares", {}), "king"])
        return out

    run(ctx, "niome.owner.score/1", call, human)
