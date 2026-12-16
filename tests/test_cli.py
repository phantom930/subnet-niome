"""CLI tests: exit codes, --json shape, --dry-run, global option placement, config sources, a manual round.

Every invocation goes through `normalize_argv` and typer's CliRunner, against the FakeChain and the
in-process owner API wired up by the `world` fixture. Tests are sync because the CLI runs its own
event loop (`asyncio.run`).
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import signal
from pathlib import Path

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from niome_subnet import api_client
from niome_subnet.cli import confirm as confirm_mod
from niome_subnet.cli.main import app, normalize_argv
from niome_subnet.owner.runner import serve
from niome_subnet.owner.secrets import RoundSecrets
from niome_subnet.owner.service import OwnerService

from .conftest import NETUID, TAO
from .fakechain import ED, TX_FEE


# ---------------------------------------------------------------------------------------- helpers


class Res:
    def __init__(self, r):
        self.r = r
        self.code = r.exit_code
        self.stdout = r.stdout
        self.stderr = r.stderr
        self.echoed: set[str] = set()

    def json(self) -> dict:
        lines = [ln for ln in self.stdout.splitlines() if ln.strip()]
        # CliRunner echoes prompt input to stdout (a real terminal does not): drop those echoes.
        lines = [ln for ln in lines if ln.strip() not in self.echoed]
        assert len(lines) == 1, f"stdout is not exactly one line:\n{self.stdout!r}\nstderr:\n{self.stderr}"
        obj = json.loads(lines[0])
        assert isinstance(obj, dict)
        return obj

    def __repr__(self) -> str:
        return f"<exit {self.code} stdout={self.stdout!r} stderr={self.stderr!r} exc={self.r.exception!r}>"


def invoke(world, *args: str, input: str | None = None, config: bool = True) -> Res:
    argv = list(args)
    if config:
        argv += ["--config", str(world.cfg_path)]
    r = CliRunner().invoke(app, normalize_argv(argv), input=input)
    res = Res(r)
    if input:
        res.echoed = {ln.strip() for ln in input.splitlines() if ln.strip()}
    return res


def ok_json(res: Res, schema: str) -> dict:
    assert res.code == 0, res
    obj = res.json()
    assert obj["schema"] == schema, obj
    assert "error" not in obj
    return obj


def err_json(res: Res, code: int, err_code: str | None = None) -> dict:
    assert res.code == code, res
    obj = res.json()
    assert set(obj) == {"error"}, obj
    assert isinstance(obj["error"]["code"], str) and obj["error"]["code"]
    assert isinstance(obj["error"]["message"], str) and obj["error"]["message"]
    if err_code is not None:
        assert obj["error"]["code"] == err_code, obj
    return obj["error"]


def bundle(tmp_path: Path, data: bytes = b"weights") -> Path:
    p = tmp_path / "bundle.tar"
    p.write_bytes(data)
    return p


def writes(world) -> list:
    return [c for c in world.chain.calls if c[0] in ("transfer", "commit", "set_weights")]


def tick(world) -> None:
    asyncio.run(world.watcher().tick())


def open_round(world) -> dict:
    out = ok_json(invoke(world, "owner", "round", "create", "--open", "--yes", "--json"), "niome.owner.round.create/1")
    return out


class RaisingTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)


def set_owner_config(world, **owner) -> None:
    """Rewrite the world's config file with these `owner.*` keys (every CLI call reads it again)."""
    cfg = yaml.safe_load(world.cfg_path.read_text())
    cfg["owner"].update(owner)
    world.cfg_path.write_text(yaml.safe_dump(cfg))


@pytest.fixture
def interactive(monkeypatch):
    monkeypatch.setattr(confirm_mod, "_interactive", lambda: True)


# ---------------------------------------------------------------------------------------- normalize_argv


def test_normalize_argv_moves_globals_to_front():
    argv = ["miner", "submit", "f.tar", "--json", "-w", "m", "--config=c.yaml", "--round", "r1", "-y",
            "--", "--json"]
    out = normalize_argv(argv)
    assert out == ["--json", "-w", "m", "--config=c.yaml", "-y", "miner", "submit", "f.tar", "--round", "r1",
                   "--", "--json"]


def test_global_options_after_subcommand(world):
    # Same command, globals before and after the subcommand: same result.
    before = CliRunner().invoke(app, ["--json", "--netuid", "9", "--config", str(world.cfg_path), "config", "show"])
    after = invoke(world, "config", "show", "--json", "--netuid", "9")
    assert before.exit_code == 0 and after.code == 0, (before.stdout, after)
    a = after.json()
    assert json.loads(before.stdout) == a
    assert a["values"]["netuid"] == {"value": 9, "source": "flag"}

    # `--config=PATH` form and short wallet flag after a deep subcommand.
    r = CliRunner().invoke(app, normalize_argv(["config", "show", "-w", "minerA", f"--config={world.cfg_path}",
                                                "--json"]))
    assert r.exit_code == 0, r.stdout
    assert json.loads(r.stdout)["values"]["wallet.name"] == {"value": "minerA", "source": "flag"}


def test_unknown_option_is_usage_error(world):
    r = invoke(world, "owner", "round", "list", "--no-such-flag")
    assert r.code == 2


