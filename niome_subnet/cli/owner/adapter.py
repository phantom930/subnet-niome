"""`niome owner adapter list|show|test`: the task adapter's identity, and an end-to-end run of uc04 on this host.

`test` builds the uc04 adapter from the `task.*` config with its own state dir (`<work>/state`) and container
scope, so it never touches the owner's rounds, and runs one track: prepare, baselines, then the test models
through validate_submission, run_submission and score, printing the time of each step.
"""

from __future__ import annotations

import math
import os
import secrets
import time
from pathlib import Path
from typing import Optional

import typer

from ...owner.service import make_adapter
from ...tasks.base import adapter_classes
from ...tasks.uc04_v060.adapter import Uc04Adapter, export_stock, perturb
from ..output import kv, run, state, table, usage_error

app = typer.Typer(help="Task adapters: identity and an end-to-end test of uc04.", no_args_is_help=True)

# Generated test models besides the stock export: (name, relative noise added to stock, a near copy of stock?).
PERTURBATIONS = (("perturb_1e-4", 1e-4, True), ("perturb_1e-2", 1e-2, False))


@app.command("list")
def list_(ctx: typer.Context) -> None:
    """The task adapters of this build; the configured one is marked."""

    async def call(st, cfg):
        return {"adapters": [{"name": name, "task": cls.task_id, "version": cls.version, "tracks": list(cls.tracks),
                              "configured": name == cfg.adapter_name} for name, cls in adapter_classes().items()]}

    run(ctx, "niome.owner.adapter.list/1", call,
        lambda d: table(d["adapters"], ["name", "task", "version", "tracks", "configured"]))


@app.command()
def show(ctx: typer.Context) -> None:
    """The configured adapter's identity, as round contracts record it."""

    async def call(st, cfg):
        a = make_adapter(cfg)
        return {"adapter": cfg.adapter_name, "task": a.task_id, "version": a.version, "release": a.release,
                "tracks": list(a.tracks), "images": a.images, "requires_bundle": a.requires_bundle,
                "realism_gate_passed": a.realism_gate_passed}

    run(ctx, "niome.owner.adapter.show/1", call)


@app.command()
def test(ctx: typer.Context,
         track: str = typer.Option(..., "--track", help="short_read or long_read"),
         work: Path = typer.Option(..., "--work",
                                   help="holds <round>/<track>/, state/ and models/; reused on a re-run"),
         round_id: str = typer.Option("dev", "--round", help="round dir name"),
         fresh_seed: bool = typer.Option(False, "--fresh-seed",
                                         help="production mode: a random seed (made once, <work>/<round>.seed) "
                                              "instead of the config's dev seed"),
         bundles: Optional[list[Path]] = typer.Option(None, "--bundle",
                                                      help="a track weights dir (model.ckpt.*) to test instead of "
                                                           "the generated models; repeatable")) -> None:
    """Run uc04 end to end: prepare, baselines, validate test models, run the non-copies, score (hours when cold).

    The generated models are the stock checkpoint exported from the DeepVariant image and two seeded perturbations
    of it. Expected: stock and 1e-4 within task.near_copy_eps of stock, 1e-2 beyond it. Exit 1 if one fails."""
    if state(ctx).dry_run:
        usage_error(state(ctx), "--dry-run is not supported by `owner adapter test` (it runs the containers)")
    if track not in Uc04Adapter.tracks:
        usage_error(state(ctx), f"--track must be one of {', '.join(Uc04Adapter.tracks)}")

    async def call(st, cfg):
        work_dir = work.resolve()
        adapter = make_adapter(cfg, "uc04_v060", state_dir=work_dir / "state", scope="niome-adapter-test",
                               tracks=(track,))
        eps = adapter.near_copy_eps
        timings: dict[str, float] = {}

        def timed(label: str, fn, *args, **kwargs):
            typer.echo(f"[adapter test] {label} ...", err=True)
            t0 = time.monotonic()
            out = fn(*args, **kwargs)
            timings[label] = round(time.monotonic() - t0, 1)
            typer.echo(f"[adapter test] {label}: {timings[label]} s", err=True)
            return out

        seed_file = None
        if fresh_seed:
            seed_file = work_dir / f"{round_id}.seed"
            if not seed_file.exists():  # kept, so a resumed test designs with the same seed
                work_dir.mkdir(parents=True, exist_ok=True)
                with os.fdopen(os.open(seed_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
                    f.write(secrets.token_hex(32) + "\n")
        prepared = timed("prepare", adapter.prepare_round, round_id, track, work_dir, seed_file)
        timed("baselines", adapter.run_baselines, prepared, track)

        models = [(f"bundle{i}", b.resolve(), None) for i, b in enumerate(bundles or [])]
        if not models:
            dv_image, model_type = prepared.extra["images"]["deepvariant"], adapter.MODEL_TYPES[track]
            stock = timed("export stock", export_stock, adapter.runner, dv_image, model_type,
                          work_dir / "models" / track / "stock").parent
            models = [("stock", stock, True)]
            for seed, (name, rel, near) in enumerate(PERTURBATIONS, start=1):
                ckpt = timed(f"perturb {rel:g}", perturb, adapter.runner, dv_image, model_type, stock, rel, seed,
                             work_dir / "models" / track / name)
                models.append((name, ckpt.parent, near))

        rows, accepted, failures = [], [], []
        for name, weights, near in models:
            v = timed(f"validate {name}", adapter.validate_submission, track, weights, salt=secrets.token_bytes(32))
            dist = v.details.get("stock_distance")
            is_copy = v.ok and dist <= eps
            rows.append({"name": name, "ok": v.ok, "reason": v.reason, "fingerprint": v.fingerprint,
                         # None: beyond the gate's cutoff (10 x eps)
                         "stock_distance": dist if dist is None or math.isfinite(dist) else None,
                         "near_copy": is_copy, "seconds": timings[f"validate {name}"]})
            if near is not None and (not v.ok or is_copy != near):
                failures.append(f"{name}: expected {'a' if near else 'no'} near copy of stock, got "
                                f"{v.reason or f'stock_distance {dist}'}")
            if v.ok and not is_copy:  # run under a name the weights fix: a re-run reuses only its own calls
                accepted.append(f"{name}_{v.fingerprint[:12]}")
                timed(f"run {name}", adapter.run_submission, prepared, track, accepted[-1], weights)
        results = timed("score", adapter.score, prepared, track, adapter.baselines(track) + accepted)
        out = {"track": track, "round_id": round_id, "workdir": str(prepared.workdir), "near_copy_eps": eps,
               "timings": timings, "models": rows, "results": [r.to_dict() for r in results], "failures": failures}
        if failures:
            out["_exit"] = 1
        return out

    def human(d: dict) -> str:
        models = [{**m, "fingerprint": (m["fingerprint"] or "")[:16]} for m in d["models"]]
        return "\n".join([
            kv({k: d[k] for k in ("track", "round_id", "workdir", "near_copy_eps", "timings")}),
            table(models, ["name", "ok", "stock_distance", "near_copy", "seconds", "fingerprint", "reason"]),
            table(d["results"], ["name", "gate", "final", "ci95", "reward_over_baseline"]),
            *([f"FAILED {f}" for f in d["failures"]] or ["all expectations met"])])

    run(ctx, "niome.owner.adapter.test/1", call, human)
