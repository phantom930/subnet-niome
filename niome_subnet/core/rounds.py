"""Round phases, allowed transitions and block deadlines (doc §3). Pure logic.

    created ──► open ──► verified ──► evaluated ──► scored ──► closed
       │          │          │            │            │
       └──────────┴──────────┴────────────┴────────────┴──► cancelled

`created`: the contract (and, in bundle rounds, the round key) is fixed; the
seed and the patient data are made only when evaluation starts, after verify.
`open` covers Open + Commit (phases 1–2): commits count from
`open_block` through `commit_deadline`. Each later phase is one service step.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from ..errors import NotReady

CREATED = "created"
OPEN = "open"
VERIFIED = "verified"
EVALUATED = "evaluated"
SCORED = "scored"
CLOSED = "closed"
CANCELLED = "cancelled"

ORDER = (CREATED, OPEN, VERIFIED, EVALUATED, SCORED, CLOSED)
TERMINAL = (CLOSED, CANCELLED)

TRANSITIONS: dict[str, tuple[str, ...]] = {
    CREATED: (OPEN, CANCELLED),
    OPEN: (VERIFIED, CANCELLED),
    VERIFIED: (EVALUATED, CANCELLED),
    EVALUATED: (SCORED, CANCELLED),
    SCORED: (CLOSED,),
    CLOSED: (),
    CANCELLED: (),
}


def can_transition(src: str, dst: str) -> bool:
    return dst in TRANSITIONS.get(src, ())


def reached(phase: str, target: str) -> bool:
    """True if `phase` is `target` or later on the main path (cancelled reaches nothing)."""
    if phase == CANCELLED or target == CANCELLED:
        return phase == target
    return ORDER.index(phase) >= ORDER.index(target)


def require_transition(round_id: str, src: str, dst: str) -> None:
    if not can_transition(src, dst):
        raise NotReady("WRONG_PHASE", f"round {round_id} is {src}; cannot move to {dst}",
                       details={"round_id": round_id, "phase": src, "wanted": dst})


@dataclass
class Deadlines:
    window_start: int
    open_block: int
    commit_deadline: int

    @classmethod
    def at_open(cls, *, window_start: int, open_block: int, commit_blocks: int) -> "Deadlines":
        if commit_blocks <= 0:
            raise ValueError("commit_blocks must be > 0")
        return cls(window_start=window_start, open_block=open_block,
                   commit_deadline=open_block + commit_blocks)

    def commit_open(self, block: int) -> bool:
        return self.open_block <= block <= self.commit_deadline

    def blocks_left(self, block: int) -> int:
        return self.commit_deadline - block

    def commit_closed(self, finalized_block: int) -> bool:
        """The deadline block is finalized, so the commit set can no longer change."""
        return finalized_block >= self.commit_deadline


def commit_phase(phase: str, open_block: Optional[int], commit_deadline: Optional[int], block: int) -> str:
    """Public label used by `round show`: phase plus whether commits are accepted now."""
    if phase != OPEN or open_block is None or commit_deadline is None:
        return phase
    if block < open_block:
        return "open:pending"
    if block <= commit_deadline:
        return "open:commit"
    return "open:deadline_passed"
