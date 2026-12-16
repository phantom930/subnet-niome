"""Merged configuration: flag > environment > config file > built-in default (doc §9.3).

Every value remembers where it came from, so `niome config show` can print it.
"""

from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml

from .errors import ConfigError

DEFAULTS: dict[str, Any] = {
    "network": "local",
    "netuid": None,
    "mechid": 0,
    "fee_tao": "0.2",
    "target": None,
    "target_label": "NIOME fee account",
    "owner_hotkey": None,
    "api_url": "http://127.0.0.1:8055",
    "version_key": 0,
    "home": "~/.niome",
    "wallet": {"name": "owner", "hotkey": "default", "path": "~/.bittensor/wallets"},
    "rounds": {
        # Blocks from open to commit_deadline.
        "commit_blocks": 120,
        # A miner refuses to commit when fewer blocks than this remain.
        "commit_margin_blocks": 4,
        # `owner serve all`: open created rounds and run verify/evaluate/score/close.
        "auto_advance": True,
        # `owner serve all`: create and open the next round after a close.
        "auto_create": True,
        # `owner serve all`: publish a closed round's score (and destroy its decryption key).
        "auto_publish": True,
        "destroy_keys_after_publish": True,
        # Bundle rounds: a miner may move its bundle (same commit, new Hugging Face repo) and a failing
        # download is retried until this many blocks after the commit deadline.
        "fetch_grace_blocks": 100,
        # Most submissions evaluated per round (first paid commits first); 0 = no cap.
        "max_evaluated": 0,
    },
    "weights": {
        "tracks": {"short_read": 0.2, "long_read": 0.8},
        "mu": 0.05,
        # UID that receives unregistered/leftover weight; null = the owner hotkey's UID.
        "burn_uid": None,
        # Force the owner's on-chain vector, e.g. {48: 1.0}; null = computed from scores.
        "force_uids": None,
        # How long a published vector stays valid for copiers.
        "valid_for_blocks": 7200,
        # On-chain set interval; null means max(tempo, weights_rate_limit + 1).
        "set_interval_blocks": None,
        # Re-issue interval of the signed vector; null means tempo.
        "reissue_blocks": None,
    },
    "owner": {
        "db": None,  # default: <home>/owner/<netuid>.sqlite
        "adapter": "mock",
        "mock_scores": None,
        "workdir": None,  # default: <home>/owner/<netuid>/work
        "api_host": "127.0.0.1",
        "api_port": 8055,
        "poll_seconds": 1.0,
        # First block the watcher reads when it has no cursor; null = current finalized.
        "start_block": None,
        # Per client IP, every route.
        "rate_limit_per_minute": 120,
        # Precheck reads the chain: per client IP and per hotkey, concurrency cap, identical-request cache.
        "precheck_per_minute": 20,
        "precheck_concurrency": 8,
        "precheck_cache_seconds": 2.0,
        # Largest POST body; a Content-Length is required.
        "max_body_bytes": 4096,
        # Bound on clients tracked by each rate limiter.
        "limiter_max_keys": 50000,
        # Round secrets (bundle decryption keys, master seeds) and the sketch salt; default
        # <home>/owner/<netuid>/keys. Must lie outside the workdir.
        "keys_dir": None,
        # Run the mock adapter in bundle mode (encrypted URL submissions), for tests and localnet.
        "mock_requires_bundle": False,
        "worker": {
            # service: steps queue jobs and answer NotReady until a worker (`owner serve all|worker`)
            # has run them. inline: each step runs its jobs before returning (tests, localnet).
            "mode": "service",
            # One per track: the tracks prepare in parallel (two prepares of one track never do: they
            # share its reference bundle). Other pools run beside them.
            "prepare_slots": 1,
            # auto: what the machine fits at task.limits (cpus, memory), minus the other pools.
            "heavy_slots": "auto",
            "light_slots": 2,
            "fetch_slots": 4,
            # Base delay of job retries (doubles per attempt, at most 15 min) and of bundle re-fetches.
            "retry_s": 30,
        },
    },
    "miner": {
        # Before a commit the owner API prechecks it; a payment not finalized yet is waited for this long.
        "precheck_wait_seconds": 60.0,
        "precheck_poll_seconds": 3.0,
    },
    "task": {
        "adapter": None,  # overrides owner.adapter: mock | uc04_v060
        # uc04_v060: the uc04sim round config of each track (paths relative to this file).
        "configs": {"short_read": None, "long_read": None},
        # get_reference.sh output: the FASTA, its .fai and the bwa index files.
        "reference_dir": None,
        "reference_name": "GRCh38_full_analysis_set_plus_decoy_hla.fa",
        # uc04sim: the release commit plus uc04_v060/uc04sim-sv-windows.patch (README: building the image).
        "images": {"uc04sim": "uc04sim:0.6.0-sv-windows", "deepvariant": "google/deepvariant:1.6.1"},
        "gpu": False,
        # Per container step.
        "limits": {"cpus": 4, "memory": "16g", "tmp_size": "20g", "pids_limit": 4096, "patient_timeout_s": 1800},
        "bundle_max_bytes": 536870912,
        # Two models closer than this (size-weighted relative L2) are copies.
        "near_copy_eps": 0.001,
        # Owner downloads of bundles from miners' public Hugging Face repos (anonymous; huggingface_hub's
        # HF_HUB_DOWNLOAD_TIMEOUT etc. apply). A bundle is rejected as unreachable only after
        # min_attempts failed attempts spread over min_span_s, and after the fetch grace.
        "fetch": {"min_attempts": 3, "min_span_s": 1800},
    },
    "validator": {
        "max_staleness_blocks": 600,
        "poll_seconds": 2.0,
        # Copy interval; null means max(tempo, weights_rate_limit + 1).
        "set_interval_blocks": None,
    },
}

