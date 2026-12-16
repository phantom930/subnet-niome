"""Mock task adapter: no GPU, no data. Scores come from a YAML file you control.

`mock_scores.yaml`:

    "*":                      # any round
      5F...hotkeyA: {short_read: 0.82}            # long_read left out => not submitted
    r0002:                    # this round only; overrides "*" for listed hotkeys
      5F...hotkeyA: {short_read: 0.70, long_read: 0.75}
      5G...hotkeyB: {short_read: {final: 0.9, gate: rejected}}

A hotkey that is in neither section gets a deterministic score in
[0.55, 0.85] derived from its commit hash, on every track. The baseline is
fixed at 0.60, every scored submission passes the gate (`accepted`) unless the
file says otherwise, and reward_over_baseline = final - baseline.

Bundle mode (`requires_bundle=True`, for tests and localnet): submissions are
encrypted bundles, so each track gets the weights dir intake extracted,
`<...>/<hotkey>/<commit_hash>/<track>/`. `validate_submission` reads every file
in it as one tensor (its bytes as float values): the fingerprint, the sketch and
the exact distance to the mock stock model (`MOCK_STOCK_FILES`) are computed on
those bytes, so copies and near-copies behave as with real weights. An empty dir
or a file named `INVALID` fails validation.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Optional

import yaml

from ..core.bundle import CKPT_FILES
from ..core.similarity import Dump, dump_from_values, exact_distance, fingerprint, make_sketch
from .base import GATE_ACCEPTED, PreparedRound, TrackResult, Verdict

BASELINE_FINAL = 0.60
CI_HALF_WIDTH = 0.03
NOT_SUBMITTED = "not_submitted"
# The mock "stock model", by checkpoint file name: a bundle track with exactly these files is a stock copy.
MOCK_STOCK_FILES = dict(zip(CKPT_FILES, (b"niome-mock-stock-data", b"niome-mock-stock-index")))


def _bytes_dump(files: dict[str, bytes]) -> Dump:
    """One tensor per file, sorted by name, whose values are the file's bytes."""
    return dump_from_values([(name, (len(data),), list(data)) for name, data in sorted(files.items())])


MOCK_STOCK = _bytes_dump(MOCK_STOCK_FILES)


