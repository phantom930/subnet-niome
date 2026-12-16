"""Weights policy (doc §7) and the signed weight-vector document (doc §8.1). Pure logic.

One king for the whole subnet, chosen on a weighted total over the round's tracks:

    total = sum over tracks t of share_t * final_t     (share_t: the round contract's track share)

1. Eligible: on every track of the round the gate is "accepted" and final_t >= stock_t
   (stock DeepVariant, the track's reward reference; a missing track is a loss), and
   total > stock_total (the stock finals under the same formula).
2. With a king, only eligible submissions whose total beats the king's by more than MU
   count. Among those, the highest total wins; an exact tie goes to the earlier commit
   (block, then extrinsic index).
3. No new king this round: the current king keeps the crown. A king never expires.
4. The king's hotkey gets the whole weight. No king yet: everything goes to the burn
   hotkey (the subnet owner's hotkey, whose UID is the burn UID).
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Mapping, Optional

from .chain import MetagraphView

SCHEMA = "niome.weights/1"
MAX_DOC_BYTES = 256 * 1024
MAX_ENTRIES = 4096
EPS = 1e-12
KING = "king"  # the champions-table key of the one king


@dataclass
class Contender:
    hotkey: str
    final: float  # the weighted total
    commit_block: int
    commit_xt: int
    finals: dict[str, float] = field(default_factory=dict)  # per-track finals
    round_id: Optional[str] = None


@dataclass
class Champion:
    """The king. `final` is the total it won with; `track` is always KING."""
    track: str
    hotkey: str
    final: float
    commit_block: int
    commit_xt: int
    round_id: str
    won_round_seq: int
    ci_low: Optional[float] = None
    ci_high: Optional[float] = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class KingDecision:
    winner: Optional[Champion]
    reason: str
    best_total: Optional[float] = None
    contenders: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"track": KING, "winner": self.winner.to_dict() if self.winner else None,
                "reason": self.reason, "best_total": self.best_total, "contenders": self.contenders}


def total_score(finals: Mapping[str, Optional[float]], shares: Mapping[str, float]) -> float:
    """sum share_t * final_t over the round's tracks; a missing or non-finite final counts 0."""
    total = 0.0
    for t, s in shares.items():
        f = finals.get(t)
        if f is not None and math.isfinite(f):
            total += float(s) * float(f)
    return round(total, 12)  # no float noise in stored and shown totals


def is_eligible(gates: Mapping[str, Optional[str]], finals: Mapping[str, Optional[float]],
                stock: Mapping[str, float], shares: Mapping[str, float]) -> bool:
    """Accepted and no worse than stock on every track, and a total above the stock total."""
    for t in shares:
        f = finals.get(t)
        if gates.get(t) != "accepted" or f is None or not math.isfinite(f) or t not in stock:
            return False
        if f < stock[t] - EPS:
            return False
    return total_score(finals, shares) > total_score(stock, shares) + EPS


def decide_king(contenders: Iterable[Contender], king: Optional[Champion], *,
                round_id: str, round_seq: int, mu: float) -> KingDecision:
    """Pick this round's king among eligible contenders (see the module rules)."""
    ordered = sorted((c for c in contenders if math.isfinite(c.final)),
                     key=lambda c: (c.commit_block, c.commit_xt, c.hotkey))
    listing = ([{"hotkey": king.hotkey, "total": king.final, "commit_block": king.commit_block,
                 "commit_xt": king.commit_xt, "king": True}] if king else [])
    listing += [{"hotkey": c.hotkey, "total": c.final, "finals": dict(c.finals), "commit_block": c.commit_block,
                 "commit_xt": c.commit_xt, "king": False} for c in ordered]
    best_total = max([c.final for c in ordered] + ([king.final] if king else []), default=None)
    bar = king.final + mu + EPS if king else -math.inf
    pool = [c for c in ordered if c.final > bar]
    if pool:
        best = max(pool, key=lambda c: (c.final, -c.commit_block, -c.commit_xt))
        winner = Champion(track=KING, hotkey=best.hotkey, final=best.final, commit_block=best.commit_block,
                          commit_xt=best.commit_xt, round_id=round_id, won_round_seq=round_seq)
        reason = "challenger beat the king by more than MU" if king else "new king"
        return KingDecision(winner, reason, best_total, listing)
    if king:
        return KingDecision(king, "king kept the crown" if ordered else "king holds, no eligible challenger",
                            best_total, listing)
    return KingDecision(None, "no eligible submission", best_total, listing)


def king_shares(king: Optional[Champion], burn_hotkey: str) -> dict[str, float]:
    """{hotkey: share}: the king gets everything; no king burns."""
    return {(king.hotkey if king is not None else burn_hotkey): 1.0}


