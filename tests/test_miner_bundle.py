"""Miner side of bundle rounds (miner/bundle.py, MinerService upload/submit/commit, `niome miner bundle …`).

FakeChain + the in-process owner API with the mock adapter in bundle mode; FakeHub stands in for Hugging
Face, for the miner's upload and check and the owner's download alike.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from niome_subnet import api_client
from niome_subnet.cli.main import app, normalize_argv
from niome_subnet.cli.miner import _results_human
from niome_subnet.core import codec, crypto
from niome_subnet.core.bundle import CKPT_FILES
from niome_subnet.errors import ChainFailure, ConfigError, NotReady, Rejected
from niome_subnet.miner.bundle import check_bundle, init_bundle
from niome_subnet.miner.submit import MinerService
from niome_subnet.owner.api import create_app

from .bundles import FakeHub, build_bundle, encrypt_for
from .conftest import NETUID
from .fakerunner import FakeRunner

TRACKS = ("long_read", "short_read")


@pytest.fixture
def bw(world):
    """The world with bundle rounds: the config file takes the bundle settings and the API serves them."""
    data = yaml.safe_load(world.cfg_path.read_text())
    data["owner"]["mock_requires_bundle"] = True
    data["rounds"]["fetch_grace_blocks"] = 5
    world.cfg_path.write_text(yaml.safe_dump(data))
    app_ = create_app(world.db, world.cfg(), world.service(), block_source=world.chain.block)
    api_client.set_transport(httpx.ASGITransport(app=app_))
    return world


@pytest.fixture
def hub():
    h = FakeHub().install()
    yield h
    h.uninstall()


async def open_round(w) -> str:
    svc = w.service()
    await svc.create_round("test")
    return (await svc.open_round(None, "test"))["round_id"]


def transfers(w) -> list:
    return [c for c in w.chain.calls if c[0] == "transfer"]


def cli(w, *args: str, wallet: str = "minerA") -> tuple[int, dict]:
    r = CliRunner().invoke(app, normalize_argv([*args, "-w", wallet, "--json", "--config", str(w.cfg_path)]))
    return r.exit_code, json.loads(r.stdout.strip().splitlines()[-1])


def test_bundle_init_check_pack_encrypt(bw, tmp_path):
    w = bw  # sync test: the CLI runs its own event loop
    rid = asyncio.run(open_round(w))
    src = tmp_path / "src"
    code, d = cli(w, "miner", "bundle", "init", str(src), "--track", "short_read")
    assert code == 0 and d["hotkey"] == w.hk(w.miners["A"]) and d["tracks"] == ["short_read"]
    assert cli(w, "miner", "bundle", "init", str(src))[1]["error"]["code"] == "BUNDLE_EXISTS"
    code, d = cli(w, "miner", "bundle", "init", str(tmp_path / "other"), "--dry-run")  # writes local files only
    assert code == 2 and not (tmp_path / "other").exists()
    code, d = cli(w, "miner", "bundle", "check", str(src))
    assert code == 4 and d["error"]["code"] == "BUNDLE_FORMAT"  # the track's checkpoint is missing
    (src / "short_read").mkdir()
    for name in CKPT_FILES:
        (src / "short_read" / name).write_bytes(b"trained " + name.encode())

    code, checked = cli(w, "miner", "bundle", "check", str(src))
    assert code == 0, checked
    tar = tmp_path / "b.tar"
    code, packed = cli(w, "miner", "bundle", "pack", str(src), "-o", str(tar))
    assert code == 0 and packed["bundle_hash"] == checked["bundle_hash"] == codec.file_hash(tar)
    assert packed["commit_hash"] == codec.commit_hash(packed["bundle_hash"], w.hk(w.miners["A"]), packed["nonce"])
    assert cli(w, "miner", "bundle", "check", str(tar))[1]["commit_hash"] == packed["commit_hash"]
    code, d = cli(w, "miner", "bundle", "check", str(tar), wallet="minerB")
    assert code == 4 and d["error"]["code"] == "BUNDLE_HOTKEY_MISMATCH"

    enc = tmp_path / "b.tar.enc"
    code, d = cli(w, "miner", "bundle", "encrypt", str(tar), "-o", str(enc))
    assert code == 0 and d["round_id"] == rid and d["cipher_hash"] == codec.file_hash(enc)
    secrets = w.service().secrets
    crypto.decrypt_file(enc, tmp_path / "plain.tar", round_id=rid, pubkey=secrets.public_key(rid),
                        private_key=secrets.private_key(rid), max_plain_bytes=1 << 20)
    assert codec.file_hash(tmp_path / "plain.tar") == packed["bundle_hash"]
    st = json.loads(Path(d["state_file"]).read_text())
    assert (st["enc_file"], st["cipher_hash"], st["enc_round"]) == (str(enc), d["cipher_hash"], rid)


def test_bundle_init_stock_exports_through_the_deepvariant_image(tmp_path):
    def export(step):  # dv_tools.py export-stock TYPE /out
        out = next(m.host for m in step.mounts if m.ctr == "/out")
        for name in CKPT_FILES:
            (out / name).write_bytes(b"stock " + step.argv[-2].encode())
        return 0

    runner, hk = FakeRunner({"export-stock": export}), "5" + "C" * 47
    d = init_bundle(tmp_path / "src", hk, ["long_read"], stock=True, runner=runner, images={"deepvariant": "dv:x"})
    assert [(s.image, s.argv[-2:]) for s in runner.steps] == [("dv:x", ["ONT_R104", "/out"])]
    assert check_bundle(tmp_path / "src", hotkey=hk, max_bytes=1 << 20)["nonce"] == d["nonce"]


REPO = "minera/niome"


async def test_upload_then_submit_commits_the_repo_and_the_owner_fetches_it(bw, hub, tmp_path):
    w = bw
    rid = await open_round(w)
    A = w.miners["A"]
    tar, _, _, commit_hash = build_bundle(tmp_path, w.hk(A), TRACKS)
    ms = MinerService(w.chain, w.cfg(), A)
    up = await ms.upload(tar, REPO)
    path = codec.bundle_path(rid, w.hk(A), commit_hash)
    assert (up["repo"], up["path"], up["commit_hash"]) == (REPO, path, commit_hash)
    assert up["source"] == f"hf://{REPO}@{up['revision']}/{path}" and up["revision"] == hub.head(REPO)
    data = hub.head_files(REPO)[path]
    assert codec.bundle_hash(data) == up["cipher_hash"] and len(data) == up["size_bytes"]
    secrets = w.service().secrets
    enc = tmp_path / "check.enc"
    enc.write_bytes(data)
    crypto.decrypt_file(enc, tmp_path / "plain.tar", round_id=rid, pubkey=secrets.public_key(rid),
                        private_key=secrets.private_key(rid), max_plain_bytes=1 << 20)
    assert codec.file_hash(tmp_path / "plain.tar") == codec.file_hash(tar)

    out = await ms.submit(tar)  # the uploaded repo, no --repo
    assert out["steps"]["bundle_check"] == {"checked": "sha256", "via": "hub metadata", "source": up["source"],
                                            "size_bytes": up["size_bytes"]}
    assert out["steps"]["pay"]["paid"]
    payload = out["steps"]["commit"]["payload"]
    assert payload == codec.encode(rid, commit_hash, codec.PayRef.parse(out["steps"]["pay"]["pay_ref"]), REPO)
    assert payload.endswith(f"|{REPO}")  # only the repo id goes on chain
    st = json.loads(ms.state_path(rid).read_text())
    assert st["repo"] == REPO and st["committed"]["payload"] == payload
    hub.private.add(REPO)  # a re-run of a finished submit checks nothing
    again = await ms.submit(tar)
    assert "bundle_check" not in again["steps"] and again["steps"]["commit"]["changed"] is False
    hub.private.discard(REPO)
    assert hub.downloads == []  # the miner checked the Hub's sha256, it downloaded nothing

    w.chain.advance(25)
    await w.watcher().tick()
    svc = w.service()
    v = await svc.verify_round(rid, "test")
    b = w.db.bundle(rid, w.hk(A))
    assert v["accepted"] == 1 and b["status"] == "ok" and b["repo"] == REPO
    assert b["source"] == up["source"] and b["cipher_hash"] == up["cipher_hash"]
    assert hub.downloads == [(REPO, path)]

    with pytest.raises(NotReady):
        await ms.results(rid)  # not published yet
    for step in (svc.evaluate_round, svc.score_round, svc.close_round, svc.publish_round):
        await step(rid, "test")
    res = await ms.results()  # the latest closed round
    assert res["round_id"] == rid and set(res["tracks"]) == set(TRACKS)
    assert all(w.hk(A) in [row["name"] for row in t["rows"]] for t in res["tracks"].values())
    assert f"{w.hk(A)} (you)" in _results_human(res)


async def test_upload_reuses_the_file_bundle_encrypt_wrote(bw, hub, tmp_path):
    w = bw
    rid = await open_round(w)
    A = w.miners["A"]
    tar, _, _, commit_hash = build_bundle(tmp_path, w.hk(A), TRACKS)
    ms = MinerService(w.chain, w.cfg(), A)
    enc = await ms.encrypt(tar, tmp_path / "b.enc")
    up = await ms.upload(tar, REPO)
    assert up["cipher_hash"] == enc["cipher_hash"]
    assert hub.head_files(REPO)[codec.bundle_path(rid, w.hk(A), commit_hash)] == (tmp_path / "b.enc").read_bytes()
    full = await ms.submit(tar, verify_full=True)
    assert full["steps"]["bundle_check"]["via"] == "download" and hub.downloads


@pytest.mark.parametrize("lfs", [True, False], ids=["hub-sha256", "download"])
async def test_a_file_that_is_not_the_uploaded_bundle_is_refused_by_commit_and_replaced_by_submit(
        bw, hub, tmp_path, lfs):
    w = bw
    hub.lfs = lfs  # without a sha256 from the Hub, the miner downloads the file to compare
    rid = await open_round(w)
    A = w.miners["A"]
    tar, _, _, commit_hash = build_bundle(tmp_path, w.hk(A), TRACKS)
    ms = MinerService(w.chain, w.cfg(), A)
    first = await ms.upload(tar, REPO)
    # The same bundle encrypted again and pushed over it: valid for the round, but not the uploaded file.
    path = hub.put_bundle(REPO, rid, w.hk(A), commit_hash,
                          encrypt_for(tar, rid, w.service().secrets.public_key(rid)).read_bytes())
    with pytest.raises(Rejected) as ei:
        await ms.commit(tar)  # commit never uploads
    assert ei.value.code == "BUNDLE_MISMATCH" and "sha256 differs" in ei.value.message
    assert transfers(w) == []
    out = await ms.submit(tar)  # submit encrypts and uploads its own file again, then checks it
    up = out["steps"]["upload"]
    assert up["uploaded"] and up["cipher_hash"] != first["cipher_hash"]  # a fresh encryption
    assert codec.bundle_hash(hub.head_files(REPO)[path]) == up["cipher_hash"]
    assert out["steps"]["bundle_check"]["checked"] == "sha256" and out["steps"]["commit"]["committed"]


async def test_a_bundle_uploaded_elsewhere_is_used_if_valid_and_replaced_if_not(bw, hub, tmp_path):
    w = bw
    rid = await open_round(w)
    A = w.miners["A"]
    tar, _, _, commit_hash = build_bundle(tmp_path, w.hk(A), TRACKS)
    ms = MinerService(w.chain, w.cfg(), A)  # nothing uploaded from this machine
    hub.put_bundle(REPO, rid, w.hk(A), commit_hash, encrypt_for(tar, rid, crypto.generate_keypair()[1]).read_bytes())
    with pytest.raises(Rejected) as ei:
        await ms.commit(tar, repo=REPO)
    assert ei.value.code == "BUNDLE_MISMATCH" and f"is not encrypted for round {rid}" in ei.value.message

    other = MinerService(w.chain, w.cfg(home=str(tmp_path / "other")), A)
    hub.put_bundle(REPO, rid, w.hk(A), commit_hash,
                   encrypt_for(tar, rid, w.service().secrets.public_key(rid)).read_bytes())
    uploads = len(hub.repos[REPO])
    out = await other.submit(tar, repo=REPO)  # a valid file is there: no upload
    assert out["steps"]["upload"]["uploaded"] is False and len(hub.repos[REPO]) == uploads
    assert out["steps"]["bundle_check"]["checked"] == "header" and out["steps"]["commit"]["committed"]


async def test_submit_packs_a_dir_uploads_once_and_a_dry_run_uploads_nothing(bw, hub, tmp_path):
    w = bw
    rid = await open_round(w)
    A = w.miners["A"]
    tar, bundle_hash, _, commit_hash = build_bundle(tmp_path, w.hk(A), TRACKS)
    src = tar.parent / "src"
    dry = await MinerService(w.chain, w.cfg(), A, dry_run=True).submit(src, repo=REPO)
    assert dry["steps"]["pack"]["bundle_hash"] == bundle_hash and dry["steps"]["upload"]["dry_run"]
    assert hub.repos == {} and transfers(w) == []
    assert not MinerService(w.chain, w.cfg(), A).state_path(rid).exists()

    ms = MinerService(w.chain, w.cfg(), A)
    out = await ms.submit(src, repo=REPO)
    steps = out["steps"]
    packed = Path(steps["pack"]["bundle"])
    assert packed == ms.state_path(rid).with_suffix(".tar") and codec.file_hash(packed) == bundle_hash
    assert out["commit_hash"] == commit_hash and steps["upload"]["uploaded"] and steps["commit"]["committed"]
    assert codec.bundle_path(rid, w.hk(A), commit_hash) in hub.head_files(REPO)
    assert [p.name for p in packed.parent.iterdir() if p.name.endswith(".part")] == []
    uploads = len(hub.repos[REPO])
    again = await ms.submit(src)  # the recorded repo; already committed: nothing checked or uploaded
    assert "upload" not in again["steps"] and again["steps"]["commit"]["changed"] is False
    assert len(hub.repos[REPO]) == uploads and len(transfers(w)) == 1


async def test_a_failed_payment_after_the_upload_does_not_upload_again(bw, hub, tmp_path, monkeypatch):
    w = bw
    await open_round(w)
    A = w.miners["A"]
    tar = build_bundle(tmp_path, w.hk(A), TRACKS)[0]
    ms = MinerService(w.chain, w.cfg(), A)

    async def down(*a, **kw):
        raise ChainFailure("UNREACHABLE", "chain down")

    monkeypatch.setattr(ms, "_pay", down)
    with pytest.raises(ChainFailure):
        await ms.submit(tar, repo=REPO)
    monkeypatch.undo()
    uploads = len(hub.repos[REPO])
    out = await ms.submit(tar)  # resumes from the recorded repo
    assert out["steps"]["upload"]["uploaded"] is False and len(hub.repos[REPO]) == uploads
    assert out["steps"]["commit"]["committed"]


@pytest.mark.parametrize("how", ["private", "missing-file"])
async def test_an_upload_the_owner_cannot_read_anonymously_is_refused_before_paying(bw, hub, tmp_path, how):
    w = bw
    rid = await open_round(w)
    A = w.miners["A"]
    tar, _, _, commit_hash = build_bundle(tmp_path, w.hk(A), TRACKS)
    ms = MinerService(w.chain, w.cfg(), A)
    await ms.upload(tar, REPO)
    if how == "private":
        hub.private.add(REPO)
    else:
        hub.remove(REPO, codec.bundle_path(rid, w.hk(A), commit_hash))
    uploads = len(hub.repos[REPO])
    with pytest.raises(Rejected) as ei:
        await ms.submit(tar)  # our own upload: not sent again, the miner must fix the repo
    assert ei.value.code == "BUNDLE_NOT_READABLE" and "public" in ei.value.hint
    assert len(hub.repos[REPO]) == uploads
    hub.down.add(REPO)
    with pytest.raises(ChainFailure) as ei:  # the Hub or the network: retryable, exit 5
        await ms.submit(tar)
    assert ei.value.exit_code == 5
    assert transfers(w) == []


async def test_a_first_upload_to_a_private_repo_is_refused_before_paying(bw, hub, tmp_path):
    w = bw
    await open_round(w)
    A = w.miners["A"]
    tar = build_bundle(tmp_path, w.hk(A), TRACKS)[0]
    hub.put("minera/private", "README.md", b"mine")
    hub.private.add("minera/private")
    ms = MinerService(w.chain, w.cfg(), A)
    with pytest.raises(Rejected) as ei:
        await ms.submit(tar, repo="minera/private")
    assert ei.value.code == "BUNDLE_NOT_READABLE" and "public" in ei.value.hint
    with pytest.raises(Rejected) as ei:
        await ms.commit(tar, repo="minera/other")  # nothing there, and commit never uploads
    assert ei.value.code == "BUNDLE_NOT_READABLE"
    assert transfers(w) == [] and "minera/other" not in hub.repos


async def test_wrong_hotkey_manifest_missing_upload_and_bad_repo_are_refused_before_paying(bw, hub, tmp_path):
    w = bw
    await open_round(w)
    A, B = w.miners["A"], w.miners["B"]
    ms = MinerService(w.chain, w.cfg(), A)
    stolen = build_bundle(tmp_path, w.hk(B), TRACKS)[0]
    with pytest.raises(Rejected) as ei:
        await ms.submit(stolen, repo=REPO)
    assert ei.value.code == "BUNDLE_HOTKEY_MISMATCH" and ei.value.exit_code == 4

    mine = build_bundle(tmp_path, w.hk(A), TRACKS)[0]
    with pytest.raises(ConfigError) as ei:
        await ms.submit(mine)  # an n1 commit would be refused after paying
    assert ei.value.code == "REPO_REQUIRED"
    for bad in ("https://huggingface.co/minera/niome", "minera", "minera/ni--ome", "a/b/c"):
        with pytest.raises(ConfigError) as ei:
            await ms.submit(mine, repo=bad)
        assert ei.value.code == "BAD_REPO"
        with pytest.raises(ConfigError) as ei:
            await ms.upload(mine, bad)
        assert ei.value.code == "BAD_REPO"
    assert transfers(w) == [] and hub.repos == {}


async def test_a_round_that_takes_urls_is_refused(bw, hub, tmp_path):
    """Rounds created before Hugging Face named no bundle_transport: this version cannot submit to them."""
    w = bw
    rid = await open_round(w)
    contract = json.loads(w.db.round(rid)["contract_json"])
    del contract["bundle_transport"]
    w.db.x("UPDATE rounds SET contract_json=? WHERE round_id=?", (json.dumps(contract), rid))
    tar = build_bundle(tmp_path, w.hk(w.miners["A"]), TRACKS)[0]
    ms = MinerService(w.chain, w.cfg(), w.miners["A"])
    for call in (ms.upload(tar, REPO), ms.submit(tar, repo=REPO)):
        with pytest.raises(Rejected) as ei:
            await call
        assert ei.value.code == "UNSUPPORTED_ROUND"
    assert transfers(w) == [] and hub.repos == {}


def test_cli_bundle_upload_then_submit(bw, hub, tmp_path):
    w = bw
    rid = asyncio.run(open_round(w))
    tar = build_bundle(tmp_path, w.hk(w.miners["A"]), TRACKS)[0]
    assert cli(w, "miner", "bundle", "upload", str(tar), "--repo", REPO, "--dry-run")[0] == 2
    code, up = cli(w, "miner", "bundle", "upload", str(tar), "--repo", REPO)
    assert code == 0 and up["repo"] == REPO and up["round_id"] == rid
    code, sub = cli(w, "miner", "submit", str(tar), "--yes")
    assert code == 0, sub
    assert sub["steps"]["commit"]["payload"].endswith(f"|{REPO}")
    code, d = cli(w, "miner", "bundle", "upload", str(tar), "--repo", "not a repo")
    assert code == 2 and d["error"]["code"] == "BAD_REPO"


def test_cli_submit_does_everything_from_the_bundle_dir(bw, hub, tmp_path):
    w = bw
    rid = asyncio.run(open_round(w))
    tar, _, _, commit_hash = build_bundle(tmp_path, w.hk(w.miners["B"]), TRACKS)
    code, sub = cli(w, "miner", "submit", str(tar.parent / "src"), "--repo", "minerb/niome", "--yes", wallet="minerB")
    assert code == 0, sub
    assert set(sub["steps"]) == {"pack", "upload", "bundle_check", "pay", "commit"}
    assert sub["steps"]["upload"]["uploaded"] and sub["commit_hash"] == commit_hash
    assert codec.bundle_path(rid, w.hk(w.miners["B"]), commit_hash) in hub.head_files("minerb/niome")
    assert sub["steps"]["commit"]["payload"].endswith("|minerb/niome")
    c_tar = build_bundle(tmp_path, w.hk(w.miners["C"]), TRACKS)[0]
    code, d = cli(w, "miner", "submit", str(c_tar.parent / "src"), "--yes", wallet="minerC")
    assert code == 2 and d["error"]["code"] == "REPO_REQUIRED" and transfers(w) and len(transfers(w)) == 1


async def test_encrypt_refuses_a_round_key_the_chain_does_not_vouch_for(bw, tmp_path):
    w = bw
    rid = await open_round(w)
    A = w.miners["A"]
    tar = build_bundle(tmp_path, w.hk(A), TRACKS)[0]
    out = tmp_path / "b.enc"
    not_owner = MinerService(w.chain, w.cfg(owner_hotkey=w.hk(w.miners["B"])), A)
    with pytest.raises(Rejected) as ei:
        await not_owner.encrypt(tar, out)
    assert ei.value.code == "OWNER_MISMATCH"

    # The owner API serves another key than the one the owner hotkey signed.
    contract = json.loads(w.db.round(rid)["contract_json"])
    contract["encryption"]["pubkey"] = crypto.generate_keypair()[1].hex()
    w.db.x("UPDATE rounds SET contract_json=? WHERE round_id=?", (json.dumps(contract), rid))
    with pytest.raises(Rejected) as ei:
        await MinerService(w.chain, w.cfg(), A).encrypt(tar, out)
    assert ei.value.code == "ROUND_KEY_NOT_SIGNED" and not out.exists()


async def test_repo_update_after_the_deadline_within_the_fetch_grace(bw, hub, tmp_path):
    w = bw
    rid = await open_round(w)
    A = w.miners["A"]
    tar, _, _, commit_hash = build_bundle(tmp_path, w.hk(A), TRACKS)
    ms = MinerService(w.chain, w.cfg(), A)
    await ms.upload(tar, REPO)
    await ms.submit(tar)
    deadline = w.db.round(rid)["commit_deadline"]
    w.chain.advance(deadline - w.chain.head + 2)  # past the deadline, within the 5-block grace
    await w.watcher().tick()

    path = codec.bundle_path(rid, w.hk(A), commit_hash)
    moved = "minera/mirror"
    hub.put(moved, path, hub.head_files(REPO)[path])
    hub.private.add(REPO)
    up = await ms.commit(tar, repo=moved)
    assert up["changed"] and up["commit_block"] > deadline and codec.decode(up["payload"]).repo == moved
    assert len(transfers(w)) == 1  # the same payment

    w.chain.advance(5)  # past the grace: no more updates
    hub.put("minera/late", path, hub.head_files(moved)[path])
    with pytest.raises(NotReady) as ei:
        await ms.commit(tar, repo="minera/late")
    assert ei.value.code == "DEADLINE_TOO_CLOSE"

    await w.watcher().tick()
    v = await w.service().verify_round(rid, "test")
    assert v["accepted"] == 1 and w.db.bundle(rid, w.hk(A))["repo"] == moved


async def test_a_first_commit_that_landed_late_is_not_taken_for_a_repo_update(bw, hub, tmp_path):
    """The CLI never saw its commit land (a crash) and it landed after the deadline: it does not count,
    so a re-run must not record it as committed; the grace is for repo updates of an earlier commit."""
    w = bw
    rid = await open_round(w)
    A = w.miners["A"]
    tar, _, _, commit_hash = build_bundle(tmp_path, w.hk(A), TRACKS)
    ms = MinerService(w.chain, w.cfg(), A)
    await ms.upload(tar, REPO)
    ref = codec.PayRef.parse((await ms.pay())["pay_ref"])
    w.chain.advance(w.db.round(rid)["commit_deadline"] - w.chain.head + 1)
    assert (await w.chain.commit(A, NETUID, codec.encode(rid, commit_hash, ref, REPO))).ok
    with pytest.raises(Rejected) as ei:
        await ms.commit(tar)
    assert ei.value.code == "PAY_REF_ALREADY_COMMITTED"
    assert "committed" not in json.loads(ms.state_path(rid).read_text())
