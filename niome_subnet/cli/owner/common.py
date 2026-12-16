"""Shared helpers for owner commands: DB + chain + service, audit log, the `--wait` help."""

from __future__ import annotations

import contextlib
import getpass
from typing import AsyncIterator

from ...config import Config
from ...core.chain import open_chain
from ...owner.db import Db
from ...owner.service import OwnerService

WAIT_HELP = "run the round's due jobs in this process first (always so with owner.worker.mode inline)"


def operator() -> str:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001
        return "unknown"


@contextlib.asynccontextmanager
async def owner_env(cfg: Config) -> AsyncIterator[tuple[Db, OwnerService]]:
    db = Db(cfg.owner_db_path)
    try:
        async with open_chain(cfg) as chain:
            yield db, OwnerService(db, chain, cfg)
    finally:
        db.close()


def audit(db: Db, command: str, args: dict) -> None:
    db.audit(operator(), command, args)
