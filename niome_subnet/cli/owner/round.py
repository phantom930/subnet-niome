"""`niome owner round create|prepare|open|verify|extend|cancel|close|status|list`, `niome owner publish` and
`niome owner keys show`. Admin commands only touch the DB."""

from __future__ import annotations

import json
from typing import Optional

import typer

from ..confirm import confirm_action
from ..output import kv, run, table
from .common import WAIT_HELP, audit, owner_env, operator

app = typer.Typer(help="Round state machine (admin).", no_args_is_help=True)
keys_app = typer.Typer(help="Round keys of bundle rounds (public part).", no_args_is_help=True)


@app.command()
def create(ctx: typer.Context,
           open_now: bool = typer.Option(False, "--open", help="open it right away: runs the prepare jobs in this "
                                                                "process first unless a worker is running"),
           wait: bool = typer.Option(False, "--wait", help=WAIT_HELP)) -> None:
    """Create the next round: fix the contract and queue each track's prepare job."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            if st.dry_run:
                latest = db.latest_round()
                return {"dry_run": True, "would_create_seq": (latest["seq"] + 1) if latest else 1}
            if open_now:
                confirm_action(st, f"create the next round and open it for {cfg.get('rounds.commit_blocks')} "
                                   f"blocks (fee {cfg.get('fee_tao')} TAO to {cfg.get('target')})")
            audit(db, "round create", {"open": open_now})
            if open_now:  # only the prepare jobs run here: the baselines are left to the worker or a later step
                out = await svc.create_round(operator(), wait=False)
                out["open"] = await svc.open_round(out["round_id"], operator(), wait=True)
            else:
                out = await svc.create_round(operator(), wait=wait or None)
            return out

    run(ctx, "niome.owner.round.create/1", call)


@app.command()
def prepare(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None),
            wait: bool = typer.Option(False, "--wait", help=WAIT_HELP)) -> None:
    """Queue each track's prepare (or, once prepared, baseline) job again where it failed."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            if st.dry_run:
                view = svc.jobs_view(round_id)
                return {"dry_run": True, "round_id": view["round_id"], "jobs": view["counts"]}
            return await svc.prepare_round(round_id, operator(), wait=wait or None)

    run(ctx, "niome.owner.round.prepare/1", call)


@app.command("open")
def open_(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None),
          wait: bool = typer.Option(False, "--wait", help="run the round's due prepare jobs in this process first "
                                                           "(always so with owner.worker.mode inline)")) -> None:
    """Open a created round: commit window = now .. now + rounds.commit_blocks."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            view = svc.round_view(round_id)
            if st.dry_run:
                return {"dry_run": True, "round_id": view["round_id"], "phase": view["phase"]}
            if view["phase"] == "created":
                confirm_action(st, f"open round {view['round_id']} for {cfg.get('rounds.commit_blocks')} blocks "
                                   f"(fee {view['fee_tao']} TAO to {view['target']})")
            audit(db, "round open", {"round_id": view["round_id"]})
            return await svc.open_round(view["round_id"], operator(), wait=wait or None)

    run(ctx, "niome.owner.round.open/1", call)


@app.command()
def verify(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None),
           wait: bool = typer.Option(False, "--wait", help=WAIT_HELP)) -> None:
    """Verify payments once the commit deadline is finalized (exit 3 before); in bundle rounds, then
    fetch and validate each accepted bundle (exit 3 until those jobs are done)."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            if not st.dry_run:
                audit(db, "round verify", {"round_id": round_id})
            return await svc.verify_round(round_id, operator(), dry_run=st.dry_run, wait=wait or None)

    def human(d: dict) -> str:
        head = kv({k: d.get(k) for k in ("round_id", "phase", "changed", "accepted", "rejected")})
        return head + ("\n" + table(d["submissions"], ["hotkey", "block", "pay_ref", "status", "reason"])
                       if d.get("submissions") else "")

    run(ctx, "niome.owner.round.verify/1", call, human)


