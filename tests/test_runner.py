"""Sandboxed container steps: the `docker run` flags, run/timeout via a fake docker CLI, the fake runner."""

from __future__ import annotations

import os
import re
import time

import pytest

from niome_subnet.tasks import runner
from niome_subnet.tasks.runner import DockerRunner, Mount, RunnerError, Step, container_user, make_rw_dir

from .fakerunner import FakeRunner

# A stand-in for the docker CLI: logs its arguments, `run` records its session id, prints to both streams and
# exits with $FAKE_RC (or sleeps until `kill` ends it when $FAKE_SLEEP is set; $FAKE_KILL_NOOP makes `kill` a
# no-op), `version` exits with $FAKE_VERSION_RC.
FAKE_DOCKER = """#!/bin/sh
echo "$*" >> "$0.calls"
case "$1" in
run)
  cut -d' ' -f6 /proc/$$/stat > "$0.sid"
  echo "to stdout"; echo "to stderr" >&2
  if [ -n "$FAKE_SLEEP" ]; then echo $$ > "$0.pid"; exec sleep "$FAKE_SLEEP"; fi
  exit "${FAKE_RC:-0}";;
kill) [ -n "$FAKE_KILL_NOOP" ] || kill "$(cat "$0.pid")";;
version) exit "${FAKE_VERSION_RC:-0}";;
image)
  case "$5" in
  present:1) echo "sha256:abc";;
  absent:1) echo "Error response from daemon: No such image: absent:1" >&2; exit 1;;
  *) echo "failed to connect to the docker API" >&2; exit 1;;
  esac;;
ps) printf 'c1\\nc2\\n';;
esac
"""


