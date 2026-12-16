"""`niome owner serve all|api|watcher|weights|worker`: long-running services (foreground, SIGTERM-clean)."""

from __future__ import annotations

import typer

from ..output import run, state, usage_error

app = typer.Typer(help="Long-running owner services.", no_args_is_help=True)


def _serve(ctx: typer.Context, components: list[str]) -> None:
    st = state(ctx)
    if st.dry_run:
        usage_error(st, "--dry-run is not supported by long-running services; preview with "
                        "`owner weights preview`, `owner round verify --dry-run`, `owner score --dry-run`")
    async def call(st, cfg):
        from ...owner.runner import serve

        await serve(cfg, st.wallet(), components)
        return {"stopped": True, "components": components}

    run(ctx, "niome.owner.serve/1", call)


@app.command("all")
def all_(ctx: typer.Context) -> None:
    """API + watcher + weight-setter + job worker + round auto-advance in one process."""
    _serve(ctx, ["all"])


@app.command()
def api(ctx: typer.Context) -> None:
    """Owner API only."""
    _serve(ctx, ["api"])


@app.command()
def watcher(ctx: typer.Context) -> None:
    """Chain watcher only."""
    _serve(ctx, ["watcher"])


@app.command()
def weights(ctx: typer.Context) -> None:
    """Weight-setter only."""
    _serve(ctx, ["weights"])


@app.command()
def worker(ctx: typer.Context) -> None:
    """Job worker only (one per owner DB)."""
    _serve(ctx, ["worker"])
