"""Task adapter interface (doc §6). The subnet core depends only on this.

An adapter prepares each track of a round (the evaluation data), checks
submitted weights, runs the baselines and the submissions, and scores them.
Long work (prepare, baselines, runs) is called from background jobs, so these
methods may block for hours; the owner node runs them in worker threads.

Bundle adapters (`requires_bundle`) take weights from an encrypted bundle the
miner hosts at a URL. The owner downloads and unpacks it into one read-only
directory per track, which is what `validate_submission` and `run_submission`
receive. Other adapters (the mock by default) get no weights.
"""

from __future__ import annotations

import inspect
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional, Protocol, runtime_checkable

from ..core.similarity import Sketch

GATE_ACCEPTED = "accepted"
GATE_BASELINE = "baseline"


@dataclass
class Verdict:
    """Result of `validate_submission`.

    ok=False means the weights are invalid (reason starts with VALIDATION_FAILED).
    An ok verdict of a bundle adapter carries the model's fingerprint, its sketch
    (for the near-copy gate against other submissions) and
    `details["stock_distance"]`: the exact distance to the nearest stock model of
    the pinned image (inf when beyond the gate's cutoff).
    """

    ok: bool
    reason: Optional[str] = None
    fingerprint: Optional[str] = None
    sketch: Optional[Sketch] = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class PreparedRound:
    round_id: str
    track: str
    workdir: Path
    eval_manifest: str  # hash of the evaluation manifest, published in the contract
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class TrackResult:
    """The subnet's stable result schema; adapters translate their reports into it."""

    name: str
    gate: str
    final: float
    ci95: tuple[float, float]
    reward_over_baseline: float
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["ci95"] = list(self.ci95)
        return d


@runtime_checkable
class TaskAdapter(Protocol):
    task_id: str
    version: str
    release: dict  # the task release the adapter pins (repo, branch, commit; a patch on top, if any)
    images: dict[str, str]  # container images as configured; prepare pins their IDs in the contract
    tracks: tuple[str, ...]
    requires_bundle: bool
    realism_gate_passed: bool

    def prepare_round(self, round_id: str, track: str, workdir: Path, seed_file: Optional[Path]) -> PreparedRound: ...
    # Read-only: the PreparedRound that prepare_round built for this round, from its contract entry.
    def load_prepared(self, round_id: str, track: str, workdir: Path, contract_track: dict) -> PreparedRound: ...
    def public_contract(self, prepared: PreparedRound) -> dict: ...
    def validate_submission(self, track: str, weights_dir: Optional[Path], *, salt: bytes) -> Verdict: ...
    def baselines(self, track: str) -> list[str]: ...  # the reward reference first
    def run_baselines(self, prepared: PreparedRound, track: str) -> None: ...
    def run_submission(self, prepared: PreparedRound, track: str, name: str, weights_dir: Optional[Path]) -> Path: ...
    def score(self, prepared: PreparedRound, track: str, names: list[str],
              dry_run: bool = False) -> list[TrackResult]: ...


def adapter_classes() -> dict[str, type]:
    """The task adapters of this build, by config name (`task.adapter`)."""
    from .mock import MockAdapter  # noqa: PLC0415
    from .uc04_v060.adapter import Uc04Adapter  # noqa: PLC0415

    return {"mock": MockAdapter, "uc04_v060": Uc04Adapter}


def load_adapter(name: str, **settings: Any) -> TaskAdapter:
    """Build an adapter, passing only the settings its constructor accepts."""
    classes = adapter_classes()
    cls = classes.get(name)
    if cls is None:
        from ..errors import ConfigError  # noqa: PLC0415

        raise ConfigError("ADAPTER_UNKNOWN", f"unknown task adapter {name!r} (this build has: {', '.join(classes)})")
    params = inspect.signature(cls.__init__).parameters
    return cls(**{k: v for k, v in settings.items() if k in params})
