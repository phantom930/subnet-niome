"""Owner API guards against bulk requests: rate limits, body size, precheck concurrency and cache."""

from __future__ import annotations

import asyncio

import httpx

from niome_subnet.core.codec import MAX_PAYLOAD_BYTES
from niome_subnet.owner import api as api_mod
from niome_subnet.owner.api import RateLimiter, TtlCache, create_app

from .fakechain import fake_ss58

HK = fake_ss58("hk-guards")


def client(w, **owner) -> httpx.AsyncClient:
    cfg = w.cfg(**{f"owner.{k}": v for k, v in owner.items()})
    svc = w.service()
    app = create_app(w.db, cfg, svc, block_source=w.chain.block)
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://owner.test")
    c.svc = svc  # type: ignore[attr-defined]
    return c


def body(hotkey: str = HK, payload: str = "x") -> dict:
    return {"round_id": "r0001", "hotkey": hotkey, "payload": payload}


# ----------------------------------------------------------------------------- limiter / cache units
def test_rate_limiter_window_and_retry_after():
    rl = RateLimiter(2)
    assert rl.allow("a") and rl.allow("a")
    assert rl.retry_after("a") >= 1.0
    assert rl.allow("b")  # keys are independent


def test_rate_limiter_disabled():
    rl = RateLimiter(0)
    assert all(rl.allow("a") for _ in range(1000)) and rl.hits == {}


def test_rate_limiter_bounds_keys(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(api_mod.time, "monotonic", lambda: now[0])
    rl = RateLimiter(5, max_keys=3)
    for k in "abc":
        assert rl.allow(k)
    assert not rl.allow("d")  # table full of active clients: new client refused
    assert rl.allow("a")  # known clients still served
    now[0] += 61  # all idle: pruned on the next new key
    assert rl.allow("d") and set(rl.hits) == {"d"}


def test_ttl_cache_expires_and_is_bounded(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(api_mod.time, "monotonic", lambda: now[0])
    c = TtlCache(2.0, max_items=2)
    c.put(("a",), {"v": 1})
    assert c.get(("a",)) == {"v": 1}
    now[0] = 3.0
    assert c.get(("a",)) is None
    for k in "xyz":
        c.put((k,), {})
    assert len(c.items) <= 2
    assert TtlCache(0).get(("a",)) is None


# ----------------------------------------------------------------------------- HTTP guards
async def test_global_rate_limit_sends_retry_after(world):
    async with client(world, rate_limit_per_minute=2) as c:
        assert (await c.get("/v1/health")).status_code == 200
        assert (await c.get("/v1/health")).status_code == 200
        r = await c.get("/v1/health")
        assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"
        assert int(r.headers["Retry-After"]) >= 1


async def test_precheck_limited_per_hotkey_and_per_ip(world):
    async with client(world, precheck_per_minute=2) as c:
        for _ in range(2):
            assert (await c.post("/v1/submissions/precheck", json=body())).status_code != 429
        r = await c.post("/v1/submissions/precheck", json=body())
        assert r.status_code == 429 and "Retry-After" in r.headers
        # Another hotkey from the same IP: the per-IP budget is spent too.
        r = await c.post("/v1/submissions/precheck", json=body(fake_ss58("hk-other")))
        assert r.status_code == 429
        # Other routes are not charged to the precheck budget.
        assert (await c.get("/v1/health")).status_code == 200


async def test_body_size_and_length_required(world):
    async with client(world, max_body_bytes=200) as c:
        r = await c.post("/v1/submissions/precheck", json=body(payload="y" * 300))
        assert r.status_code == 413 and r.json()["error"]["code"] == "BODY_TOO_LARGE"

        async def chunks():
            yield b'{"round_id": "r0001"}'
        r = await c.post("/v1/submissions/precheck", content=chunks(),
                         headers={"content-type": "application/json"})
        assert r.status_code == 411


async def test_precheck_payload_capped_at_the_largest_payload(world):
    async with client(world) as c:
        calls = []

        async def spy(round_id, hotkey, payload):
            calls.append(payload)
            return {"ok": True, "reason": None, "detail": "", "retry": False}
        c.svc.precheck = spy
        r = await c.post("/v1/submissions/precheck", json=body(payload="n" * (MAX_PAYLOAD_BYTES + 1)))
        assert r.status_code == 422 and not calls
        r = await c.post("/v1/submissions/precheck", json=body(payload="n" * MAX_PAYLOAD_BYTES))
        assert r.status_code == 200 and len(calls) == 1


async def test_bad_hotkey_rejected_before_any_chain_read(world):
    async with client(world) as c:
        calls = []

        async def spy(*a):
            calls.append(a)
            return {}
        c.svc.precheck = spy
        r = await c.post("/v1/submissions/precheck", json=body(hotkey="not-an-address"))
        assert r.status_code == 400 and r.json()["error"]["code"] == "BAD_HOTKEY"
        assert not calls


async def test_precheck_concurrency_cap_returns_busy(world):
    async with client(world, precheck_concurrency=1) as c:
        gate = asyncio.Event()
        started = asyncio.Event()

        async def slow(round_id, hotkey, payload):
            started.set()
            await gate.wait()
            return {"ok": True, "reason": None, "detail": "", "retry": False}
        c.svc.precheck = slow
        first = asyncio.create_task(c.post("/v1/submissions/precheck", json=body()))
        await started.wait()
        r = await c.post("/v1/submissions/precheck", json=body(fake_ss58("hk-2")))
        assert r.status_code == 503 and r.json()["error"]["code"] == "PRECHECK_BUSY"
        assert "Retry-After" in r.headers
        gate.set()
        assert (await first).status_code == 200


async def test_identical_prechecks_are_served_from_cache(world):
    async with client(world, precheck_cache_seconds=30) as c:
        n = []

        async def count(round_id, hotkey, payload):
            n.append(payload)
            return {"ok": False, "reason": "X", "detail": "", "retry": False}
        c.svc.precheck = count
        for _ in range(5):
            assert (await c.post("/v1/submissions/precheck", json=body())).status_code == 200
        await c.post("/v1/submissions/precheck", json=body(payload="other"))
        assert n == ["x", "other"]
