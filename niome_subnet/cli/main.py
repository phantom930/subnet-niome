"""`niome` entry point: global options, config, version, public round queries.

Global options are accepted anywhere on the command line (`niome miner status --json`
works like `niome --json miner status`): `main()` moves them to the front.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional

import typer

from .. import __version__
from ..api_client import OwnerApi
from ..config import STARTER_CONFIG
from ..core.chain import sdk_version
from ..errors import EXIT_DECLINED, EXIT_USAGE, ConfigError
from . import miner as miner_cli
from . import validator as validator_cli
from .owner import app as owner_app
from .output import CliState, emit, kv, run, setup_logging, state, table

app = typer.Typer(name="niome", help="NIOME subnet CLI (chain-facing slice).", no_args_is_help=True,
                  add_completion=False, pretty_exceptions_enable=False)
config_app = typer.Typer(help="Configuration: init, show, validate.", no_args_is_help=True)
round_app = typer.Typer(help="Public round contract from the owner API.", no_args_is_help=True)
app.add_typer(config_app, name="config")
app.add_typer(round_app, name="round")
app.add_typer(miner_cli.app, name="miner")
app.add_typer(owner_app, name="owner")
app.add_typer(validator_cli.app, name="validator")

VALUE_OPTS = {"--config", "--network", "--netuid", "-w", "--wallet", "-H", "--hotkey", "--wallet-path", "--api"}
FLAG_OPTS = {"--json", "--yes", "-y", "--dry-run", "-v", "--verbose", "-q", "--quiet", "-vv"}


def normalize_argv(argv: list[str]) -> list[str]:
    """Move global options to the front so they work after the subcommand too."""
    front: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            rest.extend(argv[i:])
            break
        name = a.split("=", 1)[0]
        if name in VALUE_OPTS:
            if "=" in a:
                front.append(a)
            else:
                front.append(a)
                if i + 1 < len(argv):
                    front.append(argv[i + 1])
                    i += 1
        elif a in FLAG_OPTS:
            front.append(a)
        else:
            rest.append(a)
        i += 1
    return front + rest


@app.callback()
def _global(
    ctx: typer.Context,
    config: Optional[str] = typer.Option(None, "--config", help="subnet.yaml [env NIOME_CONFIG]"),
    network: Optional[str] = typer.Option(None, "--network", help="finney | test | local | ws://… [env BT_NETWORK]"),
    netuid: Optional[int] = typer.Option(None, "--netuid", help="subnet id [env NIOME_NETUID]"),
    wallet: Optional[str] = typer.Option(None, "-w", "--wallet", help="wallet name [env BT_WALLET]"),
    hotkey: Optional[str] = typer.Option(None, "-H", "--hotkey", help="hotkey name [env BT_WALLET_HOTKEY]"),
    wallet_path: Optional[str] = typer.Option(None, "--wallet-path", help="wallet folder [env BT_WALLET_PATH]"),
    api: Optional[str] = typer.Option(None, "--api", help="owner API URL [env NIOME_API]"),
    json_out: bool = typer.Option(False, "--json", help="one JSON object on stdout"),
    yes: bool = typer.Option(False, "--yes", "-y", help="skip confirmations"),
    dry_run: bool = typer.Option(False, "--dry-run", help="preview chain writes, change nothing"),
    verbose: int = typer.Option(0, "-v", "--verbose", count=True, help="more logs on stderr"),
    quiet: bool = typer.Option(False, "-q", "--quiet", help="errors only on stderr"),
) -> None:
    st = CliState(config_path=config, json=json_out, yes=yes, dry_run=dry_run,
                  verbosity=-1 if quiet else verbose,
                  overrides={"network": network, "netuid": netuid, "wallet.name": wallet,
                             "wallet.hotkey": hotkey, "wallet.path": wallet_path, "api_url": api})
    ctx.obj = st
    setup_logging(st.verbosity)


@app.command()
def version(ctx: typer.Context) -> None:
    """Subnet version, the task adapters of this build, bittensor SDK version."""
    from ..tasks.base import adapter_classes

    st = state(ctx)
    adapters = ", ".join(f"{name} {cls.version}" for name, cls in adapter_classes().items())
    emit(st, "niome.version/1", {"subnet": __version__, "adapter": adapters, "bittensor": sdk_version()})


@config_app.command("init")
def config_init(ctx: typer.Context, path: Path = typer.Argument(Path("config/subnet.yaml")),
                force: bool = typer.Option(False, "--force")) -> None:
    """Write a starter config."""
    st = state(ctx)
    if path.exists() and not force:
        from .output import emit_error

        emit_error(st, ConfigError("CONFIG_EXISTS", f"{path} exists (use --force)"))
        raise typer.Exit(EXIT_USAGE)
    if not st.dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(STARTER_CONFIG)
    emit(st, "niome.config.init/1", {"path": str(path), "written": not st.dry_run})


@config_app.command("show")
def config_show(ctx: typer.Context) -> None:
    """The merged config and where each value came from."""

    async def call(st: CliState, cfg):
        return {"path": str(cfg.path) if cfg.path else None, "values": cfg.describe()}

    def human(d: dict) -> str:
        rows = [{"key": k, "value": v["value"], "source": v["source"]} for k, v in d["values"].items()]
        return f"config file: {d['path'] or '(none)'}\n" + table(rows, ["key", "value", "source"])

    run(ctx, "niome.config/1", call, human)


@config_app.command("validate")
def config_validate(ctx: typer.Context) -> None:
    """Check the merged config; exit 2 on problems."""

    async def call(st: CliState, cfg):
        problems = cfg.validate()
        return {"valid": not problems, "problems": problems, "warnings": cfg.warnings(),
                "_exit": EXIT_USAGE if problems else 0}

    def human(d: dict) -> str:
        lines = [f"problem: {p}" for p in d["problems"]] + [f"warning: {w}" for w in d["warnings"]]
        return "\n".join((["config is valid"] if d["valid"] else []) + lines)

    run(ctx, "niome.config.validate/1", call, human)


def _round_human(d: dict) -> str:
    keys = ("round_id", "phase", "commit_phase", "block", "window_start", "open_block", "commit_deadline",
            "close_block", "fee_tao", "target", "submissions", "shares")
    out = kv({k: d.get(k) for k in keys if k in d})
    tracks = (d.get("contract") or {}).get("tracks") or {}
    if tracks:
        out += "\ntracks:\n" + table([{"track": t, **v} for t, v in tracks.items()],
                                     ["track", "share", "task", "version", "eval_manifest"])
    if d.get("extensions"):
        out += "\ncommit deadline extended:\n" + table(d["extensions"], ["from", "to", "blocks", "at_block", "reason"])
    return out


@round_app.command("show")
def round_show(ctx: typer.Context, round_id: Optional[str] = typer.Argument(None)) -> None:
    """Round contract: phase, deadlines, fee, task version."""

    async def call(st: CliState, cfg):
        api = OwnerApi(cfg.api_url)
        r = await (api.round(round_id) if round_id else api.current_round())
        r.pop("schema", None)
        return r

    run(ctx, "niome.round/1", call, _round_human)


@round_app.command("list")
def round_list(ctx: typer.Context, limit: int = typer.Option(20, "--limit")) -> None:
    """Recent rounds."""

    async def call(st: CliState, cfg):
        r = await OwnerApi(cfg.api_url).rounds(limit)
        return {"rounds": r.get("rounds", [])}

    run(ctx, "niome.round.list/1", call,
        lambda d: table(d["rounds"], ["round_id", "phase", "open_block", "commit_deadline", "close_block", "fee_tao"]))


def _click_exceptions():
    """Typer >= 0.20 bundles its own Click (typer._click); older versions use click."""
    try:
        from typer._click import exceptions  # noqa: PLC0415
    except ImportError:  # pragma: no cover
        from click import exceptions  # noqa: PLC0415
    return exceptions


def main(argv: Optional[list[str]] = None) -> None:
    exc = _click_exceptions()
    args = normalize_argv(list(sys.argv[1:] if argv is None else argv))
    try:
        rv = app(args=args, prog_name="niome", standalone_mode=False)
    except exc.UsageError as e:  # missing argument, unknown command or option, bad value
        if "--json" in args:
            sys.stdout.write(json.dumps({"error": {"code": "USAGE", "message": e.format_message()}},
                                        sort_keys=True) + "\n")
            sys.stdout.flush()
        else:
            e.show()
        sys.exit(EXIT_USAGE)
    except exc.ClickException as e:
        e.show()
        sys.exit(e.exit_code)
    except (typer.Abort, exc.Abort):
        sys.stderr.write("aborted\n")
        sys.exit(EXIT_DECLINED)
    sys.exit(rv if isinstance(rv, int) else 0)


if __name__ == "__main__":
    main()
