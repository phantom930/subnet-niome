"""Sandboxed container steps for task adapters.

Every heavy or untrusted piece of work an adapter does (uc04sim prepare steps,
DeepVariant on a miner's weights, the scorer) is one `Step`: one `docker run` of
a local image with explicit mounts. Adapters hand steps to a runner:
`DockerRunner` here, `tests/fakerunner.FakeRunner` in tests.

The sandbox is always on (`DockerRunner.argv`): no network unless the step asks
for it, a non-root user (`container_user`), every capability dropped, no new
privileges, a read-only root filesystem with a tmpfs `/tmp`, cpu/memory/pids
limits (no extra swap) and `--pull never`, so only images already on the host
run. `/tmp` is mounted `exec` and the IPC namespace is private because
DeepVariant's binaries unpack native libraries into `/tmp` and call_variants
needs `/dev/shm`. `HOME` is `/tmp`, the only writable place besides the mounts.

Container names carry a random suffix, so two runs never collide. Every
container is labelled with the runner's scope: after a crash, the single worker
removes what is left with `remove_leftovers`. A step's `timeout_s` is enforced
from the host: when it passes, the container is killed. The docker client runs in
its own session, so a Ctrl-C meant for the owner process does not reach the step
(its exit would read as the step's own failure). A missing image ends a step with
docker's own exit code 125; `image_id` tells whether it is present.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

NOBODY = 65534
CONTROL_TIMEOUT_S = 120.0  # short docker commands (inspect, kill, ps, rm)
KILL_WAIT_S = 30.0         # after `docker kill`, how long to wait for the client to exit
_NAME_BAD_RE = re.compile(r"[^A-Za-z0-9_.-]+")


class RunnerError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Mount:
    host: Path
    ctr: str
    ro: bool = True


@dataclass
class Step:
    name: str
    image: str
    argv: list[str]
    mounts: list[Mount]
    timeout_s: float
    network: bool = False
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class StepResult:
    exit_code: int
    timed_out: bool
    log_path: Path


def container_user() -> str:
    """The `uid:gid` every step runs as: this process's own, or nobody when it is root."""
    if os.getuid() == 0:
        return f"{NOBODY}:{NOBODY}"
    return f"{os.getuid()}:{os.getgid()}"


def own(path: Path) -> None:
    """Hand a host file or directory to the container user (only needed when this process is root)."""
    if os.getuid() == 0:
        os.chown(path, NOBODY, NOBODY)


def make_rw_dir(path: Path, *, fresh: bool = True) -> Path:
    """A directory the container user can write: fresh and empty (removed first if it exists), or with
    `fresh=False` an existing one kept with its content (created if missing). Only the directory itself
    is chowned."""
    if fresh and path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)
    own(path)
    return path


class DockerRunner:
    def __init__(self, *, cpus: float = 4, memory: str = "16g", pids_limit: int = 4096, tmp_size: str = "20g",
                 gpus: bool = False, scope: str = "niome", docker: str = "docker"):
        self.cpus = cpus
        self.memory = memory
        self.pids_limit = pids_limit
        self.tmp_size = tmp_size
        self.gpus = gpus
        self.scope = scope
        self.docker = docker

    def argv(self, step: Step, name: str) -> list[str]:
        """The full `docker run` command for `step` as container `name`."""
        cmd = [self.docker, "run", "--rm", "--name", name, "--label", f"niome.scope={self.scope}",
               "--network", "bridge" if step.network else "none",
               "--user", container_user(),
               "--cpus", str(self.cpus), "--memory", self.memory, "--memory-swap", self.memory,
               "--pids-limit", str(self.pids_limit),
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
               "--tmpfs", f"/tmp:rw,exec,size={self.tmp_size},mode=1777",
               "--ipc", "private", "--pull", "never",
               # USER too: micromamba entrypoints (uc04sim) otherwise reset HOME for a numeric --user.
               "-e", "HOME=/tmp", "-e", "USER=niome"]
        for key, value in step.env.items():
            cmd += ["-e", f"{key}={value}"]
        for m in step.mounts:
            cmd += ["-v", f"{m.host.resolve()}:{m.ctr}" + (":ro" if m.ro else "")]
        if self.gpus:
            cmd += ["--gpus", "all"]
        return cmd + [step.image, *step.argv]

    def run(self, step: Step, *, log_path: Path) -> StepResult:
        """Run `step` to its exit or its timeout; stdout and stderr go to `log_path`."""
        name = f"{self.scope}-{_NAME_BAD_RE.sub('-', step.name)}-{secrets.token_hex(4)}"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "wb") as out:
            try:
                proc = subprocess.Popen(self.argv(step, name), stdin=subprocess.DEVNULL, stdout=out,
                                        stderr=subprocess.STDOUT, start_new_session=True)
            except OSError as e:
                raise RunnerError("DOCKER_UNAVAILABLE", f"cannot run {self.docker}: {e}") from None
            try:
                code = proc.wait(timeout=step.timeout_s)
            except subprocess.TimeoutExpired:
                log.warning("step %s timed out after %gs: killing container %s", step.name, step.timeout_s, name)
                self._docker("kill", name)
                try:
                    code = proc.wait(timeout=KILL_WAIT_S)
                except subprocess.TimeoutExpired:
                    # The client hangs, or the container was created after the kill: remove it, stop the client.
                    self._docker("rm", "-f", name)
                    proc.kill()
                    code = proc.wait()
                return StepResult(code, True, log_path)
        # `docker run` also exits non-zero when the daemon is down: tell that apart from a failed step.
        if code != 0 and self._docker("version").returncode != 0:
            raise RunnerError("DOCKER_UNAVAILABLE", f"step {step.name}: the docker daemon is not reachable")
        return StepResult(code, False, log_path)

    def image_id(self, ref: str) -> str | None:
        """The local image ID (`sha256:…`) of `ref`, or None when the image is not on the host."""
        res = self._docker("image", "inspect", "-f", "{{.Id}}", ref)
        if res.returncode == 0:
            return res.stdout.strip()
        if "no such image" in res.stderr.lower():
            return None
        raise RunnerError("DOCKER_UNAVAILABLE", f"docker image inspect {ref}: {res.stderr.strip()}")

    def remove_leftovers(self) -> int:
        """Force-remove every container of this scope; only call it while no step of the scope runs."""
        res = self._docker("ps", "-aq", "--filter", f"label=niome.scope={self.scope}")
        if res.returncode != 0:
            raise RunnerError("DOCKER_UNAVAILABLE", f"docker ps: {res.stderr.strip()}")
        ids = res.stdout.split()
        if ids:
            self._docker("rm", "-f", *ids)
        return len(ids)

    def _docker(self, *args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([self.docker, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                  timeout=CONTROL_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise RunnerError("DOCKER_UNAVAILABLE", f"docker {args[0]}: {e}") from None
