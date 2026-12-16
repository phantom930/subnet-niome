"""Payment verification (doc §5, payment-verifier). Pure logic, no I/O.

The watcher classifies every finalized extrinsic that touches the fee target
(`classify`) and stores the result. `verify` then checks a miner's pay ref
against that record. The node prunes state after ~256 blocks, so the record
the watcher wrote while the block was fresh is the source of truth.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Optional

from .chain import TRANSFER_CALLS, Extrinsic, account_of
from .codec import PayRef

# Rejection reasons, in the order they are checked.
OUTSIDE_WINDOW = "PAYMENT_OUTSIDE_WINDOW"
NOT_FINALIZED = "PAYMENT_NOT_FINALIZED"
NOT_FOUND = "PAYMENT_NOT_FOUND"
NOT_FREE_TAO_TRANSFER = "PAYMENT_NOT_FREE_TAO_TRANSFER"
FAILED = "PAYMENT_FAILED"
WRONG_TARGET = "PAYMENT_WRONG_TARGET"
TOO_SMALL = "PAYMENT_TOO_SMALL"
OWNER_UNKNOWN = "PAYMENT_OWNER_UNKNOWN"
WRONG_SENDER = "PAYMENT_WRONG_SENDER"
ALREADY_USED = "PAYMENT_ALREADY_USED"

REASONS = (OUTSIDE_WINDOW, NOT_FINALIZED, NOT_FOUND, NOT_FREE_TAO_TRANSFER, FAILED, WRONG_TARGET,
           TOO_SMALL, OWNER_UNKNOWN, WRONG_SENDER, ALREADY_USED)


@dataclass
class ExtrinsicRecord:
    """What the watcher stores for one signed extrinsic that touches the target."""

    block: int
    xt_index: int
    signer: str
    module: str
    function: str
    success: bool
    # Destination argument when the extrinsic is itself a Balances transfer call.
    dest: Optional[str]
    # Sum of Balances.Transfer events to the target sent from the signer.
    amount_rao: int

    @property
    def is_top_level_transfer(self) -> bool:
        return self.module == "Balances" and self.function in TRANSFER_CALLS

    @property
    def qualifies(self) -> bool:
        """A usable payment: top-level free-TAO transfer that succeeded and paid the target."""
        return self.is_top_level_transfer and self.success and self.amount_rao > 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Verdict:
    ok: bool
    reason: Optional[str] = None
    detail: str = ""

    def to_dict(self) -> dict:
        return {"ok": self.ok, "reason": self.reason, "detail": self.detail}


def classify(block: int, x: Extrinsic, target: str) -> Optional[ExtrinsicRecord]:
    """Return a record if this signed extrinsic touches the target, else None."""
    if not x.signer:
        return None
    to_target = 0
    touches = False
    for e in x.events:
        if e.module == "Balances" and e.name == "Transfer":
            to = account_of(e.attrs.get("to"))
            if to == target:
                touches = True
                if account_of(e.attrs.get("from")) == x.signer:
                    to_target += int(e.attrs.get("amount") or 0)
    dest = None
    if x.module == "Balances" and x.function in TRANSFER_CALLS:
        dest = account_of(x.args.get("dest"))
        if dest == target:
            touches = True
    if not touches:
        return None
    return ExtrinsicRecord(block=block, xt_index=x.index, signer=x.signer, module=x.module,
                           function=x.function, success=x.success, dest=dest, amount_rao=to_target)


def verify(ref: PayRef, *, record: Optional[ExtrinsicRecord], owner_coldkey: Optional[str],
           target: str, fee_rao: int, window_start: int, commit_deadline: int, watched_to: int,
           used_by: Optional[str], claimant: str) -> Verdict:
    """Check one pay ref. `claimant` is "<round_id>:<hotkey>"; reuse by the same claimant is fine."""
    if not (window_start <= ref.block <= commit_deadline):
        return Verdict(False, OUTSIDE_WINDOW,
                       f"pay block {ref.block} outside the round window {window_start}..{commit_deadline}")
    if ref.block > watched_to:
        return Verdict(False, NOT_FINALIZED, f"block {ref.block} not yet finalized and watched")
    if record is None:
        return Verdict(False, NOT_FOUND, f"no extrinsic touching the target at {ref}")
    if not record.is_top_level_transfer:
        return Verdict(False, NOT_FREE_TAO_TRANSFER,
                       f"{record.module}.{record.function} is not a top-level free-TAO transfer")
    if not record.success:
        return Verdict(False, FAILED, f"extrinsic {ref} failed on chain")
    if record.dest != target or record.amount_rao <= 0:
        return Verdict(False, WRONG_TARGET, f"extrinsic {ref} did not pay the target")
    if record.amount_rao < fee_rao:
        return Verdict(False, TOO_SMALL, f"paid {record.amount_rao} rao < fee {fee_rao} rao")
    if not owner_coldkey:
        return Verdict(False, OWNER_UNKNOWN, "cannot resolve the coldkey that owns the hotkey")
    if record.signer != owner_coldkey:
        return Verdict(False, WRONG_SENDER,
                       f"paid by {record.signer}, but the hotkey is owned by {owner_coldkey}")
    if used_by and used_by != claimant:
        return Verdict(False, ALREADY_USED, f"payment {ref} already used by {used_by}")
    return Verdict(True)
