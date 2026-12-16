"""Owner API routes of published rounds (results, leaderboard) and their client methods."""

from __future__ import annotations

import hashlib

import pytest

from niome_subnet.api_client import OwnerApi
from niome_subnet.errors import NiomeError, NotReady

from .test_owner import client_for, make_app, scored_round


async def closed_round(w) -> str:
    """A scored and closed round: miner A is king."""
    svc = w.service()
    rid = (await scored_round(w, svc))["round_id"]
    await svc.close_round(rid, "test")
    return rid


async def published_round(w) -> str:
    rid = await closed_round(w)
    await w.service().publish_round(rid, "test")
    return rid


async def test_published_round_results_and_leaderboard(world):
    w = world
    rid = await published_round(w)
    hk_a = w.hk(w.miners["A"])
    async with client_for(make_app(w)) as c:
        r = await c.get(f"/v1/rounds/{rid}/results")
        assert r.status_code == 200
        res = r.json()
        assert res["schema"] == "niome.round.results/1" and res["round_id"] == rid
        short = res["tracks"]["short_read"]
        assert [row["name"] for row in short["rows"]] == ["baseline", hk_a]
        assert short["rows"][1]["status"] == "scored" and res["king"]["winner"]["hotkey"] == hk_a

        lb = (await c.get("/v1/leaderboard")).json()
        assert lb["schema"] == "niome.leaderboard/2"
        assert lb["king"]["hotkey"] == hk_a and lb["king"]["round_id"] == rid
        assert lb["king"]["total"] == pytest.approx(0.85)
        assert [x["round_id"] for x in lb["rounds"]] == [rid] and lb["rounds"][0]["shares"] == {hk_a: 1.0}


async def test_unpublished_round_is_409_and_not_on_the_leaderboard(world):
    w = world
    rid = await closed_round(w)
    async with client_for(make_app(w)) as c:
        r = await c.get(f"/v1/rounds/{rid}/results")
        assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_PUBLISHED"
        assert (await c.get("/v1/leaderboard")).json() == {"schema": "niome.leaderboard/2", "king": None,
                                                           "rounds": []}
    api = OwnerApi("http://owner.test")
    with pytest.raises(NotReady) as ei:
        await api.results(rid)
    assert ei.value.code == "NOT_PUBLISHED"


async def test_client_results_and_leaderboard(world):
    w = world
    rid = await published_round(w)
    api = OwnerApi("http://owner.test")
    assert (await api.results(rid))["round_id"] == rid
    assert (await api.leaderboard())["rounds"][0]["round_id"] == rid
