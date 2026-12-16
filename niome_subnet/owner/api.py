"""Owner API (FastAPI): the public routes the chain flow needs (doc §5, §8.1).

    GET /v1/health
    GET /v1/rounds                          recent rounds
    GET /v1/rounds/current                  current round contract and phase
    GET /v1/rounds/{round_id}
    GET /v1/submissions/{round_id}/{hotkey} status of one submission
    POST /v1/submissions/precheck           {round_id, hotkey, payload}: would this commit pass verify now?
    GET /v1/payments?coldkey=&unused=1&round=   watcher-recorded fee payments
    GET /v1/weights/latest                  stored signed vector bytes + X-Niome-Signature
    GET /v1/rounds/{round_id}/results       per-track scores and decisions of a published round
    GET /v1/leaderboard                     the king and shares of the published rounds

Every route is public and read-only. The precheck is a POST only because it
takes a body; it writes nothing, and everything it reads (payments,
commitments) is public on chain, so it is not signed. A round's results are
409 NOT_PUBLISHED until the owner publishes it (`owner/publish.py`); no file is ever served.

Guards against bulk requests (all set under `owner.*`, 0 disables one):
- every route: `rate_limit_per_minute` per client IP;
- POST bodies: `max_body_bytes`, and a Content-Length is required;
- precheck, which reads the chain: `precheck_per_minute` per client IP and per
  hotkey, at most `precheck_concurrency` running at once (more get 503), and
  identical requests answered from a `precheck_cache_seconds` cache.
Refusals are 429/503 with a Retry-After header. The limiter tables are bounded:
idle keys are dropped, and past `limiter_max_keys` new clients are refused.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from typing import Awaitable, Callable, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from ..config import SS58_RE, Config
from ..core.codec import MAX_PAYLOAD_BYTES
from ..errors import NiomeError, NotReady
from . import publish
from .db import Db
from .service import OwnerService

SIGNATURE_HEADER = "X-Niome-Signature"
SIGNER_HEADER = "X-Niome-Signer"


WINDOW = 60.0


class RateLimiter:
    """Sliding one-minute window per key, with a bounded number of keys."""

    def __init__(self, per_minute: int, max_keys: int = 50_000):
        self.per_minute = per_minute
        self.max_keys = max_keys
        self.hits: dict[str, deque] = {}

    def retry_after(self, key: str) -> float:
        """0 if the request is allowed (and counted), else seconds until a slot frees."""
        if self.per_minute <= 0:
            return 0.0
        now = time.monotonic()
        q = self.hits.get(key)
        if q is None:
            if len(self.hits) >= self.max_keys:
                self._prune(now)
                if len(self.hits) >= self.max_keys:
                    return WINDOW  # many distinct clients at once: refuse new ones, keep memory bounded
            q = self.hits[key] = deque()
        while q and now - q[0] > WINDOW:
            q.popleft()
        if len(q) >= self.per_minute:
            return max(WINDOW - (now - q[0]), 1.0)
        q.append(now)
        return 0.0

    def allow(self, key: str) -> bool:
        return self.retry_after(key) == 0.0

    def _prune(self, now: float) -> None:
        for k in [k for k, q in self.hits.items() if not q or now - q[-1] > WINDOW]:
            del self.hits[k]


class TtlCache:
    """Small bounded cache for identical precheck requests."""

    def __init__(self, ttl: float, max_items: int = 10_000):
        self.ttl = ttl
        self.max_items = max_items
        self.items: dict[tuple, tuple[float, dict]] = {}

    def get(self, key: tuple) -> Optional[dict]:
        hit = self.items.get(key)
        if hit is None or hit[0] < time.monotonic():
            return None
        return hit[1]

    def put(self, key: tuple, value: dict) -> None:
        if self.ttl <= 0:
            return
        now = time.monotonic()
        if len(self.items) >= self.max_items:
            self.items = {k: v for k, v in self.items.items() if v[0] >= now}
            if len(self.items) >= self.max_items:
                self.items.clear()
        self.items[key] = (now + self.ttl, value)


class PrecheckBody(BaseModel):
    round_id: str = Field(max_length=16)
    hotkey: str = Field(max_length=64)
    payload: str = Field(max_length=MAX_PAYLOAD_BYTES)  # payloads are ASCII: one char per byte


def _err(status: int, code: str, message: str, *, retry_after: Optional[float] = None, **details) -> JSONResponse:
    body = {"error": {"code": code, "message": message}}
    if details:
        body["error"]["details"] = details
    headers = {"Retry-After": str(max(1, math.ceil(retry_after)))} if retry_after is not None else None
    return JSONResponse(body, status_code=status, headers=headers)


def _int(cfg: Config, key: str) -> int:
    return int(cfg.get(key) or 0)


def create_app(db: Db, cfg: Config, service: OwnerService,
               block_source: Optional[Callable[[], Awaitable[int]]] = None) -> FastAPI:
    app = FastAPI(title="NIOME owner API", version="0.1.0", docs_url=None, redoc_url=None)
    max_keys = _int(cfg, "owner.limiter_max_keys") or 50_000
    limiter = RateLimiter(_int(cfg, "owner.rate_limit_per_minute"), max_keys)
    pre_ip = RateLimiter(_int(cfg, "owner.precheck_per_minute"), max_keys)
    pre_hotkey = RateLimiter(_int(cfg, "owner.precheck_per_minute"), max_keys)
    pre_slots = _int(cfg, "owner.precheck_concurrency")
    pre_sem = asyncio.Semaphore(pre_slots) if pre_slots > 0 else None
    pre_cache = TtlCache(float(cfg.get("owner.precheck_cache_seconds") or 0))
    max_body = _int(cfg, "owner.max_body_bytes")

    def _ip(request: Request) -> str:
        return request.client.host if request.client else "?"

    @app.middleware("http")
    async def limit(request: Request, call_next):
        wait = limiter.retry_after(_ip(request))
        if wait:
            return _err(429, "RATE_LIMITED", "too many requests", retry_after=wait)
        if request.method in ("POST", "PUT", "PATCH") and max_body > 0:
            size = request.headers.get("content-length")
            if size is None or not size.isdigit():
                return _err(411, "LENGTH_REQUIRED", "a Content-Length header is required")
            if int(size) > max_body:
                return _err(413, "BODY_TOO_LARGE", f"request body over {max_body} bytes")
        return await call_next(request)

    @app.exception_handler(NiomeError)
    async def niome_error(_request: Request, exc: NiomeError):
        # NotReady comes from the published-round routes: NOT_PUBLISHED until the owner publishes the round.
        status = 409 if isinstance(exc, NotReady) else 404 if exc.code.endswith("NOT_FOUND") else 400
        return JSONResponse({"error": exc.to_dict()}, status_code=status)

    async def _block() -> Optional[int]:
        if block_source is None:
            return None
        try:
            return await block_source()
        except Exception:  # noqa: BLE001  (block is only a hint for the commit phase label)
            return None

    @app.get("/v1/health")
    async def health():
        pub = db.latest_published()
        return {"schema": "niome.health/1", "ok": True, "netuid": cfg.netuid, "watched_to": db.watched_to(),
                "latest_seq": pub["seq"] if pub else None}

    @app.get("/v1/rounds")
    async def rounds_list(limit: int = 50):
        return {"schema": "niome.round.list/1", "rounds": service.round_list(max(1, min(limit, 500)))}

    @app.get("/v1/rounds/current")
    async def round_current():
        if db.current_round() is None:
            return _err(404, "ROUND_NOT_FOUND", "no round yet")
        return {"schema": "niome.round/1", **service.round_view(None, block=await _block()),
                "watched_to": db.watched_to()}

    @app.get("/v1/rounds/{round_id}")
    async def round_get(round_id: str):
        return {"schema": "niome.round/1", **service.round_view(round_id, block=await _block()),
                "watched_to": db.watched_to()}

    @app.get("/v1/submissions/{round_id}/{hotkey}")
    async def submission(round_id: str, hotkey: str):
        return {"schema": "niome.submission/1", **service.submission_view(round_id, hotkey)}

    @app.post("/v1/submissions/precheck")
    async def precheck(body: PrecheckBody, request: Request):
        if not SS58_RE.fullmatch(body.hotkey):
            return _err(400, "BAD_HOTKEY", "hotkey is not an SS58 address")
        wait = pre_ip.retry_after(_ip(request)) or pre_hotkey.retry_after(body.hotkey)
        if wait:
            return _err(429, "RATE_LIMITED", "too many prechecks", retry_after=wait)
        key = (body.round_id, body.hotkey, body.payload)
        cached = pre_cache.get(key)
        if cached is not None:
            return cached
        if pre_sem is not None and pre_sem.locked():
            return _err(503, "PRECHECK_BUSY", "too many prechecks running; retry shortly", retry_after=2)
        if pre_sem is None:
            res = await service.precheck(body.round_id, body.hotkey, body.payload)
        else:
            async with pre_sem:
                res = await service.precheck(body.round_id, body.hotkey, body.payload)
        out = {"schema": "niome.precheck/1", **res}
        pre_cache.put(key, out)
        return out

    @app.get("/v1/payments")
    async def payments(coldkey: Optional[str] = None, unused: int = 0, round: Optional[str] = None):  # noqa: A002
        return {"schema": "niome.payments/1",
                **service.payments_view(coldkey=coldkey, unused=bool(unused), round_id=round)}

    @app.get("/v1/weights/latest")
    async def weights_latest():
        pub = db.latest_published()
        if pub is None:
            return _err(503, "NO_VECTOR", "no weight vector published yet")
        return Response(content=bytes(pub["vector_json"]), media_type="application/json",
                        headers={SIGNATURE_HEADER: pub["signature"], SIGNER_HEADER: cfg.owner_hotkey,
                                 "Cache-Control": "public, max-age=5"})

    @app.get("/v1/rounds/{round_id}/results")
    async def round_results(round_id: str):
        return {"schema": "niome.round.results/1", **publish.results_view(db, round_id)}

    @app.get("/v1/leaderboard")
    async def leaderboard(limit: int = 50):
        return {"schema": "niome.leaderboard/2", **publish.leaderboard_view(db, max(1, min(limit, 500)))}

    return app