# ---------------------------------------------------------------------------------------- config


def test_config_show_reports_sources(world, monkeypatch):
    monkeypatch.setenv("BT_NETWORK", "test")
    monkeypatch.setenv("NIOME_NETUID", "11")  # overridden by the flag below
    d = ok_json(invoke(world, "config", "show", "--json", "--netuid", "9"), "niome.config/1")
    v = d["values"]
    assert d["path"] == str(world.cfg_path.resolve())
    assert v["netuid"] == {"value": 9, "source": "flag"}
    assert v["network"] == {"value": "test", "source": "env:BT_NETWORK"}  # env beats the file's "fake"
    assert v["fee_tao"]["value"] == "1.0" and v["fee_tao"]["source"].startswith("file:")
    assert v["rounds.commit_blocks"]["value"] == 20 and v["rounds.commit_blocks"]["source"].startswith("file:")
    assert v["mechid"] == {"value": 0, "source": "default"}
    assert v["rounds.auto_advance"] == {"value": True, "source": "default"}


def test_config_show_human(world):
    r = invoke(world, "config", "show")
    assert r.code == 0, r
    assert f"config file: {world.cfg_path.resolve()}" in r.stdout
    assert any(ln.split()[:1] == ["mechid"] and ln.split()[-1] == "default" for ln in r.stdout.splitlines())


def test_config_validate_ok(world):
    d = ok_json(invoke(world, "config", "validate", "--json"), "niome.config.validate/1")
    assert d["valid"] is True and d["problems"] == []


def test_config_validate_problems_exit_2(world, tmp_path):
    bad = yaml.safe_load(world.cfg_path.read_text())
    bad["target"] = "not-an-address"
    bad["weights"]["tracks"] = {"short_read": 0.7, "long_read": 0.7}
    p = tmp_path / "bad.yaml"
    p.write_text(yaml.safe_dump(bad))
    r = CliRunner().invoke(app, normalize_argv(["config", "validate", "--json", "--config", str(p)]))
    assert r.exit_code == 2, r.stdout
    d = json.loads(r.stdout)
    assert d["schema"] == "niome.config.validate/1" and d["valid"] is False
    assert any("target" in x for x in d["problems"])
    assert any("weights.tracks" in x for x in d["problems"])


def test_config_validate_reports_a_track_uc04_does_not_have(world, tmp_path):
    cfg = yaml.safe_load(world.cfg_path.read_text())
    cfg["task"] = {**cfg.get("task", {}), "adapter": "uc04_v060"}
    cfg["weights"]["tracks"] = {"short_read": 0.5, "sv_read": 0.5}
    p = tmp_path / "uc04.yaml"
    p.write_text(yaml.safe_dump(cfg))
    r = CliRunner().invoke(app, normalize_argv(["config", "validate", "--json", "--config", str(p)]))
    assert r.exit_code == 2, r.stdout
    assert any("uc04 has no track 'sv_read'" in x for x in json.loads(r.stdout)["problems"])


def test_internal_exit_key_not_in_json(world, tmp_path):
    bad = yaml.safe_load(world.cfg_path.read_text())
    bad["target"] = "not-an-address"
    p = tmp_path / "bad.yaml"
    p.write_text(yaml.safe_dump(bad))
    r = CliRunner().invoke(app, normalize_argv(["config", "validate", "--json", "--config", str(p)]))
    assert r.exit_code == 2
    assert "_exit" not in json.loads(r.stdout)


def test_missing_netuid_exit_2(world, tmp_path):
    cfg = yaml.safe_load(world.cfg_path.read_text())
    del cfg["netuid"]
    p = tmp_path / "nonetuid.yaml"
    p.write_text(yaml.safe_dump(cfg))
    r = Res(CliRunner().invoke(app, normalize_argv(["owner", "round", "list", "--json", "--config", str(p)])))
    err = err_json(r, 2, "CONFIG_MISSING")
    assert "netuid" in err["message"]
    # The flag fills the gap.
    r2 = Res(CliRunner().invoke(app, normalize_argv(["owner", "round", "list", "--json", "--config", str(p),
                                                      "--netuid", str(NETUID)])))
    assert r2.code == 0, r2


def test_missing_config_file_exit_2(world, tmp_path):
    r = Res(CliRunner().invoke(app, normalize_argv(["config", "show", "--json", "--config",
                                                     str(tmp_path / "nope.yaml")])))
    err_json(r, 2, "CONFIG_NOT_FOUND")


def test_config_init_and_dry_run(world, tmp_path):
    target = tmp_path / "cfgdir" / "subnet.yaml"
    d = ok_json(invoke(world, "config", "init", str(target), "--dry-run", "--json"), "niome.config.init/1")
    assert d["written"] is False and not target.exists()
    d = ok_json(invoke(world, "config", "init", str(target), "--json"), "niome.config.init/1")
    assert d["written"] is True and target.exists()
    assert yaml.safe_load(target.read_text())["netuid"] == 2
    err_json(invoke(world, "config", "init", str(target), "--json"), 2, "CONFIG_EXISTS")