def _values(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def _flag(argv: list[str], flag: str) -> str:
    (value,) = _values(argv, flag)
    return value


def _step(tmp_path, **kw) -> Step:
    defaults = dict(name="make_examples P1", image="img:1", argv=["python", "-c", "print(1)"],
                    mounts=[Mount(tmp_path / "in", "/in"), Mount(tmp_path / "out", "/out", ro=False)],
                    timeout_s=30, env={"K": "V"})
    return Step(**{**defaults, **kw})


@pytest.fixture
def docker(tmp_path, monkeypatch):
    """Path of the fake docker CLI; its calls are logged to `<path>.calls`."""
    path = tmp_path / "bin" / "docker"
    path.parent.mkdir()
    path.write_text(FAKE_DOCKER)
    path.chmod(0o755)
    for var in ("FAKE_RC", "FAKE_SLEEP", "FAKE_KILL_NOOP", "FAKE_VERSION_RC"):
        monkeypatch.delenv(var, raising=False)
    return path


def _calls(docker) -> list[str]:
    return docker.with_name("docker.calls").read_text().splitlines()


# ---------------------------------------------------------------------------- argv


def test_argv_has_every_sandbox_flag(tmp_path):
    step = _step(tmp_path)
    argv = DockerRunner(scope="t").argv(step, "t-x-0")
    assert argv[:3] == ["docker", "run", "--rm"]
    assert _flag(argv, "--name") == "t-x-0"
    assert _flag(argv, "--label") == "niome.scope=t"
    assert _flag(argv, "--network") == "none"
    assert _flag(argv, "--user") == container_user()
    assert not _flag(argv, "--user").startswith("0:")
    assert (_flag(argv, "--cpus"), _flag(argv, "--memory"), _flag(argv, "--memory-swap")) == ("4", "16g", "16g")
    assert _flag(argv, "--pids-limit") == "4096"
    assert _flag(argv, "--cap-drop") == "ALL"
    assert _flag(argv, "--security-opt") == "no-new-privileges"
    assert "--read-only" in argv
    assert _flag(argv, "--tmpfs") == "/tmp:rw,exec,size=20g,mode=1777"
    assert _flag(argv, "--ipc") == "private"
    assert _flag(argv, "--pull") == "never"
    assert _values(argv, "-e") == ["HOME=/tmp", "USER=niome", "K=V"]
    assert _values(argv, "-v") == [f"{(tmp_path / 'in').resolve()}:/in:ro", f"{(tmp_path / 'out').resolve()}:/out"]
    assert argv[-4:] == ["img:1", "python", "-c", "print(1)"]
    for absent in ("--privileged", "--gpus", "--entrypoint", "--cap-add"):
        assert absent not in argv


def test_argv_options(tmp_path):
    step = _step(tmp_path, network=True)
    argv = DockerRunner(cpus=2.5, memory="8g", pids_limit=64, tmp_size="1g", gpus=True).argv(step, "n")
    assert _flag(argv, "--network") == "bridge"
    assert _flag(argv, "--gpus") == "all"
    assert (_flag(argv, "--cpus"), _flag(argv, "--memory"), _flag(argv, "--memory-swap")) == ("2.5", "8g", "8g")
    assert _flag(argv, "--pids-limit") == "64"
    assert _flag(argv, "--tmpfs") == "/tmp:rw,exec,size=1g,mode=1777"
    assert argv[-4] == "img:1"


def test_mount_host_is_resolved(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    step = _step(tmp_path, mounts=[Mount(tmp_path / "link" / ".." / "real", "/r")])
    assert _values(DockerRunner().argv(step, "n"), "-v") == [f"{(tmp_path / 'real').resolve()}:/r:ro"]


# ---------------------------------------------------------------------------- user and rw dirs


def test_container_user_is_never_root(monkeypatch):
    monkeypatch.setattr(os, "getuid", lambda: 0)
    monkeypatch.setattr(os, "getgid", lambda: 0)
    assert container_user() == "65534:65534"
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(os, "getgid", lambda: 1001)
    assert container_user() == "1000:1001"


@pytest.mark.parametrize("uid,chowned", [(0, True), (1000, False)])
def test_make_rw_dir(tmp_path, monkeypatch, uid, chowned):
    calls = []
    monkeypatch.setattr(os, "getuid", lambda: uid)
    monkeypatch.setattr(os, "chown", lambda path, u, g: calls.append((path, u, g)))
    target = tmp_path / "a" / "out"
    target.mkdir(parents=True)
    (target / "old.txt").write_text("stale")
    assert make_rw_dir(target) == target
    assert target.is_dir() and list(target.iterdir()) == []
    assert calls == ([(target, 65534, 65534)] if chowned else [])


@pytest.mark.parametrize("uid,chowned", [(0, True), (1000, False)])
def test_make_rw_dir_keeps_content_unless_fresh(tmp_path, monkeypatch, uid, chowned):
    calls = []
    monkeypatch.setattr(os, "getuid", lambda: uid)
    monkeypatch.setattr(os, "chown", lambda path, u, g: calls.append((path, u, g)))
    kept, created = tmp_path / "round", tmp_path / "a" / "ref_bundle"
    (kept / "public").mkdir(parents=True)
    (kept / "public" / "contract.json").write_text("{}")
    assert make_rw_dir(kept, fresh=False) == kept
    assert (kept / "public" / "contract.json").read_text() == "{}"
    assert make_rw_dir(created, fresh=False) == created
    assert created.is_dir() and list(created.iterdir()) == []
    assert calls == ([(kept, 65534, 65534), (created, 65534, 65534)] if chowned else [])  # the dir itself only


# ---------------------------------------------------------------------------- run, via a fake docker CLI


def test_run_writes_log_and_returns_exit_code(tmp_path, docker, monkeypatch):
    monkeypatch.setenv("FAKE_RC", "3")
    log_path = tmp_path / "logs" / "deep" / "step.log"
    res = DockerRunner(scope="t", docker=str(docker)).run(_step(tmp_path), log_path=log_path)
    assert (res.exit_code, res.timed_out, res.log_path) == (3, False, log_path)
    assert log_path.read_text() == "to stdout\nto stderr\n"
    run_call, version_call = _calls(docker)
    assert re.match(r"run --rm --name t-make_examples-P1-[0-9a-f]{8} --label niome.scope=t ", run_call)
    assert version_call == "version"


def test_run_success_skips_the_daemon_check(tmp_path, docker):
    res = DockerRunner(docker=str(docker)).run(_step(tmp_path), log_path=tmp_path / "step.log")
    assert (res.exit_code, res.timed_out) == (0, False)
    assert [c.split()[0] for c in _calls(docker)] == ["run"]


def test_run_starts_the_client_in_its_own_session(tmp_path, docker):
    DockerRunner(docker=str(docker)).run(_step(tmp_path), log_path=tmp_path / "step.log")
    # A Ctrl-C at the owner's terminal (its process group) must not reach the step.
    assert int(docker.with_name("docker.sid").read_text()) != os.getsid(0)


@pytest.mark.parametrize("client_hangs", [False, True])
def test_run_timeout_kills_the_container(tmp_path, docker, monkeypatch, client_hangs):
    monkeypatch.setenv("FAKE_SLEEP", "60")
    if client_hangs:  # `docker kill` does not end the client: the container is removed and the client killed
        monkeypatch.setenv("FAKE_KILL_NOOP", "1")
        monkeypatch.setattr(runner, "KILL_WAIT_S", 0.2)
    start = time.monotonic()
    res = DockerRunner(docker=str(docker)).run(_step(tmp_path, timeout_s=0.5), log_path=tmp_path / "step.log")
    assert res.timed_out
    assert time.monotonic() - start < 10
    run_call, *control = _calls(docker)
    name = run_call.split()[3]
    assert control == [f"kill {name}"] + ([f"rm -f {name}"] if client_hangs else [])


def test_run_docker_missing_or_daemon_down(tmp_path, docker, monkeypatch):
    with pytest.raises(RunnerError) as e:
        DockerRunner(docker=str(tmp_path / "nope")).run(_step(tmp_path), log_path=tmp_path / "step.log")
    assert e.value.code == "DOCKER_UNAVAILABLE"
    monkeypatch.setenv("FAKE_RC", "1")
    monkeypatch.setenv("FAKE_VERSION_RC", "1")
    with pytest.raises(RunnerError) as e:
        DockerRunner(docker=str(docker)).run(_step(tmp_path), log_path=tmp_path / "step.log")
    assert e.value.code == "DOCKER_UNAVAILABLE"


def test_image_id(docker):
    r = DockerRunner(docker=str(docker))
    assert r.image_id("present:1") == "sha256:abc"
    assert r.image_id("absent:1") is None
    with pytest.raises(RunnerError) as e:
        r.image_id("daemon-down:1")
    assert e.value.code == "DOCKER_UNAVAILABLE"


def test_remove_leftovers(docker):
    assert DockerRunner(scope="t", docker=str(docker)).remove_leftovers() == 2
    assert _calls(docker) == ["ps -aq --filter label=niome.scope=t", "rm -f c1 c2"]


# ---------------------------------------------------------------------------- fake runner


def test_fake_runner(tmp_path):
    def make_examples(step: Step) -> int:
        out = next(m.host for m in step.mounts if not m.ro)
        (out / "examples.txt").write_text(step.name)
        return 0

    fake = FakeRunner({"make_examples": make_examples, "make": lambda step: 7,
                       "call": lambda step: runner.StepResult(9, True, tmp_path / "other.log")})
    (tmp_path / "out").mkdir()
    res = fake.run(_step(tmp_path), log_path=tmp_path / "logs" / "a.log")
    assert (res.exit_code, res.timed_out) == (0, False)
    assert (tmp_path / "out" / "examples.txt").read_text() == "make_examples P1"
    assert (tmp_path / "logs" / "a.log").exists()
    assert fake.run(_step(tmp_path, name="make_dump"), log_path=tmp_path / "b.log").exit_code == 7
    assert fake.run(_step(tmp_path, name="call_variants"), log_path=tmp_path / "c.log").timed_out
    assert fake.run(_step(tmp_path, name="other"), log_path=tmp_path / "d.log").exit_code == 0
    assert [s.name for s in fake.steps] == ["make_examples P1", "make_dump", "call_variants", "other"]
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", fake.image_id("img:1"))
    assert fake.remove_leftovers() == 0
