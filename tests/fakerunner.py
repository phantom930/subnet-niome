"""A scripted runner for tests: it runs no container and records every step.

For each step, `FakeRunner` writes a one-line log and calls the first handler
whose key is a prefix of `step.name` (no match: exit 0). A handler returns an
exit code or a whole `StepResult`; it may write the step's outputs into the host
dirs of the step's writable mounts.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Callable

from niome_subnet.tasks.runner import Step, StepResult

Handler = Callable[[Step], "int | StepResult"]


class FakeRunner:
    def __init__(self, handlers: dict[str, Handler] | None = None):
        self.handlers = handlers or {}
        self.steps: list[Step] = []

    def run(self, step: Step, *, log_path: Path) -> StepResult:
        self.steps.append(step)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(f"fake run of {step.name}\n")
        handler = next((h for key, h in self.handlers.items() if step.name.startswith(key)), None)
        out = handler(step) if handler else 0
        return out if isinstance(out, StepResult) else StepResult(out, False, log_path)

    def image_id(self, ref: str) -> str:
        return "sha256:" + hashlib.sha256(ref.encode()).hexdigest()

    def remove_leftovers(self) -> int:
        return 0
