"""`niome owner …` command group (doc §9.2, §9.5)."""

from __future__ import annotations

import typer

from . import eval as eval_cli
from . import adapter, payments, round, serve, submissions, weights

app = typer.Typer(help="Owner node: rounds, submissions, payments, evaluation, weights, services.",
                  no_args_is_help=True)
app.add_typer(round.app, name="round")
app.add_typer(submissions.app, name="submissions")
app.add_typer(payments.app, name="payments")
app.add_typer(eval_cli.app, name="eval")
app.add_typer(weights.app, name="weights")
app.add_typer(serve.app, name="serve")
app.add_typer(round.keys_app, name="keys")
app.add_typer(adapter.app, name="adapter")
app.command("score")(eval_cli.score)
app.command("publish")(round.publish)