def test_version_json(world):
    d = ok_json(invoke(world, "version", "--json"), "niome.version/1")
    assert {"subnet", "adapter", "bittensor"} <= set(d)


# ---------------------------------------------------------------------------------------- exit 3: not ready


def test_owner_verify_before_deadline_exit_3(world):
    rnd = open_round(world)
    tick(world)
    err = err_json(invoke(world, "owner", "round", "verify", "--json"), 3, "WAITING_FOR_FINALIZATION")
    assert str(rnd["open"]["commit_deadline"]) in err["message"]
    assert world.db.round(rnd["round_id"])["phase"] == "open"
    # Human mode: error on stderr, nothing on stdout.
    r = invoke(world, "owner", "round", "verify")
    assert r.code == 3 and r.stdout == "" and "WAITING_FOR_FINALIZATION" in r.stderr


def test_miner_commit_too_close_to_deadline_exit_3(world, tmp_path):
    rnd = open_round(world)
    deadline = rnd["open"]["commit_deadline"]
    world.chain.head = deadline - 1  # margin is 2 blocks; 1 left
    world.chain.blocks.setdefault(world.chain.head, [])
    before = len(writes(world))
    err = err_json(invoke(world, "miner", "commit", str(bundle(tmp_path)), "--pay-ref", "3-1", "-w", "minerA",
                          "--yes", "--json"), 3, "DEADLINE_TOO_CLOSE")
    assert "commit deadline" in err["message"]
    assert len(writes(world)) == before


def test_miner_submit_before_any_round_exit_3(world, tmp_path):
    r = invoke(world, "miner", "submit", str(bundle(tmp_path)), "-w", "minerA", "--yes", "--json")
    err_json(r, 3)
    assert writes(world) == []


# ---------------------------------------------------------------------------------------- exit 4: rejected


def test_insufficient_balance_exit_4(world, tmp_path):
    open_round(world)
    ck = world.ck(world.miners["A"])
    world.chain.balances[ck] = 1 * TAO + TX_FEE + ED - 1  # one rao short
    err = err_json(invoke(world, "miner", "submit", str(bundle(tmp_path)), "-w", "minerA", "--yes", "--json"),
                   4, "INSUFFICIENT_BALANCE")
    assert "unstake" in err.get("hint", "")
    assert writes(world) == []
    assert world.chain.balances[ck] == 1 * TAO + TX_FEE + ED - 1


def test_exact_balance_is_enough(world, tmp_path):
    open_round(world)
    ck = world.ck(world.miners["A"])
    world.chain.balances[ck] = 1 * TAO + TX_FEE + ED
    d = ok_json(invoke(world, "miner", "submit", str(bundle(tmp_path)), "-w", "minerA", "--yes", "--json"),
                "niome.miner.submit/1")
    assert d["steps"]["pay"]["paid"] and d["steps"]["commit"]["committed"]


# ---------------------------------------------------------------------------------------- exit 5: chain/network


def test_owner_api_unreachable_exit_5(world):
    api_client.set_transport(RaisingTransport())  # the fixture resets the transport on teardown
    err_json(invoke(world, "round", "show", "--json", "--api", "http://127.0.0.1:9"), 5, "API_UNREACHABLE")
    r = invoke(world, "round", "show", "--api", "http://127.0.0.1:9")
    assert r.code == 5 and r.stdout == "" and "API_UNREACHABLE" in r.stderr


def test_miner_status_api_unreachable_exit_5(world):
    api_client.set_transport(RaisingTransport())
    err_json(invoke(world, "miner", "status", "-w", "minerA", "--json"), 5, "API_UNREACHABLE")


def test_retryable_chain_failure_on_transfer_exit_5(world, tmp_path):
    open_round(world)
    world.chain.fail_next["transfer"] = ("TIMEOUT", "no response")
    ck = world.ck(world.miners["A"])
    bal = world.chain.balances[ck]
    err = err_json(invoke(world, "miner", "submit", str(bundle(tmp_path)), "-w", "minerA", "--yes", "--json"),
                   5, "TIMEOUT")
    assert "hint" in err
    assert world.chain.balances[ck] == bal
    # Re-running pays once and commits.
    d = ok_json(invoke(world, "miner", "submit", str(bundle(tmp_path)), "-w", "minerA", "--yes", "--json"),
                "niome.miner.submit/1")
    assert d["steps"]["pay"]["source"] == "paid" and d["steps"]["commit"]["committed"]
    assert [c[0] for c in writes(world)] == ["transfer", "transfer", "commit"]
    assert world.chain.balances[ck] == bal - 1 * TAO - TX_FEE


def test_retryable_chain_failure_on_commit_exit_5(world, tmp_path):
    open_round(world)
    world.chain.fail_next["commit"] = ("NETWORK_ERROR", "socket closed")
    err_json(invoke(world, "miner", "submit", str(bundle(tmp_path)), "-w", "minerA", "--yes", "--json"),
             5, "NETWORK_ERROR")
    # Resume: no second transfer, the commit goes through.
    d = ok_json(invoke(world, "miner", "submit", str(bundle(tmp_path)), "-w", "minerA", "--yes", "--json"),
                "niome.miner.submit/1")
    assert d["steps"]["pay"]["source"] == "state" and d["steps"]["commit"]["committed"]
    assert [c[0] for c in writes(world)] == ["transfer", "commit", "commit"]