def to_uids(hotkey_shares: dict[str, float], mg: MetagraphView, *,
            burn_uid: Optional[int] = None) -> dict[int, float]:
    """Map hotkey shares to UIDs on the given metagraph; unregistered hotkeys go to burn."""
    if burn_uid is None:
        burn_uid = mg.owner_uid
    if burn_uid is None:
        raise ValueError("burn UID unknown: the owner hotkey is not in the metagraph")
    out: dict[int, float] = {}
    for hk, w in hotkey_shares.items():
        if w <= 0:
            continue
        n = mg.by_hotkey(hk)
        uid = n.uid if n is not None else burn_uid
        out[uid] = out.get(uid, 0.0) + float(w)
    if not out:
        out[burn_uid] = 1.0
    return out


def normalize(weights: dict[Any, float]) -> dict[Any, float]:
    total = sum(w for w in weights.values() if w > 0)
    if total <= 0:
        return {}
    return {k: w / total for k, w in weights.items() if w > 0}


# --------------------------------------------------------------------- vector doc


class VectorError(ValueError):
    pass


@dataclass
class VectorDoc:
    netuid: int
    mechid: int
    seq: int
    round_id: Optional[str]
    issued_block: int
    valid_until_block: int
    version_key: int
    weights: list[dict]  # [{"hotkey", "uid", "weight"}]

    def shares(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for e in self.weights:
            out[e["hotkey"]] = out.get(e["hotkey"], 0.0) + float(e["weight"])
        return out

    def to_json(self) -> dict:
        return {"schema": SCHEMA, "netuid": self.netuid, "mechid": self.mechid, "seq": self.seq,
                "round_id": self.round_id, "issued_block": self.issued_block,
                "valid_until_block": self.valid_until_block, "version_key": self.version_key,
                "weights": self.weights}

    def encode(self) -> bytes:
        """Canonical bytes: these exact bytes are signed and served."""
        return json.dumps(self.to_json(), sort_keys=True, separators=(",", ":")).encode("utf-8")


def build_doc(*, netuid: int, mechid: int, seq: int, round_id: Optional[str], issued_block: int,
              valid_for_blocks: int, version_key: int, hotkey_shares: dict[str, float],
              mg: Optional[MetagraphView]) -> VectorDoc:
    entries = []
    for hk in sorted(hotkey_shares):
        w = float(hotkey_shares[hk])
        if w <= 0:
            continue
        n = mg.by_hotkey(hk) if mg is not None else None
        entries.append({"hotkey": hk, "uid": n.uid if n is not None else None, "weight": round(w, 12)})
    return VectorDoc(netuid=netuid, mechid=mechid, seq=seq, round_id=round_id, issued_block=issued_block,
                     valid_until_block=issued_block + valid_for_blocks, version_key=version_key,
                     weights=entries)


def _int(d: dict, key: str, *, minimum: int = 0) -> int:
    v = d.get(key)
    if isinstance(v, bool) or not isinstance(v, int) or v < minimum:
        raise VectorError(f"{key} must be an integer >= {minimum}")
    return v


def parse_doc(raw: bytes) -> VectorDoc:
    """Strictly parse a served vector. Raises VectorError on any schema problem."""
    if len(raw) > MAX_DOC_BYTES:
        raise VectorError("document too large")
    try:
        d = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as e:
        raise VectorError(f"not JSON: {e}") from None
    if not isinstance(d, dict):
        raise VectorError("document must be an object")
    if d.get("schema") != SCHEMA:
        raise VectorError(f"schema must be {SCHEMA}")
    netuid = _int(d, "netuid")
    mechid = _int(d, "mechid")
    seq = _int(d, "seq", minimum=1)
    issued = _int(d, "issued_block")
    valid_until = _int(d, "valid_until_block")
    if valid_until < issued:
        raise VectorError("valid_until_block < issued_block")
    version_key = _int(d, "version_key")
    round_id = d.get("round_id")
    if round_id is not None and not isinstance(round_id, str):
        raise VectorError("round_id must be a string or null")
    ws = d.get("weights")
    if not isinstance(ws, list) or not ws or len(ws) > MAX_ENTRIES:
        raise VectorError("weights must be a non-empty list")
    entries = []
    total = 0.0
    for e in ws:
        if not isinstance(e, dict) or not isinstance(e.get("hotkey"), str) or not e["hotkey"]:
            raise VectorError("each weight needs a hotkey")
        w = e.get("weight")
        if isinstance(w, bool) or not isinstance(w, (int, float)) or not math.isfinite(w) or w < 0:
            raise VectorError("weight must be a finite number >= 0")
        uid = e.get("uid")
        if uid is not None and (isinstance(uid, bool) or not isinstance(uid, int) or uid < 0):
            raise VectorError("uid must be an integer or null")
        total += float(w)
        entries.append({"hotkey": e["hotkey"], "uid": uid, "weight": float(w)})
    if total <= 0:
        raise VectorError("weights sum to zero")
    return VectorDoc(netuid=netuid, mechid=mechid, seq=seq, round_id=round_id, issued_block=issued,
                     valid_until_block=valid_until, version_key=version_key, weights=entries)
