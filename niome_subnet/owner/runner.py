"""`niome owner serve …`: long-running owner services in one process.

- `api`      the owner API (uvicorn, same event loop)
- `watcher`  chain watcher
- `weights`  weight-setter (signs + publishes the vector, sets it on chain)
- `worker`   job worker (prepare, baseline, fetch, validate, run); one per owner DB (file lock)
- `all`      all of the above plus auto-advance of the round state machine

Runs in the foreground, logs to stderr, and stops cleanly on SIGTERM/SIGINT; running jobs get
`jobs.STOP_GRACE_S` to finish. When the worker cannot start (another process holds its lock), the
process stops with that error (NotReady WORKER_RUNNING).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from typing import Iterable

from ..config import Config
from ..core.chain import WalletRef, make_chain
from .api import create_app
from .db import Db
from .jobs import STOP_GRACE_S
from .service import OwnerService
from .watcher import Watcher
from .weight_setter import WeightSetter

log = logging.getLogger(__name__)

COMPONENTS = ("api", "watcher", "weights", "worker", "advance")


async def _advance_loop(service: OwnerService, stop: asyncio.Event, poll: float) -> None:
    while not stop.is_set():
        try:
            for step in await service.advance("auto"):
                log.info("auto: %s %s -> %s", step.get("step"), step.get("round_id"), step.get("phase"))
        except Exception as e:  # noqa: BLE001  (keep the daemon alive)
            log.warning("auto-advance failed: %s", e)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=poll)


async def serve(cfg: Config, wallet: WalletRef, components: Iterable[str]) -> int:
    comps = set(components)
    if "all" in comps:
        comps = set(COMPONENTS)
    if not cfg.get("rounds.auto_advance"):
        comps.discard("advance")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    db = Db(cfg.owner_db_path)
    chain = make_chain(cfg)
    service = OwnerService(db, chain, cfg)
    poll = float(cfg.get("owner.poll_seconds") or 1.0)
    tasks: list[asyncio.Task] = []
    server = None

    def _stop(*_a) -> None:
        log.info("stopping")
        stop.set()
        if server is not None:
            server.should_exit = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, _stop)

    try:
        if "weights" in comps:
            setter = WeightSetter(db, chain, cfg, wallet)
            setter.check_wallet()  # fail fast on a wrong wallet
            tasks.append(asyncio.create_task(setter.run(stop, poll), name="weights"))
        if "watcher" in comps:
            watcher = Watcher(db, chain, netuid=cfg.netuid, target=cfg.target,
                              start_block=cfg.get("owner.start_block"))
            tasks.append(asyncio.create_task(watcher.run(stop, poll), name="watcher"))
        if "worker" in comps:
            async def _worker() -> None:
                try:
                    await service.worker().run(stop, poll)
                finally:
                    stop.set()

            tasks.append(asyncio.create_task(_worker(), name="worker"))
        if "advance" in comps:
            tasks.append(asyncio.create_task(_advance_loop(service, stop, poll), name="advance"))
        if "api" in comps:
            import uvicorn  # noqa: PLC0415

            class _Server(uvicorn.Server):
                @contextlib.contextmanager
                def capture_signals(self):  # signals are handled by the runner
                    yield

            app = create_app(db, cfg, service, block_source=chain.block)
            ucfg = uvicorn.Config(app, host=str(cfg.get("owner.api_host")), port=int(cfg.get("owner.api_port")),
                                  log_level="warning", lifespan="off")
            server = _Server(ucfg)

            async def _api() -> None:
                await server.serve()
                stop.set()

            tasks.append(asyncio.create_task(_api(), name="api"))
        log.info("owner services running: %s (netuid %s)", ", ".join(sorted(comps)), cfg.netuid)
        await stop.wait()
        if server is not None:
            server.should_exit = True
        await asyncio.wait(tasks, timeout=STOP_GRACE_S + 10)
        for t in tasks:
            if not t.done():
                t.cancel()
        failed = [t for t in tasks if t.done() and not t.cancelled() and t.exception() is not None]
        for t in failed:
            log.error("%s stopped with: %s", t.get_name(), t.exception())
    finally:
        await chain.close()
        db.close()
    if failed:
        raise failed[0].exception()
    return 0