# ---------------------------------------------------------------------------------------- exit 2 / 6: confirmations


def test_confirmation_required_without_tty_exit_2(world, tmp_path):
    open_round(world)
    err = err_json(invoke(world, "miner", "submit", str(bundle(tmp_path)), "-w", "minerA", "--json"),
                   2, "CONFIRMATION_REQUIRED")
    assert "--yes" in err["message"]
    assert writes(world) == []


def test_declined_at_prompt_exit_6(world, tmp_path, interactive):
    open_round(world)
    r = invoke(world, "miner", "submit", str(bundle(tmp_path)), "-w", "minerA", "--json", input="n\n")
    err_json(r, 6, "DECLINED")
    assert "Proceed with pay?" in r.stderr
    assert "transfer" in r.stderr  # the plan was shown before the question
    assert writes(world) == []


def test_eof_at_prompt_is_declined_exit_6(world, tmp_path, interactive):
    open_round(world)
    r = invoke(world, "miner", "submit", str(bundle(tmp_path)), "-w", "minerA", "--json", input="")
    err_json(r, 6, "DECLINED")
    assert writes(world) == []


def test_accept_at_prompt_proceeds(world, tmp_path, interactive):
    open_round(world)
    r = invoke(world, "miner", "submit", str(bundle(tmp_path)), "-w", "minerA", "--json", input="y\ny\n")
    d = ok_json(r, "niome.miner.submit/1")
    assert d["steps"]["commit"]["committed"]
    assert [c[0] for c in writes(world)] == ["transfer", "commit"]


def test_owner_round_open_needs_confirmation(world, interactive, monkeypatch):
    rid = ok_json(invoke(world, "owner", "round", "create", "--json"), "niome.owner.round.create/1")["round_id"]
    err_json(invoke(world, "owner", "round", "open", "--json", input="n\n"), 6, "DECLINED")
    assert world.db.round(rid)["phase"] == "created"
    monkeypatch.setattr(confirm_mod, "_interactive", lambda: False)
    err_json(invoke(world, "owner", "round", "open", "--json"), 2, "CONFIRMATION_REQUIRED")
    assert world.db.round(rid)["phase"] == "created"
    d = ok_json(invoke(world, "owner", "round", "open", "--yes", "--json"), "niome.owner.round.open/1")
    assert world.db.round(rid)["phase"] == "open"
    assert d["commit_deadline"] == d["open_block"] + 20


def test_owner_weights_set_needs_confirmation(world, interactive, monkeypatch):
    open_round(world)
    err_json(invoke(world, "owner", "weights", "set", "--json", input="n\n"), 6, "DECLINED")
    monkeypatch.setattr(confirm_mod, "_interactive", lambda: False)
    err_json(invoke(world, "owner", "weights", "set", "--json"), 2, "CONFIRMATION_REQUIRED")
    assert writes(world) == []
    assert world.db.latest_published() is None


def test_validator_once_without_yes_no_tty_exit_2(world):
    world.chain.advance(101)  # past the weights rate limit, so a set is due
    r = invoke(world, "validator", "once", "-w", "validator", "--json")
    err_json(r, 2, "CONFIRMATION_REQUIRED")
    assert writes(world) == []


def test_validator_once_declined_exit_6(world, interactive):
    world.chain.advance(101)
    r = invoke(world, "validator", "once", "-w", "validator", "--json", input="n\n")
    err_json(r, 6, "DECLINED")
    assert writes(world) == []


# ---------------------------------------------------------------------------------------- --json shape


def test_json_stdout_is_one_object_even_with_logs(world):
    # No vector published yet: the copier logs a warning and falls back to burn.
    world.chain.advance(101)  # past the weights rate limit
    r = invoke(world, "validator", "once", "-w", "validator", "--yes", "--json", "-vv")
    d = ok_json(r, "niome.validator.once/1")
    assert d["source"] == "burn" and d["set"] is True
    assert d["weights"] == {"0": 1.0}
    assert "vector not accepted" in r.stderr  # the log went to stderr, not stdout
    assert world.chain.subnets[NETUID].weights[4] == {0: 1.0}  # validator is uid 4


def test_human_output_is_not_json(world):
    open_round(world)
    r = invoke(world, "round", "show")
    assert r.code == 0, r
    assert "round_id:" in r.stdout and "phase: open" in r.stdout
    with pytest.raises(ValueError):
        json.loads(r.stdout)


def test_json_round_show_and_list(world):
    rnd = open_round(world)
    d = ok_json(invoke(world, "round", "show", "--json"), "niome.round/1")
    assert d["round_id"] == rnd["round_id"] and d["phase"] == "open"
    d2 = ok_json(invoke(world, "round", "show", rnd["round_id"], "--json"), "niome.round/1")
    assert d2["round_id"] == rnd["round_id"]
    lst = ok_json(invoke(world, "round", "list", "--json"), "niome.round.list/1")
    assert [x["round_id"] for x in lst["rounds"]] == [rnd["round_id"]]