@app.command()
def extend(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None, help="default: the current round"),
           blocks: Optional[int] = typer.Option(None, "--blocks", min=1, help="add N blocks to the commit window"),
           to_block: Optional[int] = typer.Option(None, "--to-block", help="move the commit deadline to block B"),
           reason: str = typer.Option("", "--reason", help="kept with the extension in the round contract")) -> None:
    """Extend the commit window of the open round (deadline only moves later, and only before it is reached)."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            preview = await svc.extend_round(round_id, operator(), blocks=blocks, to_block=to_block,
                                             reason=reason, dry_run=True)
            if st.dry_run:
                return preview
            confirm_action(st, f"extend round {preview['round_id']}: commit deadline "
                               f"{preview['old_commit_deadline']} -> {preview['commit_deadline']} "
                               f"(+{preview['blocks_added']} blocks, now block {preview['block']})")
            audit(db, "round extend", {"round_id": preview["round_id"], "to": preview["commit_deadline"],
                                       "reason": reason})
            return await svc.extend_round(preview["round_id"], operator(), to_block=preview["commit_deadline"],
                                          reason=reason)

    run(ctx, "niome.owner.round.extend/1", call)


@app.command()
def cancel(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None, help="default: the current round"),
           reason: str = typer.Option("", "--reason", help="kept in the round log")) -> None:
    """Cancel a round that is not scored yet: its fee payments carry over to the next round. Cannot be undone."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            preview = await svc.cancel_round(round_id, operator(), reason=reason, dry_run=True)
            if st.dry_run:
                return {**preview, "dry_run": True}
            if not preview.get("dry_run"):  # already closed or cancelled: only a pending key destroy is retried
                return await svc.cancel_round(preview["round_id"], operator(), reason=reason)
            note = (" (rounds.auto_create is on: a running `owner serve` creates the next round right away)"
                    if cfg.get("rounds.auto_create") else "")
            confirm_action(st, f"cancel round {preview['round_id']} (now {preview['from_phase']}, block "
                               f"{preview['block']}): it cannot be reopened; {preview['payments_released']} claimed "
                               f"fee payment(s) are released for the next round{note}")
            audit(db, "round cancel", {"round_id": preview["round_id"], "reason": reason})
            return await svc.cancel_round(preview["round_id"], operator(), reason=reason)

    run(ctx, "niome.owner.round.cancel/1", call)


@app.command()
def close(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None)) -> None:
    """Close a scored round."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            if st.dry_run:
                return {"dry_run": True, **{k: svc.round_view(round_id)[k] for k in ("round_id", "phase")}}
            audit(db, "round close", {"round_id": round_id})
            return await svc.close_round(round_id, operator())

    run(ctx, "niome.owner.round.close/1", call)


@app.command()
def status(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None)) -> None:
    """Round phase, deadlines, submission counts, transitions."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            block = await svc.chain.block()
            view = svc.round_view(round_id, block=block)
            view["watched_to"] = db.watched_to()
            view["transitions"] = [{"from": t["from_phase"], "to": t["to_phase"], "block": t["block"],
                                    "actor": t["actor"], "detail": json.loads(t["detail_json"] or "{}")}
                                   for t in db.transitions(view["round_id"])]
            return view

    def human(d: dict) -> str:
        keys = ("round_id", "phase", "commit_phase", "block", "watched_to", "window_start", "open_block",
                "commit_deadline", "close_block", "fee_tao", "submissions", "shares")
        return kv({k: d.get(k) for k in keys}) + "\n" + table(d["transitions"], ["from", "to", "block", "actor"])

    run(ctx, "niome.owner.round.status/1", call, human)


@app.command("list")
def list_(ctx: typer.Context, limit: int = typer.Option(50, "--limit")) -> None:
    """All rounds, newest first."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            return {"rounds": svc.round_list(limit)}

    run(ctx, "niome.owner.round.list/1", call,
        lambda d: table(d["rounds"], ["round_id", "phase", "open_block", "commit_deadline", "close_block", "fee_tao"]))


def publish(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None)) -> None:
    """Publish a closed round: results and the leaderboard become public on the owner API; no file is published."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            view = svc.round_view(round_id)
            if st.dry_run:
                return {"dry_run": True, **{k: view[k] for k in ("round_id", "phase", "published_at")}}
            if view["phase"] == "closed" and view["published_at"] is None:
                destroy = cfg.get("rounds.destroy_keys_after_publish") and db.round_secrets(view["round_id"])
                confirm_action(st, f"publish round {view['round_id']}: make its results public"
                                   f"{' and destroy its round key' if destroy else ''} (cannot be undone)")
            return await svc.publish_round(view["round_id"], operator())

    def human(d: dict) -> str:
        if d.get("dry_run"):
            return kv(d)
        return kv({k: d.get(k) for k in ("round_id", "published", "changed")})

    run(ctx, "niome.owner.publish/1", call, human)


@keys_app.command()
def show(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None)) -> None:
    """A round's encryption public key, the owner's signature over it and the seed's sha256."""

    async def call(st, cfg):
        async with owner_env(cfg) as (db, svc):
            return svc.keys_view(round_id)

    run(ctx, "niome.owner.keys/1", call)
