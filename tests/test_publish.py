"""Publishing a closed round, and the public views of published rounds (results, leaderboard)."""

from __future__ import annotations

import hashlib
import json
import time

import pytest
import yaml

from niome_subnet.config import load_config
from niome_subnet.core.weights import KING, Champion
from niome_subnet.errors import NiomeError, NotReady
from niome_subnet.owner.db import Db
from niome_subnet.owner.publish import leaderboard_view, publish_round, results_view
from niome_subnet.owner.secrets import RoundSecrets
from niome_subnet.tasks.base import PreparedRound, TrackResult

from .fakechain import FakeChain, fake_ss58

TRACKS = ("short_read", "long_read")
HK_A, HK_B, HK_C = (fake_ss58(f"miner{x}") for x in "ABC")


ROUND_RELEASE = {"repo": "niome/test", "commit": "abc123"}  # the release when the round was created

class StubAdapter:
    release = {"repo": "niome/test", "commit": "abc123", "patch": "fix.patch sha256:00"}

    def load_prepared(self, round_id, track, workdir, contract_track):
        return PreparedRound(round_id, track, workdir / round_id / track, contract_track["eval_manifest"])


@pytest.fixture
def env(tmp_path):
    chain = FakeChain()
    owner = chain.wallet_addresses(chain.wallet("owner"))[1]
    path = tmp_path / "subnet.yaml"
    path.write_text(yaml.safe_dump({"netuid": 7, "owner_hotkey": owner, "home": str(tmp_path / "home"),
                                    "wallet": {"name": "owner", "hotkey": "default", "path": "/fake"}}))
    cfg = load_config(path, env={})
    db = Db(tmp_path / "owner.sqlite")
    yield db, cfg, RoundSecrets(db, cfg, chain)
    db.close()


def add_round(db: Db, cfg, round_id: str, seq: int, phase: str) -> None:
    contract = {"task": {"adapter": "stub", "version": "1.0", "release": ROUND_RELEASE},
                "tracks": {t: {"share": 0.5, "eval_manifest": f"m-{t}", "images": {"deepvariant": f"sha256:{t}"}}
                           for t in TRACKS}}
    now = time.time()
    db.insert_round({"round_id": round_id, "seq": seq, "adapter": "stub", "adapter_version": "1.0", "phase": phase,
                     "created_block": 1, "window_start": 1, "commit_blocks": 10, "fee_rao": 1, "target": "t",
                     "contract_json": json.dumps(contract), "created_at": now, "updated_at": now})
    for t in TRACKS:
        d = cfg.owner_workdir / round_id / t
        d.mkdir(parents=True)
        (d / "eval_manifest.json").write_text(json.dumps({"round": round_id, "track": t}))


def score(db: Db, round_id: str, seq: int, king_hk: str) -> None:
    """Evaluations of short_read, a policy vector with baseline results and a king decision, and the king."""
    rows = [(HK_A, "scored", "accepted", 0.8, 0.77, 0.83, 0.2),
            (HK_B, "rejected", "DUPLICATE_STOCK", None, None, None, None),
            (HK_C, "scored", "accepted", 0.7, 0.67, 0.73, 0.1)]
    for hk, status, gate, final, lo, hi, reward in rows:
        db.upsert_evaluation({"round_id": round_id, "track": "short_read", "hotkey": hk, "status": status,
                              "gate": gate, "final": final, "ci_low": lo, "ci_high": hi,
                              "reward_over_baseline": reward, "details_json": json.dumps({"gate_raw": "private"})})
    baseline = TrackResult("baseline", "baseline", 0.6, (0.57, 0.63), 0.0, {"recall": 0.9}).to_dict()
    decisions = [{"track": t, "stock_final": 0.6, "contenders": [], "baselines": {"baseline": baseline}}
                 for t in TRACKS]
    king = Champion(track=KING, hotkey=king_hk, final=0.8, commit_block=5, commit_xt=1, round_id=round_id,
                    won_round_seq=seq)
    decisions.append({"track": KING, "winner": king.to_dict(), "reason": "new king", "best_total": 0.8,
                      "contenders": []})
    db.put_policy_vector(round_id, seq, {king_hk: 1.0}, decisions, 100)
    db.set_champion(KING, king)


