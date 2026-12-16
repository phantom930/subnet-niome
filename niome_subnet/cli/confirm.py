"""Plan preview and confirmation for chain writes and irreversible admin steps (doc §9.1.5).

Every chain write shows its plan (fee, effects, warnings) and runs only after a
"yes" at the prompt or `--yes`. `--dry-run` stops after the preview (the
services return before calling these). Without a terminal and without `--yes`
the command refuses with exit 2 instead of blocking.
"""

from __future__ import annotations

import sys
from typing import Callable

import typer

from ..config import rao_to_tao_str
from ..core.chain import PlanView
from ..errors import EXIT_USAGE, Declined, NiomeError
from .output import CliState


def _interactive() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def render_plan(kind: str, plan: PlanView, ctx: dict) -> str:
    lines = [f"── {kind}: {plan.summary}", f"   signer: {plan.signer} {plan.signer_address or ''}".rstrip()]
    if plan.fee_rao is not None:
        lines.append(f"   tx fee: {rao_to_tao_str(plan.fee_rao)} TAO")
    for k, v in ctx.items():
        if k.endswith("_tao") and isinstance(ctx.get(k[:-4] + "_rao"), int):
            continue  # shown once, from the _rao value
        if k.endswith("_rao") and isinstance(v, int):
            lines.append(f"   {k[:-4]}: {rao_to_tao_str(v)} TAO")
        else:
            lines.append(f"   {k}: {v}")
    for e in plan.effects:
        lines.append(f"   effect: {e}")
    for w in plan.warnings:
        lines.append(f"   warning: {w}")
    for v in plan.violations:
        lines.append(f"   VIOLATION: {v}")
    return "\n".join(lines)


def _prompt(st: CliState, question: str, default: bool) -> bool:
    if st.yes:
        return True
    if not _interactive():
        raise NiomeError("CONFIRMATION_REQUIRED", f"{question} (no terminal: pass --yes)", exit_code=EXIT_USAGE)
    return typer.confirm(question, default=default, err=True)


def make_confirm(st: CliState) -> Callable[[str, PlanView, dict], None]:
    def confirm(kind: str, plan: PlanView, ctx: dict) -> None:
        sys.stderr.write(render_plan(kind, plan, ctx) + "\n")
        try:
            ok = _prompt(st, f"Proceed with {kind}?", default=False)
        except (EOFError, typer.Abort):
            raise Declined() from None
        if not ok:
            raise Declined()

    return confirm


def make_ask(st: CliState) -> Callable[[str], bool]:
    def ask(question: str) -> bool:
        try:
            return _prompt(st, question, default=True)
        except (EOFError, typer.Abort):
            raise Declined() from None

    return ask


def confirm_action(st: CliState, summary: str) -> None:
    """Confirmation for an irreversible owner admin step that is not a chain write."""
    sys.stderr.write(f"── {summary}\n")
    try:
        ok = _prompt(st, "Proceed?", default=False)
    except (EOFError, typer.Abort):
        raise Declined() from None
    if not ok:
        raise Declined()
