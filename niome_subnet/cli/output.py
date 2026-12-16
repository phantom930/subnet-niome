"""CLI plumbing: global state, running one service call, rendering, exit codes (doc §9.3).

- Tables and messages go to stdout, logs and prompts to stderr.
- With --json, stdout carries exactly one object with a `schema` field; errors
  are `{"error": {"code", "message", ...}}`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

import typer

from ..config import Config, load_config
from ..core.chain import WalletRef
from ..errors import EXIT_UNEXPECTED, EXIT_USAGE, NiomeError

log = logging.getLogger("niome")


@dataclass
class CliState:
    config_path: Optional[str] = None
    overrides: dict[str, Any] = field(default_factory=dict)
    json: bool = False
    yes: bool = False
    dry_run: bool = False
    verbosity: int = 0
    _cfg: Optional[Config] = None

    def config(self) -> Config:
        if self._cfg is None:
            self._cfg = load_config(self.config_path, self.overrides)
        return self._cfg

    def wallet(self) -> WalletRef:
        cfg = self.config()
        return WalletRef(cfg.wallet_name, cfg.wallet_hotkey, cfg.wallet_path)


def state(ctx: typer.Context) -> CliState:
    obj = ctx.find_root().obj
    if not isinstance(obj, CliState):
        obj = CliState()
        ctx.find_root().obj = obj
    return obj


def setup_logging(verbosity: int) -> None:
    env = os.environ.get("NIOME_LOG_LEVEL")
    if verbosity > 1:
        level = logging.DEBUG
    elif verbosity == 1:
        level = logging.INFO
    elif verbosity < 0:
        level = logging.ERROR
    elif env:
        level = getattr(logging, env.upper(), logging.WARNING)
    else:
        level = logging.WARNING
    logging.basicConfig(level=level, stream=sys.stderr, force=True,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "websockets", "bittensor", "asyncio"):
        logging.getLogger(noisy).setLevel(max(level, logging.WARNING))


# ------------------------------------------------------------------ rendering


def _fmt(v: Any) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.6g}"
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True, default=str)
    return str(v)


def table(rows: list[dict], cols: list[str]) -> str:
    if not rows:
        return "(none)"
    cells = [[_fmt(r.get(c)) for c in cols] for r in rows]
    widths = [max(len(c), *(len(row[i]) for row in cells)) for i, c in enumerate(cols)]
    lines = ["  ".join(c.ljust(w) for c, w in zip(cols, widths))]
    lines += ["  ".join(v.ljust(w) for v, w in zip(row, widths)) for row in cells]
    return "\n".join(lines)


def kv(data: dict, skip: tuple[str, ...] = ("schema",), indent: str = "") -> str:
    lines = []
    for k, v in data.items():
        if k in skip:
            continue
        if isinstance(v, dict) and v and all(not isinstance(x, (dict, list)) for x in v.values()) and len(v) <= 8:
            lines.append(f"{indent}{k}:")
            lines.append(kv(v, (), indent + "  "))
        elif isinstance(v, dict) and v:
            lines.append(f"{indent}{k}:")
            lines.append(kv(v, (), indent + "  "))
        else:
            lines.append(f"{indent}{k}: {_fmt(v)}")
    return "\n".join(lines)


def emit(st: CliState, schema: str, data: dict, human: Optional[Callable[[dict], str]] = None) -> None:
    if st.json:
        sys.stdout.write(json.dumps({"schema": schema, **data}, sort_keys=True, default=str) + "\n")
    else:
        sys.stdout.write((human(data) if human else kv(data)) + "\n")
    sys.stdout.flush()


def emit_error(st: CliState, err: NiomeError) -> None:
    if st.json:
        sys.stdout.write(json.dumps({"error": err.to_dict()}, sort_keys=True, default=str) + "\n")
        sys.stdout.flush()
    else:
        sys.stderr.write(f"error [{err.code}]: {err.message}\n")
        if err.hint:
            sys.stderr.write(f"hint: {err.hint}\n")


def run(ctx: typer.Context, schema: str, call: Callable[[CliState, Config], Awaitable[dict]],
        human: Optional[Callable[[dict], str]] = None) -> None:
    """Load config, await one service call, render it, map errors to exit codes."""
    st = state(ctx)
    try:
        cfg = st.config()
        data = asyncio.run(call(st, cfg))
    except NiomeError as e:
        emit_error(st, e)
        raise typer.Exit(e.exit_code) from None
    except typer.Exit:
        raise
    except KeyboardInterrupt:
        emit_error(st, NiomeError("INTERRUPTED", "interrupted"))
        raise typer.Exit(EXIT_UNEXPECTED) from None
    except Exception as e:  # noqa: BLE001
        log.debug("unexpected error", exc_info=True)
        emit_error(st, NiomeError("UNEXPECTED", f"{type(e).__name__}: {e}"))
        raise typer.Exit(EXIT_UNEXPECTED) from None
    code = data.pop("_exit", None) if isinstance(data, dict) else None
    emit(st, schema, data, human)
    if code:
        raise typer.Exit(int(code))


def usage_error(st: CliState, message: str) -> None:
    emit_error(st, NiomeError("USAGE", message, exit_code=EXIT_USAGE))
    raise typer.Exit(EXIT_USAGE)