def test_only_a_closed_round_is_published(env):
    db, cfg, secrets = env
    add_round(db, cfg, "r0001", 1, "scored")
    with pytest.raises(NotReady) as e:
        publish_round(db, cfg, StubAdapter(), secrets, db.round("r0001"), block=10)
    assert e.value.code == "ROUND_NOT_CLOSED"
    assert db.round("r0001")["published_at"] is None


def test_nothing_is_public_before_publication(env):
    db, cfg, _ = env
    add_round(db, cfg, "r0001", 1, "closed")
    score(db, "r0001", 1, HK_A)
    for rid in ("r0001", "r0404"):
        with pytest.raises(NotReady) as e:
            results_view(db, rid)
        assert e.value.code == "NOT_PUBLISHED"
    assert leaderboard_view(db) == {"king": None, "rounds": []}


def test_publish_marks_the_round_destroys_the_key_and_registers_no_file(env):
    db, cfg, secrets = env
    add_round(db, cfg, "r0001", 1, "closed")
    secrets.create("r0001")
    res = publish_round(db, cfg, StubAdapter(), secrets, db.round("r0001"), block=123)
    assert res == {"round_id": "r0001", "published": True, "changed": True}
    r = db.round("r0001")
    assert r["published_at"] is not None and r["published_block"] == 123
    assert not (cfg.owner_workdir / "r0001" / "publish").exists()  # no seed.txt, no constants.json
    with pytest.raises(NotReady) as e:
        secrets.private_key("r0001")
    assert e.value.code == "KEY_DESTROYED"

    again = publish_round(db, cfg, StubAdapter(), secrets, db.round("r0001"), block=456)
    assert again == {"round_id": "r0001", "published": True, "changed": False}
    assert db.round("r0001")["published_block"] == 123


def test_publish_without_secrets_and_keeping_keys(env):
    db, cfg, secrets = env
    cfg.data["rounds"]["destroy_keys_after_publish"] = False
    add_round(db, cfg, "r0001", 1, "closed")
    assert publish_round(db, cfg, StubAdapter(), secrets, db.round("r0001"), block=10)["published"]  # no secrets
    add_round(db, cfg, "r0002", 2, "closed")
    secrets.create("r0002")
    publish_round(db, cfg, StubAdapter(), secrets, db.round("r0002"), block=20)
    assert len(secrets.private_key("r0002")) == 32


def test_views_of_a_published_round(env):
    db, cfg, secrets = env
    add_round(db, cfg, "r0001", 1, "closed")
    score(db, "r0001", 1, HK_A)
    publish_round(db, cfg, StubAdapter(), secrets, db.round("r0001"), block=10)
    add_round(db, cfg, "r0002", 2, "scored")  # scored, not published yet: its king stays hidden
    score(db, "r0002", 2, HK_C)

    view = results_view(db, "r0001")
    short = view["tracks"]["short_read"]
    assert [row["name"] for row in short["rows"]] == ["baseline", HK_A, HK_C, HK_B]
    assert short["rows"][0] == {"name": "baseline", "status": "scored", "gate": "baseline", "final": 0.6,
                                "ci95": [0.57, 0.63], "reward_over_baseline": 0.0}
    assert short["rows"][1] == {"name": HK_A, "status": "scored", "gate": "accepted", "final": 0.8,
                                "ci95": [0.77, 0.83], "reward_over_baseline": 0.2}
    assert (short["rows"][3]["gate"], short["rows"][3]["ci95"]) == ("DUPLICATE_STOCK", None)
    assert view["king"]["reason"] == "new king" and view["king"]["winner"]["hotkey"] == HK_A
    assert [row["name"] for row in view["tracks"]["long_read"]["rows"]] == ["baseline"]
    assert "private" not in json.dumps(view)  # evaluation details are never shown

    # The current king (HK_C) was crowned in r0002, which is not published yet: no king shows.
    assert leaderboard_view(db) == {"king": None, "rounds": [{"round_id": "r0001", "shares": {HK_A: 1.0}}]}