def test_json_error_unknown_round(world):
    open_round(world)
    err_json(invoke(world, "round", "show", "r-does-not-exist", "--json"), 3, "ROUND_NOT_FOUND")


# ---------------------------------------------------------------------------------------- --dry-run


def test_dry_run_miner_submit_writes_nothing(world, tmp_path):
    open_round(world)
    ck = world.ck(world.miners["A"])
    bal = world.chain.balances[ck]
    head = world.chain.head
    d = ok_json(invoke(world, "miner", "submit", str(bundle(tmp_path)), "-w", "minerA", "--dry-run", "--json"),
                "niome.miner.submit/1")
    assert d["dry_run"] is True
    assert d["steps"]["pay"]["paid"] is False and d["steps"]["pay"]["dry_run"] is True
    assert d["steps"]["pay"]["amount_rao"] == 1 * TAO
    assert "skipped" in d["steps"]["commit"]
    assert writes(world) == []
    assert world.chain.balances[ck] == bal and world.chain.head == head
    assert not (world.home / "miner").exists()
    assert not Path(d["state_file"]).exists()


def test_dry_run_miner_commit_writes_nothing(world, tmp_path):
    open_round(world)
    res = asyncio.run(world.chain.transfer(world.miners["A"], world.cfg().target, TAO, max_spend_rao=10 * TAO))
    world.chain.calls.clear()
    d = ok_json(invoke(world, "miner", "commit", str(bundle(tmp_path)), "--pay-ref", f"{res.block}-{res.xt_index}",
                       "-w", "minerA", "--dry-run", "--json"), "niome.miner.commit/1")
    assert d["committed"] is False and d["dry_run"] is True and d["payload"].startswith("n1|")
    assert writes(world) == [] and world.chain.commit_store == {}
    assert not (world.home / "miner").exists()


def test_dry_run_miner_commit_runs_the_owner_precheck(world, tmp_path):
    open_round(world)
    e = err_json(invoke(world, "miner", "commit", str(bundle(tmp_path)), "--pay-ref", "3-1", "-w", "minerA",
                        "--dry-run", "--json"), 4, "PAYMENT_NOT_FOUND")
    assert "precheck" in e["message"]
    assert writes(world) == [] and world.chain.commit_store == {}


def test_dry_run_owner_round_create_writes_nothing(world):
    d = ok_json(invoke(world, "owner", "round", "create", "--open", "--dry-run", "--json"),
                "niome.owner.round.create/1")
    assert d["dry_run"] is True and d["would_create_seq"] == 1
    assert world.db.latest_round() is None
    assert world.db.q("SELECT * FROM audit_log") == []


def test_dry_run_owner_round_open_and_close(world):
    rid = ok_json(invoke(world, "owner", "round", "create", "--json"), "niome.owner.round.create/1")["round_id"]
    d = ok_json(invoke(world, "owner", "round", "open", "--dry-run", "--json"), "niome.owner.round.open/1")
    assert d == {"schema": "niome.owner.round.open/1", "dry_run": True, "round_id": rid, "phase": "created"}
    assert world.db.round(rid)["phase"] == "created"
    d = ok_json(invoke(world, "owner", "round", "close", "--dry-run", "--json"), "niome.owner.round.close/1")
    assert d["dry_run"] is True and world.db.round(rid)["phase"] == "created"


def test_dry_run_owner_weights_set_writes_nothing(world):
    d = ok_json(invoke(world, "owner", "weights", "set", "--dry-run", "--json"), "niome.owner.weights.set/1")
    assert d["dry_run"] is True and d["uids"] == {"0": 1.0}
    assert writes(world) == []
    assert world.db.latest_published() is None


def test_dry_run_validator_once_no_chain_write(world):
    d = ok_json(invoke(world, "validator", "once", "-w", "validator", "--dry-run", "--json"),
                "niome.validator.once/1")
    assert d["dry_run"] is True and d["set"] is False and "plan" in d
    assert writes(world) == []
    assert world.chain.subnets[NETUID].weights == {}


def _publish_vector(world) -> None:
    """A published signed vector, without going through the CLI."""
    asyncio.run(world.setter().publish(force=True))


def test_dry_run_validator_once_writes_no_state(world):
    _publish_vector(world)
    ok_json(invoke(world, "validator", "once", "-w", "validator", "--dry-run", "--json"), "niome.validator.once/1")
    assert not (world.home / "validator").exists()


def test_dry_run_owner_round_verify_changes_nothing(world):
    rnd = open_round(world)
    world.chain.advance(25)
    tick(world)
    invoke(world, "owner", "round", "verify", "--dry-run", "--json")
    assert world.db.round(rnd["round_id"])["phase"] == "open"


def test_dry_run_owner_score_changes_nothing(world):
    rnd = open_round(world)
    world.chain.advance(25)
    tick(world)
    ok_json(invoke(world, "owner", "round", "verify", "--json"), "niome.owner.round.verify/1")
    ok_json(invoke(world, "owner", "eval", "run", "--json"), "niome.owner.eval/1")
    invoke(world, "owner", "score", "--dry-run", "--json")
    assert world.db.round(rnd["round_id"])["phase"] == "evaluated"
    assert world.db.policy_vector(rnd["round_id"]) is None