class MockAdapter:
    task_id = "mock"
    version = "0.1.0"
    release: dict = {}
    images: dict[str, str] = {}
    tracks: tuple[str, ...] = ("short_read", "long_read")
    realism_gate_passed = False

    def __init__(self, scores_path: Optional[Path] = None, tracks: Optional[tuple[str, ...]] = None,
                 requires_bundle: bool = False):
        self.scores_path = Path(scores_path) if scores_path else None
        if tracks:
            self.tracks = tuple(tracks)
        self.requires_bundle = requires_bundle

    # -- round preparation ---------------------------------------------------
    def prepare_round(self, round_id: str, track: str, workdir: Path, seed_file: Optional[Path] = None) -> PreparedRound:
        d = Path(workdir) / round_id / track
        d.mkdir(parents=True, exist_ok=True)
        manifest = {"task": self.task_id, "version": self.version, "round_id": round_id, "track": track,
                    "patients": 0}
        raw = json.dumps(manifest, sort_keys=True).encode()
        (d / "eval_manifest.json").write_bytes(raw)
        return PreparedRound(round_id=round_id, track=track, workdir=d,
                             eval_manifest=hashlib.sha256(raw).hexdigest())

    def load_prepared(self, round_id: str, track: str, workdir: Path, contract_track: dict) -> PreparedRound:
        return PreparedRound(round_id=round_id, track=track, workdir=Path(workdir) / round_id / track,
                             eval_manifest=str(contract_track.get("eval_manifest", "")))

    def public_contract(self, prepared: PreparedRound) -> dict:
        return {"task": self.task_id, "version": self.version, "track": prepared.track,
                "eval_manifest": prepared.eval_manifest}

    def validate_submission(self, track: str, weights_dir: Optional[Path], *, salt: bytes) -> Verdict:
        if not self.requires_bundle:
            return Verdict(True)
        files = {p.name: p.read_bytes() for p in weights_dir.iterdir() if p.is_file()}
        if not files or "INVALID" in files:
            return Verdict(False, "VALIDATION_FAILED: the mock weights dir is empty or has an INVALID file")
        dump = _bytes_dump(files)
        return Verdict(True, fingerprint=fingerprint(dump), sketch=make_sketch(dump, salt),
                       details={"stock_distance": exact_distance(dump, MOCK_STOCK)})

    def baselines(self, track: str) -> list[str]:
        return ["baseline"]

    # -- evaluation ---------------------------------------------------------------
    def run_baselines(self, prepared: PreparedRound, track: str) -> None:
        """Nothing to run: the baseline score is fixed."""

    def run_submission(self, prepared: PreparedRound, track: str, name: str, weights_dir: Optional[Path]) -> Path:
        out = prepared.workdir / "calls" / name
        out.mkdir(parents=True, exist_ok=True)
        info: dict[str, Any] = {"name": name}
        if weights_dir is not None:
            submission = Path(weights_dir) / "submission.json"
            if submission.exists():
                info.update(json.loads(submission.read_text()))
            else:  # bundle layout: <...>/<hotkey>/<commit_hash>/<track>
                info["commit_hash"] = Path(weights_dir).parent.name
        (out / "calls.json").write_text(json.dumps(info, sort_keys=True))
        return out

    def _load_scores(self) -> dict:
        if not self.scores_path or not self.scores_path.exists():
            return {}
        data = yaml.safe_load(self.scores_path.read_text()) or {}
        return data if isinstance(data, dict) else {}

    def _entry(self, round_id: str, name: str) -> Optional[dict]:
        data = self._load_scores()
        for key in (round_id, "*"):
            section = data.get(key) or {}
            if isinstance(section, dict) and name in section:
                entry = section[name]
                return entry if isinstance(entry, dict) else {}
        return None

    @staticmethod
    def _derived(commit_hash: str, track: str) -> float:
        # Keyed by track name, so the score does not depend on the configured track order.
        h = hashlib.sha256(f"{commit_hash}:{track}".encode()).hexdigest()
        return round(0.55 + (int(h[:8], 16) / 0xFFFFFFFF) * 0.30, 6)

    def score(self, prepared: PreparedRound, track: str, names: list[str],
              dry_run: bool = False) -> list[TrackResult]:
        """The mock writes nothing while scoring, so a dry run is the same call."""
        results: list[TrackResult] = []
        for name in names:
            if name in self.baselines(track):
                results.append(self._result(name, BASELINE_FINAL, GATE_ACCEPTED, {"baseline": True}))
                continue
            entry = self._entry(prepared.round_id, name)
            if entry is not None:
                value = entry.get(track)
                if value is None:
                    continue  # track left out of the file: not submitted
                if isinstance(value, dict):
                    final = float(value.get("final", 0.0))
                    gate = str(value.get("gate", GATE_ACCEPTED))
                else:
                    final, gate = float(value), GATE_ACCEPTED
                results.append(self._result(name, final, gate, {"source": "mock_scores"}))
                continue
            calls = prepared.workdir / "calls" / name / "calls.json"
            commit_hash = ""
            if calls.exists():
                commit_hash = json.loads(calls.read_text()).get("commit_hash", "")
            results.append(self._result(name, self._derived(commit_hash or name, track), GATE_ACCEPTED,
                                        {"source": "derived_from_commit_hash"}))
        return results

    @staticmethod
    def _result(name: str, final: float, gate: str, details: dict) -> TrackResult:
        return TrackResult(name=name, gate=gate, final=final,
                           ci95=(round(final - CI_HALF_WIDTH, 6), round(final + CI_HALF_WIDTH, 6)),
                           reward_over_baseline=round(final - BASELINE_FINAL, 6), details=details)