# Top-level CLI flags and their environment variables. Key = dotted config path.
ENV_VARS: dict[str, str] = {
    "network": "BT_NETWORK",
    "netuid": "NIOME_NETUID",
    "wallet.name": "BT_WALLET",
    "wallet.hotkey": "BT_WALLET_HOTKEY",
    "wallet.path": "BT_WALLET_PATH",
    "api_url": "NIOME_API",
    "home": "NIOME_HOME",
}

INT_KEYS = {"netuid", "mechid", "version_key"}
# Miner fee transfers are signed with a short mortal era so a transfer whose
# outcome is unknown (crash, timeout) is provably dead PAY_IN_FLIGHT_BLOCKS
# after it was sent; the miner waits that long before paying again.
PAY_ERA_BLOCKS = 16
PAY_IN_FLIGHT_BLOCKS = 2 * PAY_ERA_BLOCKS

SS58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{46,48}$")


def _get(d: dict, dotted: str) -> Any:
    cur: Any = d
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise KeyError(dotted)
        cur = cur[part]
    return cur


def _set(d: dict, dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    cur = d
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value


def _flatten(d: dict, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and k != "tracks":
            out.update(_flatten(v, key + "."))
        else:
            out[key] = v
    return out


def default_config_paths() -> list[Path]:
    return [Path("~/.niome/config.yaml").expanduser(), Path("config/subnet.yaml")]


@dataclass
class Config:
    data: dict[str, Any]
    sources: dict[str, str] = field(default_factory=dict)
    path: Path | None = None

    # ---- generic access -------------------------------------------------
    def get(self, dotted: str, default: Any = None) -> Any:
        try:
            return _get(self.data, dotted)
        except KeyError:
            return default

    def flat(self) -> dict[str, Any]:
        return _flatten(self.data)

    # ---- typed accessors --------------------------------------------------
    @property
    def network(self) -> str:
        return str(self.data["network"])

    @property
    def netuid(self) -> int:
        v = self.data.get("netuid")
        if v is None:
            raise ConfigError("CONFIG_MISSING", "netuid is not set",
                              hint="pass --netuid, set NIOME_NETUID or netuid in the config file")
        return int(v)

    @property
    def mechid(self) -> int:
        return int(self.data.get("mechid") or 0)

    @property
    def version_key(self) -> int:
        return int(self.data.get("version_key") or 0)

    @property
    def fee_rao(self) -> int:
        return tao_to_rao(self.data["fee_tao"])

    @property
    def target(self) -> str:
        v = self.data.get("target")
        if not v:
            raise ConfigError("CONFIG_MISSING", "target (payment address) is not set")
        return str(v)

    @property
    def owner_hotkey(self) -> str:
        v = self.data.get("owner_hotkey")
        if not v:
            raise ConfigError("CONFIG_MISSING", "owner_hotkey is not set")
        return str(v)

    @property
    def api_url(self) -> str:
        return str(self.data["api_url"]).rstrip("/")

    @property
    def home(self) -> Path:
        return Path(str(self.data["home"])).expanduser()

    @property
    def wallet_name(self) -> str:
        return str(self.get("wallet.name"))

    @property
    def wallet_hotkey(self) -> str:
        return str(self.get("wallet.hotkey"))

    @property
    def wallet_path(self) -> str:
        return str(Path(str(self.get("wallet.path"))).expanduser())

    @property
    def tracks(self) -> dict[str, float]:
        return {str(k): float(v) for k, v in (self.get("weights.tracks") or {}).items()}

    def resolve_path(self, value: str | None) -> Path | None:
        """Resolve a path from the config file relative to the file's folder."""
        if not value:
            return None
        p = Path(str(value)).expanduser()
        if not p.is_absolute() and self.path is not None:
            p = self.path.parent / p
        return p

    @property
    def owner_db_path(self) -> Path:
        p = self.resolve_path(self.get("owner.db"))
        return p or self.home / "owner" / f"{self.netuid}.sqlite"

    @property
    def owner_workdir(self) -> Path:
        p = self.resolve_path(self.get("owner.workdir"))
        return p or self.home / "owner" / str(self.netuid) / "work"

    @property
    def mock_scores_path(self) -> Path | None:
        return self.resolve_path(self.get("owner.mock_scores"))

    @property
    def adapter_name(self) -> str:
        return str(self.get("task.adapter") or self.get("owner.adapter") or "mock")

    @property
    def owner_keys_dir(self) -> Path:
        p = self.resolve_path(self.get("owner.keys_dir"))
        return p or self.home / "owner" / str(self.netuid) / "keys"

    @property
    def owner_bundles_dir(self) -> Path:
        return self.home / "owner" / str(self.netuid) / "bundles"

    @property
    def owner_sketch_dir(self) -> Path:
        return self.home / "owner" / str(self.netuid) / "sketches"

    @property
    def bundle_max_bytes(self) -> int:
        return int(self.get("task.bundle_max_bytes"))

    def worker_slots(self) -> dict[str, int]:
        """Slots per job pool. heavy_slots `auto` = what the machine fits at task.limits, minus the other pools."""
        slots = {pool: int(self.get(f"owner.worker.{pool}_slots")) for pool in ("prepare", "light", "fetch")}
        heavy = self.get("owner.worker.heavy_slots")
        if heavy in (None, "auto"):
            cpus = float(self.get("task.limits.cpus"))
            mem = parse_bytes(self.get("task.limits.memory"))
            ram = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
            budget = min(int((os.cpu_count() or 1) // cpus), int(ram // mem))
            heavy = max(1, budget - slots["light"] - slots["prepare"])
        slots["heavy"] = int(heavy)
        return slots

    def describe(self) -> dict[str, dict[str, Any]]:
        """Every flat key with its value and source, for `config show`."""
        return {k: {"value": v, "source": self.sources.get(k, "default")}
                for k, v in sorted(self.flat().items())}

    def validate(self, *, role: str | None = None) -> list[str]:
        """Return a list of problems; empty means valid."""
        problems: list[str] = []
        try:
            n = self.netuid
            if n < 0 or n > 65535:
                problems.append("netuid must be in 0..65535")
        except ConfigError as e:
            problems.append(e.message)
        try:
            if self.fee_rao <= 0:
                problems.append("fee_tao must be > 0")
        except ConfigError as e:
            problems.append(e.message)
        for key in ("target", "owner_hotkey"):
            v = self.data.get(key)
            if not v:
                problems.append(f"{key} is not set")
            elif not SS58_RE.fullmatch(str(v)):
                problems.append(f"{key} is not an SS58 address: {v!r}")
        tracks = self.tracks
        if not tracks:
            problems.append("weights.tracks is empty")
        elif any(s < 0 for s in tracks.values()) or abs(sum(tracks.values()) - 1.0) > 1e-9:
            problems.append("weights.tracks shares must be >= 0 and sum to 1")
        if float(self.get("weights.mu", 0)) < 0:
            problems.append("weights.mu must be >= 0")
        if int(self.get("rounds.commit_blocks", 0)) <= int(self.get("rounds.commit_margin_blocks", 0)):
            problems.append("rounds.commit_blocks must exceed rounds.commit_margin_blocks")
        if int(self.get("weights.valid_for_blocks", 0)) <= 0:
            problems.append("weights.valid_for_blocks must be > 0")
        if self.get("owner.worker.mode") not in ("service", "inline"):
            problems.append("owner.worker.mode must be service or inline")
        try:
            keys, work = self.owner_keys_dir.resolve(), self.owner_workdir.resolve()
            if keys == work or work in keys.parents:
                problems.append("owner.keys_dir must lie outside owner.workdir")
        except ConfigError:
            pass  # netuid missing: reported above
        if self.adapter_name == "uc04_v060":
            problems.extend(self._uc04_problems())
        return problems

    def _uc04_problems(self) -> list[str]:
        import json  # noqa: PLC0415

        from .tasks.uc04_v060.adapter import Uc04Adapter  # noqa: PLC0415

        problems = []
        for track in self.tracks:
            tech = Uc04Adapter.TECHNOLOGY.get(track)
            if tech is None:
                problems.append(f"weights.tracks: uc04 has no track {track!r} "
                                f"(tracks: {sorted(Uc04Adapter.TECHNOLOGY)})")
                continue
            p = self.resolve_path(self.get(f"task.configs.{track}"))
            if p is None or not p.is_file():
                problems.append(f"task.configs.{track}: uc04sim round config not found: {p}")
                continue
            try:
                got = json.loads(p.read_text()).get("technology")
            except ValueError as e:
                problems.append(f"task.configs.{track}: {e}")
                continue
            if got != tech:
                problems.append(f"task.configs.{track}: technology is {got!r}, the track needs {tech!r}")
        ref = self.resolve_path(self.get("task.reference_dir"))
        name = str(self.get("task.reference_name"))
        if ref is None:
            problems.append("task.reference_dir is not set")
        else:
            for suffix in ("", ".fai", ".bwt", ".sa", ".pac", ".ann", ".amb"):
                if not (ref / f"{name}{suffix}").is_file():
                    problems.append(f"task.reference_dir: missing {name}{suffix}")
        return problems

    def warnings(self) -> list[str]:
        """Settings that work but are probably not what you want."""
        out: list[str] = []
        usable = int(self.get("rounds.commit_blocks", 0)) - int(self.get("rounds.commit_margin_blocks", 0))
        if usable <= PAY_IN_FLIGHT_BLOCKS:
            out.append(f"rounds.commit_blocks - rounds.commit_margin_blocks = {usable} <= {PAY_IN_FLIGHT_BLOCKS}: "
                       "a miner whose payment was lost waits that many blocks before retrying and may miss the round")
        return out


def parse_bytes(value: Any) -> int:
    """Docker-style sizes: 16g, 16gb, 16GiB, 512m, 1024k or plain bytes (binary units)."""
    text = str(value).strip().lower().removesuffix("b").removesuffix("i")
    units = {"k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}
    if text and text[-1] in units:
        return int(float(text[:-1]) * units[text[-1]])
    return int(text)


def tao_to_rao(value: Any) -> int:
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise ConfigError("CONFIG_INVALID", f"not a TAO amount: {value!r}") from None
    if not d.is_finite() or d < 0:
        raise ConfigError("CONFIG_INVALID", f"not a TAO amount: {value!r}")
    rao = d * Decimal(10**9)
    if rao != rao.to_integral_value():
        raise ConfigError("CONFIG_INVALID", f"TAO amount has more than 9 decimals: {value!r}")
    return int(rao)


def rao_to_tao_str(rao: int) -> str:
    d = (Decimal(int(rao)) / Decimal(10**9)).normalize()
    s = format(d, "f")
    return s


def _merge(base: dict, over: dict, sources: dict[str, str], label: str, prefix: str = "") -> None:
    for k, v in over.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and isinstance(base.get(k), dict) and k != "tracks":
            _merge(base[k], v, sources, label, key + ".")
        else:
            base[k] = v
            if isinstance(v, dict):
                sources[key] = label
            else:
                sources[key] = label


def load_config(path: str | Path | None = None, overrides: dict[str, Any] | None = None,
                env: dict[str, str] | None = None) -> Config:
    """Build the merged config.

    `overrides` holds CLI flag values keyed by dotted path (None = not given).
    """
    env = dict(os.environ) if env is None else env
    data = copy.deepcopy(DEFAULTS)
    sources: dict[str, str] = {}

    file_path: Path | None = None
    if path:
        file_path = Path(path).expanduser()
        if not file_path.exists():
            raise ConfigError("CONFIG_NOT_FOUND", f"config file not found: {file_path}")
    elif env.get("NIOME_CONFIG"):
        file_path = Path(env["NIOME_CONFIG"]).expanduser()
        if not file_path.exists():
            raise ConfigError("CONFIG_NOT_FOUND", f"NIOME_CONFIG points to a missing file: {file_path}")
    else:
        for cand in default_config_paths():
            if cand.exists():
                file_path = cand
                break
    if file_path is not None:
        try:
            loaded = yaml.safe_load(file_path.read_text()) or {}
        except yaml.YAMLError as e:
            raise ConfigError("CONFIG_INVALID", f"{file_path}: {e}") from None
        if not isinstance(loaded, dict):
            raise ConfigError("CONFIG_INVALID", f"{file_path}: top level must be a mapping")
        _merge(data, loaded, sources, f"file:{file_path}")
        file_path = file_path.resolve()

    for dotted, var in ENV_VARS.items():
        if env.get(var) not in (None, ""):
            _set(data, dotted, env[var])
            sources[dotted] = f"env:{var}"

    for dotted, value in (overrides or {}).items():
        if value is not None:
            _set(data, dotted, value)
            sources[dotted] = "flag"

    for key in INT_KEYS:
        v = data.get(key)
        if v is not None and v != "":
            try:
                data[key] = int(v)
            except (TypeError, ValueError):
                raise ConfigError("CONFIG_INVALID", f"{key} must be an integer, got {v!r}") from None
    return Config(data=data, sources=sources, path=file_path)


STARTER_CONFIG = """\
# NIOME subnet config. Precedence: flag > env > this file > built-in default.
network: local            # finney | test | local | ws://...
netuid: 2
fee_tao: "1.0"            # submission fee, free TAO
target: null              # SS58 address that receives fees
target_label: NIOME fee account
owner_hotkey: null        # subnet owner hotkey; signs the weight vector
api_url: http://127.0.0.1:8055
version_key: 0
wallet: {name: default, hotkey: default, path: ~/.bittensor/wallets}
rounds: {commit_blocks: 120, commit_margin_blocks: 4, auto_advance: true, auto_create: true}
weights:
  tracks: {short_read: 0.5, long_read: 0.5}
  mu: 0.01
  valid_for_blocks: 7200
owner: {adapter: mock, mock_scores: mock_scores.yaml, api_host: 127.0.0.1, api_port: 8055}
validator: {max_staleness_blocks: 600}
# The real task (uc04sim 0.6.0 tracks run through DeepVariant / Sniffles2 in Docker):
# task:
#   adapter: uc04_v060
#   configs: {short_read: configs/round_short.json, long_read: configs/round_ont.json}
#   reference_dir: /data/uc04/grch38
#   limits: {cpus: 4, memory: 16g}
"""
