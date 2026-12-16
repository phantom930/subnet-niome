"""Publication of a closed round, and the public views of published rounds.

The views show published rounds only: before publication a round's results are `NotReady NOT_PUBLISHED`, and
the leaderboard leaves the round (and a champion it crowned) out.
"""

from __future__ import annotations

import json
import time

from ..config import Config
from ..core import rounds
from ..core.weights import KING
from ..errors import NotReady
from ..tasks.base import TaskAdapter
from .db import Db
from .secrets import RoundSecrets


def publish_round(db: Db, cfg: Config, adapter: TaskAdapter, secrets: RoundSecrets, r: dict, *,
                  block: int) -> dict:
    """Publish a closed round (idempotent: `changed` is False when it already was)."""
    rid = r["round_id"]
    if r["phase"] != rounds.CLOSED:
        raise NotReady("ROUND_NOT_CLOSED", f"round {rid} is {r['phase']}; only a closed round is published",
                       hint=f"niome owner round close {rid}")
    changed = r["published_at"] is None
    if changed:
        db.update_round(rid, published_at=time.time(), published_block=block)
    if cfg.get("rounds.destroy_keys_after_publish") and db.round_secrets(rid) is not None:
        secrets.destroy(rid)
    return {"round_id": rid, "published": True, "changed": changed}


def _published(db: Db, round_id: str) -> dict:
    r = db.round(round_id)
    if r is None or r["published_at"] is None:
        raise NotReady("NOT_PUBLISHED", f"round {round_id} is not published",
                       hint="results is public once the round is closed and published")
    return r


def results_view(db: Db, round_id: str) -> dict:
    """Per track: the baselines, then every submission by final score; and the round's king decision."""
    r = _published(db, round_id)
    decisions = {d["track"]: d for d in json.loads(db.policy_vector(round_id)["decisions_json"])}
    tracks = {}
    for t in json.loads(r["contract_json"])["tracks"]:
        baselines = [{"name": b["name"], "status": "scored", "gate": b["gate"], "final": b["final"],
                      "ci95": b["ci95"], "reward_over_baseline": b["reward_over_baseline"]}
                     for b in decisions[t].get("baselines", {}).values()]
        miners = [{"name": e["hotkey"], "status": e["status"], "gate": e["gate"], "final": e["final"],
                   "ci95": [e["ci_low"], e["ci_high"]] if e["ci_low"] is not None else None,
                   "reward_over_baseline": e["reward_over_baseline"]}
                  for e in db.evaluations(round_id, track=t)]
        miners.sort(key=lambda m: (m["final"] is None, -(m["final"] or 0.0)))
        tracks[t] = {"rows": baselines + miners, "decision": decisions[t]}
    return {"round_id": round_id, "king": decisions.get(KING), "tracks": tracks}


def leaderboard_view(db: Db, limit: int = 50) -> dict:
    """The current king, once the round that crowned it is published, and the shares of the latest published rounds."""
    c = db.champions().get(KING)
    king = ({"hotkey": c.hotkey, "total": c.final, "round_id": c.round_id, "won_round_seq": c.won_round_seq}
            if c is not None and db.round(c.round_id)["published_at"] is not None else None)
    published = db.q("SELECT r.round_id, p.shares_json FROM rounds r JOIN policy_vectors p ON p.round_id=r.round_id "
                     "WHERE r.published_at IS NOT NULL ORDER BY r.seq DESC LIMIT ?", (limit,))
    return {"king": king,
            "rounds": [{"round_id": p["round_id"], "shares": json.loads(p["shares_json"])} for p in published]}
