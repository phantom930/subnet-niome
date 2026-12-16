"""Duplicate and cap gates of a bundle round (plan §F, §G.7).

`apply_gates` decides every valid track of every submission, in chain order:
- DUPLICATE_STOCK: the adapter's exact distance to the stock model is <= eps;
- DUPLICATE_EARLIER: an equal fingerprint, or a sketch distance <= eps, to a prior (a model accepted on
  this track in an earlier scored round) or to a model that passed earlier in this round, by any hotkey;
- OVER_CAP: once `max_evaluated` (> 0) submissions with a passing track are counted, in chain order, the
  passing tracks of the later ones. Over-cap models still count as earlier models for the copy gate.
Sketch distances stop early above CUTOFF_FACTOR * eps; `details` stores such a distance as None (JSON null).

Pure functions over objects the service builds from its DB rows; sketch files are read through
`cached_sketch` (owner-written, so trusted, and loaded once per process).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

from ..core.similarity import Sketch, distance, load_sketch

DUPLICATE_STOCK = "DUPLICATE_STOCK"
DUPLICATE_EARLIER = "DUPLICATE_EARLIER"
OVER_CAP = "OVER_CAP"
CUTOFF_FACTOR = 10  # sketch distances are computed only up to 10 x eps (early exit)


@dataclass
class Candidate:
    hotkey: str
    track: str
    fingerprint: str
    stock_distance: float  # exact, from the adapter's verdict (inf beyond its cutoff)
    sketch: Sketch


@dataclass
class Prior:
    round_id: str
    hotkey: str
    fingerprint: str
    sketch: Sketch


@dataclass
class Decision:
    hotkey: str
    track: str
    gate: str | None  # None: passes (the evaluation is pending)
    details: dict  # private: {"distance": float | None, "nearest": {"kind": "stock"} or {"kind": "earlier", ...}}


_sketches: dict[str, Sketch] = {}


def cached_sketch(path: str) -> Sketch:
    """The sketch file at `path`, loaded once per process (never re-read: a path must not get new content)."""
    if path not in _sketches:
        _sketches[path] = load_sketch(Path(path))
    return _sketches[path]


def _nearest(c: Candidate, models: list[Prior], cutoff: float) -> tuple[float, dict]:
    """Distance to and reference of the model nearest to `c`: the stock model or one of `models`."""
    best, nearest = c.stock_distance, {"kind": "stock"}
    for m in models:
        d = 0.0 if m.fingerprint == c.fingerprint else distance(c.sketch, m.sketch, cutoff=min(best, cutoff))
        if d < best:
            best, nearest = d, {"kind": "earlier", "round_id": m.round_id, "hotkey": m.hotkey}
    return best, nearest


def apply_gates(candidates: list[Candidate], priors: dict[str, list[Prior]], *, round_id: str, eps: float,
                max_evaluated: int) -> list[Decision]:
    """One decision per candidate, in order. `candidates` in chain order; `priors` by track."""
    earlier = {track: list(models) for track, models in priors.items()}  # grows with this round's passes
    decisions = []
    for c in candidates:
        models = earlier.setdefault(c.track, [])
        if c.stock_distance <= eps:
            gate, dist, nearest = DUPLICATE_STOCK, c.stock_distance, {"kind": "stock"}
        else:
            dist, nearest = _nearest(c, models, CUTOFF_FACTOR * eps)
            gate = DUPLICATE_EARLIER if dist <= eps else None
        if gate is None:
            models.append(Prior(round_id, c.hotkey, c.fingerprint, c.sketch))
        details = {"distance": None if math.isinf(dist) else dist, "nearest": nearest}
        decisions.append(Decision(c.hotkey, c.track, gate, details))

    if max_evaluated > 0:
        passing = {d.hotkey for d in decisions if d.gate is None}
        counted = [hotkey for hotkey in dict.fromkeys(d.hotkey for d in decisions) if hotkey in passing]
        over = set(counted[max_evaluated:])
        for d in decisions:
            if d.gate is None and d.hotkey in over:
                d.gate = OVER_CAP
    return decisions