# ---------------------------------------------------------------------------------------- manual round


def test_manual_round_through_cli(world, tmp_path):
    w = world
    A, B = w.miners["A"], w.miners["B"]
    f = bundle(tmp_path)

    rnd = open_round(w)
    rid = rnd["round_id"]
    assert rnd["open"]["phase"] == "open"
    assert rnd["open"]["commit_deadline"] == rnd["open"]["open_block"] + 20
    w.set_scores({"*": {w.hk(A): {"short_read": 0.9, "long_read": 0.8}}})

    # Miner A: pay + commit in one command, then resubmitting is a no-op.
    sa = ok_json(invoke(w, "miner", "submit", str(f), "-w", "minerA", "--yes", "--json"), "niome.miner.submit/1")
    assert sa["round_id"] == rid
    assert sa["steps"]["pay"]["paid"] and sa["steps"]["pay"]["source"] == "paid"
    assert sa["steps"]["commit"]["committed"] and sa["steps"]["commit"]["changed"]
    a_ref = sa["steps"]["pay"]["pay_ref"]
    assert Path(sa["state_file"]).exists()
    again = ok_json(invoke(w, "miner", "submit", str(f), "-w", "minerA", "--yes", "--json"), "niome.miner.submit/1")
    assert again["steps"]["pay"]["source"] == "state" and again["steps"]["commit"]["changed"] is False
    assert [c[0] for c in writes(w)] == ["transfer", "commit"]
    tick(w)

    # Miner B tries to piggyback on A's payment: the owner precheck refuses, nothing is committed.
    err_json(invoke(w, "miner", "commit", str(f), "--pay-ref", a_ref, "-w", "minerB", "--yes", "--json"),
             4, "PAYMENT_WRONG_SENDER")
    assert [c[0] for c in writes(w)] == ["transfer", "commit"]
    # A client that skips the precheck commits anyway; verify rejects it.
    B = w.miners["B"]
    payload = f"n1|{rid}|{'ab' * 32}|{a_ref}"
    assert asyncio.run(w.chain.commit(B, NETUID, payload)).ok

    w.chain.advance(25)
    tick(w)

    # Before verify the commits live only in the watcher's table: status still counts them.
    st = ok_json(invoke(w, "owner", "round", "status", "--json"), "niome.owner.round.status/1")
    assert st["phase"] == "open" and st["submissions"] == {"pending": 2}, st

    v = ok_json(invoke(w, "owner", "round", "verify", "--json"), "niome.owner.round.verify/1")
    by = {s["hotkey"]: s for s in v["submissions"]}
    assert by[w.hk(A)]["status"] == "accepted"
    assert by[w.hk(B)]["reason"] == "PAYMENT_WRONG_SENDER"
    st = ok_json(invoke(w, "owner", "round", "status", "--json"), "niome.owner.round.status/1")
    assert st["submissions"] == {"accepted": 1, "rejected": 1}, st
    assert v["accepted"] == 1 and v["rejected"] == 1

    subs = ok_json(invoke(w, "owner", "submissions", "list", "--json"), "niome.owner.submissions/1")
    assert {s["hotkey"] for s in subs["submissions"]} == {w.hk(A), w.hk(B)}
    pays = ok_json(invoke(w, "owner", "payments", "list", "--json"), "niome.owner.payments/1")
    assert [p["ref"] for p in pays["payments"]] == [a_ref]

    ok_json(invoke(w, "owner", "eval", "run", "--json"), "niome.owner.eval/1")
    s = ok_json(invoke(w, "owner", "score", "--json"), "niome.owner.score/1")
    owner_hk = w.cfg().owner_hotkey
    assert s["shares"] == {w.hk(A): 1.0}
    c = ok_json(invoke(w, "owner", "round", "close", "--json"), "niome.owner.round.close/1")
    assert c["phase"] == "closed"

    st = ok_json(invoke(w, "owner", "round", "status", rid, "--json"), "niome.owner.round.status/1")
    assert st["phase"] == "closed"
    assert [t["to"] for t in st["transitions"]][-1] == "closed"

    prev = ok_json(invoke(w, "owner", "weights", "preview", "--json"), "niome.owner.weights.preview/1")
    uid_a = asyncio.run(w.chain.metagraph(NETUID)).by_hotkey(w.hk(A)).uid
    assert prev["uids"] == {str(uid_a): 1.0}
    assert writes(w)[-1][0] == "commit"  # preview wrote nothing

    w.chain.advance(101)  # past the weights rate limit
    ws = ok_json(invoke(w, "owner", "weights", "set", "--yes", "--json"), "niome.owner.weights.set/1")
    assert ws["chain"]["set"], ws
    assert ws["published"]["seq"] == 1
    assert w.chain.subnets[NETUID].weights[0] == {uid_a: 1.0}

    vo = ok_json(invoke(w, "validator", "once", "-w", "validator", "--yes", "--json"), "niome.validator.once/1")
    assert vo["source"] == "api" and vo["set"] is True and vo["seq"] == 1
    vuid = vo["uid"]
    assert w.chain.subnets[NETUID].weights[vuid] == {uid_a: 1.0}

    vd = ok_json(invoke(w, "validator", "diff", "-w", "validator", "--json"), "niome.validator.diff/1")
    assert vd["same"] is True and vd["differences"] == [] and vd["uid"] == vuid

    ms = ok_json(invoke(w, "miner", "status", "-w", "minerA", "--json"), "niome.miner.status/1")
    assert ms["owner"]["status"] == "scored"
    mb = ok_json(invoke(w, "miner", "status", "-w", "minerB", "--json"), "niome.miner.status/1")
    assert mb["owner"]["reason"] == "PAYMENT_WRONG_SENDER"

    # Every admin step left an audit row.
    cmds = [r["command"] for r in w.db.q("SELECT command FROM audit_log ORDER BY rowid")]
    for expected in ("round create", "round verify", "eval run", "score", "round close", "weights set"):
        assert expected in cmds, cmds

    # Human-mode diff renders a table.
    hd = invoke(w, "validator", "diff", "-w", "validator")
    assert hd.code == 0 and "same: True" in hd.stdout


def test_validator_diff_before_any_set_reports_empty_row(world):
    _publish_vector(world)
    d = ok_json(invoke(world, "validator", "diff", "-w", "validator", "--json"), "niome.validator.diff/1")
    assert d["same"] is False and d["chain_row_empty"] is True


# ---------------------------------------------------------------------------------------- jobs, publish, keys, worker


def test_wait_runs_the_jobs_in_service_mode(world, tmp_path):
    set_owner_config(world, worker={"mode": "service", "retry_s": 0})
    c = ok_json(invoke(world, "owner", "round", "create", "--json"), "niome.owner.round.create/1")
    assert c["jobs"] == {}  # the seed and the data are made when evaluation starts
    ok_json(invoke(world, "owner", "round", "open", "--yes", "--json"), "niome.owner.round.open/1")
    err_json(invoke(world, "owner", "round", "prepare", "--wait", "--json"), 3, "NOT_VERIFIED")
    ok_json(invoke(world, "miner", "submit", str(bundle(tmp_path)), "-w", "minerA", "--yes", "--json"),
            "niome.miner.submit/1")
    world.chain.advance(25)
    tick(world)
    ok_json(invoke(world, "owner", "round", "verify", "--wait", "--json"), "niome.owner.round.verify/1")
    assert "prepare" not in world.service().jobs.counts(c["round_id"])  # verify prepares nothing
    err_json(invoke(world, "owner", "eval", "run", "--json"), 3, "PREPARING")  # no worker runs the prepares
    p = ok_json(invoke(world, "owner", "round", "prepare", "--wait", "--json"), "niome.owner.round.prepare/1")
    assert p["jobs"]["prepare"] == {"done": 2} and p["jobs"]["baseline"] == {"done": 2} and p["requeued"] == []
    err_json(invoke(world, "owner", "eval", "run", "--json"), 3, "EVALUATING")  # the run jobs wait for a worker
    e = ok_json(invoke(world, "owner", "eval", "run", "--wait", "--json"), "niome.owner.eval/1")
    assert e["phase"] == "evaluated" and len(e["ran"]) == 2


def test_owner_eval_list_show_retry(world):
    rid = ok_json(invoke(world, "owner", "round", "create", "--open", "--yes", "--json"),
                  "niome.owner.round.create/1")["round_id"]
    world.chain.advance(25)
    tick(world)
    ok_json(invoke(world, "owner", "round", "verify", "--json"), "niome.owner.round.verify/1")
    ok_json(invoke(world, "owner", "round", "prepare", "--json"), "niome.owner.round.prepare/1")  # seed + data
    jobs = ok_json(invoke(world, "owner", "eval", "list", "--kind", "baseline", "--json"), "niome.owner.jobs/1")
    assert jobs["round_id"] == rid and [j["status"] for j in jobs["jobs"]] == ["done", "done"]  # inline mode
    job_id = jobs["jobs"][0]["id"]
    err_json(invoke(world, "owner", "eval", "retry", str(job_id), "--json"), 2, "JOB_NOT_FAILED")
    err_json(invoke(world, "owner", "eval", "show", "999", "--json"), 2, "JOB_NOT_FOUND")

    world.db.x("UPDATE jobs SET status='failed', error='boom' WHERE id=?", (job_id,))
    failed = ok_json(invoke(world, "owner", "eval", "list", "--status", "failed", "--json"), "niome.owner.jobs/1")
    assert [j["id"] for j in failed["jobs"]] == [job_id]
    d = ok_json(invoke(world, "owner", "eval", "retry", str(job_id), "--dry-run", "--json"), "niome.owner.eval.retry/1")
    assert d["dry_run"] and d["job"]["status"] == "failed"
    r = ok_json(invoke(world, "owner", "eval", "retry", str(job_id), "--json"), "niome.owner.eval.retry/1")["job"]
    assert r["status"] == "queued" and r["attempts"] == 0
    show = ok_json(invoke(world, "owner", "eval", "show", str(job_id), "--json"), "niome.owner.job/1")["job"]
    assert (show["kind"], show["status"], show["error"]) == ("baseline", "queued", "boom")
    ok_json(invoke(world, "owner", "round", "prepare", "--json"), "niome.owner.round.prepare/1")  # inline: runs it
    assert world.db.one("SELECT status FROM jobs WHERE id=?", (job_id,))["status"] == "done"
    assert "eval retry" in [x["command"] for x in world.db.q("SELECT command FROM audit_log")]
    h = invoke(world, "owner", "eval", "list")
    assert h.code == 0 and f"round {rid}" in h.stdout and "baseline" in h.stdout


def test_owner_keys_show_public_part_only(world):
    set_owner_config(world, mock_requires_bundle=True)
    c = ok_json(invoke(world, "owner", "round", "create", "--json"), "niome.owner.round.create/1")
    k = ok_json(invoke(world, "owner", "keys", "show", c["round_id"], "--json"), "niome.owner.keys/1")
    assert set(k) == {"schema", "round_id", "pubkey", "signature", "signer", "seed_sha256", "key_destroyed_at"}
    assert k["pubkey"] == c["contract"]["encryption"]["pubkey"] and k["key_destroyed_at"] is None


def test_owner_adapter_list_and_show(world):
    d = ok_json(invoke(world, "owner", "adapter", "list", "--json"), "niome.owner.adapter.list/1")
    assert [(a["name"], a["configured"]) for a in d["adapters"]] == [("mock", True), ("uc04_v060", False)]
    d = ok_json(invoke(world, "owner", "adapter", "show", "--json"), "niome.owner.adapter.show/1")
    assert d["adapter"] == "mock" and d["tracks"] == list(world.cfg().tracks) and d["requires_bundle"] is False
    # `adapter test` runs containers for hours: no preview.
    err_json(invoke(world, "--dry-run", "owner", "adapter", "test", "--track", "short_read", "--work", "w",
                    "--json"), 2)


def test_create_open_prepares_nothing_during_the_commit_window(world):
    set_owner_config(world, worker={"mode": "service", "retry_s": 0})
    d = ok_json(invoke(world, "owner", "round", "create", "--open", "--yes", "--json"), "niome.owner.round.create/1")
    assert d["open"]["phase"] == "open"
    assert world.db.q("SELECT kind FROM jobs") == []  # the data is built after the commit deadline


def test_round_prepare_is_refused_before_verify(world):
    set_owner_config(world, worker={"mode": "service", "retry_s": 0})
    ok_json(invoke(world, "owner", "round", "create", "--json"), "niome.owner.round.create/1")
    err_json(invoke(world, "owner", "round", "prepare", "--json"), 3, "NOT_VERIFIED")
    d = ok_json(invoke(world, "owner", "round", "open", "--yes", "--json"), "niome.owner.round.open/1")
    assert d["phase"] == "open"
    world.chain.advance(25)  # past the deadline, still not verified
    err_json(invoke(world, "owner", "round", "prepare", "--json"), 3, "NOT_VERIFIED")
    assert world.db.q("SELECT kind FROM jobs") == []


def test_cancelling_a_cancelled_round_again_destroys_its_key(world, monkeypatch):
    set_owner_config(world, mock_requires_bundle=True)
    rid = ok_json(invoke(world, "owner", "round", "create", "--open", "--yes", "--json"),
                  "niome.owner.round.create/1")["round_id"]
    destroy = RoundSecrets.destroy

    def fails_once(self, round_id):
        monkeypatch.setattr(RoundSecrets, "destroy", destroy)
        raise PermissionError("keys_dir")

    monkeypatch.setattr(RoundSecrets, "destroy", fails_once)
    assert invoke(world, "owner", "round", "cancel", "--yes", "--json").code == 1
    assert world.db.round_secrets(rid)["key_destroyed_at"] is None
    d = ok_json(invoke(world, "owner", "round", "cancel", rid, "--yes", "--json"), "niome.owner.round.cancel/1")
    assert d["changed"] is False and world.db.round_secrets(rid)["key_destroyed_at"] is not None


def test_owner_serve_worker_refuses_a_second_worker(world):
    lock = world.cfg().owner_workdir / "worker.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)  # another worker process
    try:
        err_json(invoke(world, "owner", "serve", "worker", "--json"), 3, "WORKER_RUNNING")
    finally:
        os.close(fd)


async def test_serve_worker_runs_queued_jobs_until_stopped(world):
    cfg = world.cfg(**{"owner.worker.mode": "service", "owner.poll_seconds": 0.01})
    svc = OwnerService(world.db, world.chain, cfg)
    rid = (await svc.create_round("test"))["round_id"]
    for t in cfg.tracks:  # create queues none now (verify does, after the commit deadline)
        svc.jobs.enqueue(rid, "prepare", track=t)
    served = asyncio.create_task(serve(cfg, world.owner, ["worker"]))

    async def jobs_done() -> None:
        while svc.jobs.pending(rid):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(jobs_done(), 10)
    os.kill(os.getpid(), signal.SIGTERM)  # handled by serve's signal handler: a clean stop
    assert await asyncio.wait_for(served, 10) == 0
    assert svc.jobs.counts(rid) == {"prepare": {"done": 2}, "baseline": {"done": 2}}
