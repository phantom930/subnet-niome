"""uc04sim 0.6.0 task adapter: DeepVariant 1.6.1 weights scored on uc04sim rounds.

Each track of a round (short_read: Illumina reads and the WGS model; long_read: ONT reads and the
ONT_R104 model) is one uc04sim round, prepared in the uc04sim image: build-reference (shared by the
track's rounds), design-round (the only step that sees the master seed), render, qc with at most two
redesigns of the failed patients, seal. Every model is called on the same DeepVariant examples:
make_examples runs once per patient in the baseline job, then each model (the stock checkpoint, each
miner's) is one call_variants + postprocess_variants container per patient. long_read adds Sniffles2
deletions, called once per patient and merged into each model's calls (`<model>_sv`). uc04sim's
evaluate scores the calls.

The uc04sim image is the release commit plus `uc04sim-sv-windows.patch` (next to this file): build-reference
of the long_read track reads each catalogue deletion's long reads in a window of its own locus, not one
window per chromosome (tens of Mb, which ran out of memory). The genotypes it finds are the same.

Trust: the owner's configs and reference and the prepare outputs are trusted. A miner's weights dir is
the bundle that intake checked and unpacked; it is mounted read-only as is. Steps on miner weights get
no network and see only the examples, the references and the weights; their one writable mount is a
fresh out dir. Container outputs are untrusted: VCFs go through `vcf.accept_vcf`, dumps through
`similarity.read_dump`, and report.json and the dv_tools log are read with a size cap.

Layout (T = <workdir>/<round_id>/<track>, S = <state_dir>):
    T/config.json            derived uc04sim config (container paths)
    T/prepare.json           image IDs, input host paths and the reference; fixed once design-round ran
    T/round/                 the uc04sim round dir (public/, eval/, secret/)
    T/examples/<P>/          make_examples output, shared by every model
    T/sv/<P>.del.vcf.gz      long_read: the patient's Sniffles2 deletions (+ .csi)
    T/calls/<model>/         accepted <P>.vcf.gz, image_digest.txt, <P>.failed; evaluate writes T/calls/report.*
    T/logs/, T/tmp/          step logs; out dirs of running steps
    S/<track>/ref_bundle/, S/<track>/used_bases.txt     shared by the track's rounds
    S/stock/<image id[:12]>/<model type>/               stock weights dump of the pinned DeepVariant image
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import secrets
import shlex
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Iterator, Optional

from ...core.bundle import MODEL_TYPES
from ...core.similarity import Dump, DumpError, exact_distance, fingerprint, make_sketch, read_dump, tensor_norms
from ...errors import NotReady
from ..base import GATE_ACCEPTED, GATE_BASELINE, PreparedRound, TrackResult, Verdict
from ..runner import DockerRunner, Mount, Step, StepResult, make_rw_dir, own
from .vcf import accept_vcf, write_header_only_vcf

log = logging.getLogger(__name__)

BASELINES = {"short_read": ["baseline"], "long_read": ["baseline_sv", "baseline"]}  # the reward reference first
WEIGHTS_FORMAT = "deepvariant-1.6.1-checkpoint-prefix"
REPORT_KEYS = ("recall", "allele_score", "disease_allele_score", "stress_score", "solved_rate",
               "false_alarms_per_patient", "recovery", "precision_factor")

# uc04sim prepare steps: host timeouts, and the steps that download (1000 Genomes and ONT data).
PREPARE_TIMEOUT_S = {"build-reference": 24 * 3600, "design-round": 4 * 3600, "render": 24 * 3600,
                     "qc": 12 * 3600, "seal": 4 * 3600}
PREPARE_NETWORK = ("build-reference", "design-round", "render")
QC_REDESIGNS = 2  # as the release's run_round.sh
EVALUATE_TIMEOUT_S = 6 * 3600
TOOL_TIMEOUT_S = 600
DOCKER_EXIT_CODES = (125, 126, 127)  # docker run failed, the command could not run, the command was not found
MAX_REPORT_BYTES = 64 << 20
LOG_TAIL_BYTES = 64 << 10
MAX_ERROR_CHARS = 500

CONFIG = "/config/config.json"
SEED = "/secrets/seed"
DV_TOOLS = Path(__file__).with_name("dv_tools.py")
DV_BIN = "/opt/deepvariant/bin"
CVO = "/tmp/cvo/call_variants_output.tfrecord.gz"
STOCK_CHECKPOINTS = {"WGS": "/opt/models/wgs", "ONT_R104": "/opt/models/ont_r104"}
NOALT = "GRCh38_noalt.fa"  # the long_read reference, made by build-reference in the ref bundle
SCORED_BED = "/ref_bundle/regions/scored.bed"
# make_examples flags of `run_deepvariant --model_type T --regions BED` in the pinned image, in its order.
MAKE_EXAMPLES_FLAGS = {
    "WGS": ["--channels", "insert_size", "--regions", SCORED_BED],
    "ONT_R104": ["--add_hp_channel", "--alt_aligned_pileup", "diff_channels", "--max_reads_per_partition", "600",
                 "--min_mapping_quality", "5", "--parse_sam_aux_fields", "--partition_size", "25000",
                 "--phase_reads", "--pileup_image_width", "199", "--norealign_reads", "--regions", SCORED_BED,
                 "--sort_by_haplotypes", "--track_ref_reads", "--vsc_min_fraction_indels", "0.12",
                 "--vsc_min_fraction_snps", "0.08"],
}

_stock_cache: dict[Path, tuple[Dump, list[float]]] = {}
_stock_lock = threading.Lock()


class Uc04Adapter:
    task_id = "uc04"
    version = "0.6.0"
    tracks: tuple[str, ...] = ("short_read", "long_read")
    release = {}
    requires_bundle = True
    realism_gate_passed = False
    MODEL_TYPES = MODEL_TYPES
    TECHNOLOGY = {"short_read": "illumina", "long_read": "ont"}

    def __init__(self, *, configs: dict[str, Path | None], reference_dir: Path | None, reference_name: str,
                 images: dict[str, str], limits: dict, gpu: bool = False, near_copy_eps: float = 1e-3,
                 state_dir: Path, scope: str = "niome", runner=None, tracks=None):
        self.configs = configs
        self.reference_dir = reference_dir
        self.reference_name = reference_name
        self.images = images
        self.near_copy_eps = near_copy_eps
        self.state_dir = state_dir
        self.shards = int(limits["cpus"])  # make_examples shards, postprocess cpus, uc04sim and Sniffles threads
        self.patient_timeout_s = float(limits["patient_timeout_s"])
        self.runner = runner or DockerRunner(cpus=float(limits["cpus"]), memory=str(limits["memory"]),
                                             pids_limit=int(limits["pids_limit"]), tmp_size=str(limits["tmp_size"]),
                                             gpus=gpu, scope=scope)
        if tracks:
            self.tracks = tuple(tracks)

    def baselines(self, track: str) -> list[str]:
        return list(BASELINES[track])

    # ------------------------------------------------------------------ prepare
    def prepare_round(self, round_id: str, track: str, workdir: Path, seed_file: Optional[Path]) -> PreparedRound:
        """Prepare the track's uc04sim round; resumable, each step runs only when its output is missing.

        With `seed_file` (production) the uc04sim round id is `<round_id>-<track>` and only design-round sees
        the seed: a 0400 copy next to it, mounted read-only and deleted after the step. Without it (dev mode)
        the config must be a dev round and keeps its round id and dev seed."""
        tdir = Path(workdir) / round_id / track
        round_dir = tdir / "round"
        if (round_dir / "public" / "contract.json").is_file():  # the round is designed: resume with what made it
            pin = _pinned(tdir)
        else:  # (again) from the config: a fix made after a failed attempt applies
            config, inputs = self._config(track)
            if seed_file is not None:
                config["round_id"] = f"{round_id}-{track}"
                config.pop("dev_round", None)
                config.pop("dev_master_seed", None)
            elif config.get("dev_round") is not True:
                raise ValueError(f"{self.configs[track]}: a round without a seed file needs a config with "
                                 "dev_round: true")
            pin = {"images": {key: self._image_id(key) for key in ("uc04sim", "deepvariant")}, "inputs": inputs,
                   "reference": self.reference_dir / self.reference_name}
            tdir.mkdir(parents=True, exist_ok=True)
            (tdir / "config.json").write_text(json.dumps(config, indent=1, sort_keys=True) + "\n")
            (tdir / "prepare.json").write_text(json.dumps(pin, default=str) + "\n")
        images = pin["images"]
        ref_bundle = make_rw_dir(self.state_dir / track / "ref_bundle", fresh=False)
        used_bases = self.state_dir / track / "used_bases.txt"
        used_bases.touch()  # seal rewrites it in place; a bind mount of a missing file would make a directory
        own(used_bases)
        make_rw_dir(round_dir, fresh=False)
        base = [*_config_mounts(tdir, pin), Mount(ref_bundle, "/ref_bundle", ro=False)]
        with_round = [*base, Mount(round_dir, "/round", ro=False)]
        with_used = [*with_round, Mount(used_bases, "/state/used_bases.txt", ro=False)]

        def uc04sim(command: str, mounts: list[Mount], *args: str, label: str = "", env: Optional[dict] = None,
                    check: bool = True) -> StepResult:
            argv = ["python", "-m", "uc04sim", command, "--config", CONFIG, "--ref-bundle", "/ref_bundle", *args,
                    "--threads", str(self.shards)]
            step = Step(name=label or command, image=images["uc04sim"], argv=argv, mounts=mounts,
                        timeout_s=PREPARE_TIMEOUT_S[command], network=command in PREPARE_NETWORK, env=env or {})
            return _run(self.runner, step, tdir / "logs", check=check)

        def design(label: str, *args: str) -> None:
            if seed_file is None:
                uc04sim("design-round", with_used, "--round", "/round", *args, label=label)
                return
            seed_dir = Path(tempfile.mkdtemp(prefix=".design-seed-", dir=seed_file.parent))  # 0700
            try:
                copy = seed_dir / "seed"
                shutil.copyfile(seed_file, copy)
                os.chmod(copy, 0o400)
                own(copy)
                uc04sim("design-round", [*with_used, Mount(copy, SEED)], "--round", "/round", *args, label=label,
                        env={"UC04_MASTER_SEED_FILE": SEED})
            finally:
                shutil.rmtree(seed_dir)

        if not (ref_bundle / "manifest.json").is_file():
            uc04sim("build-reference", base)
        if not (round_dir / "public" / "contract.json").is_file():
            design("design-round")
        if not ((round_dir / "public" / "eval_manifest.sha256").is_file()
                and (round_dir / "secret" / "truth_bundle.tar").is_file()):
            uc04sim("render", with_round, "--round", "/round", "--with-control")
            failed_txt = round_dir / "secret" / "qc" / "failed.txt"
            for redesign in range(QC_REDESIGNS + 1):
                failed_txt.unlink(missing_ok=True)  # qc writes it last: tells "patients failed" from a crash
                res = uc04sim("qc", with_round, "--round", "/round", label=f"qc-{redesign}", check=False)
                if not _failure(res):
                    break
                qc_verdict = res.exit_code == 1 and not res.timed_out and failed_txt.is_file()
                failed = failed_txt.read_text().split() if qc_verdict else []
                if not failed or redesign == QC_REDESIGNS:
                    raise RuntimeError(f"{round_id}/{track}: qc failed ({_failure(res)}) for "
                                       f"{' '.join(failed) or 'no listed patient'}; log {res.log_path}")
                log.info("%s/%s: qc failed for %s: redesign %d", round_id, track, " ".join(failed), redesign + 1)
                for p in failed:
                    for name in (f"control/{p}.bam", f"control/{p}.bam.bai", f"render/{p}.json"):
                        (round_dir / "secret" / name).unlink(missing_ok=True)
                design(f"design-round-{redesign + 1}", "--redesign", *failed)
                uc04sim("render", with_round, "--round", "/round", "--with-control", "--only", *failed, "--force",
                        label=f"render-{redesign + 1}")
            uc04sim("seal", with_used, "--round", "/round")
        return self._prepared(round_id, track, tdir, images)

    def load_prepared(self, round_id: str, track: str, workdir: Path, contract_track: dict) -> PreparedRound:
        return self._prepared(round_id, track, Path(workdir) / round_id / track, contract_track["images"])

    def public_contract(self, prepared: PreparedRound) -> dict:
        x = prepared.extra
        return {"task": self.task_id, "version": self.version, "release": self.release, "track": prepared.track,
                "model_type": x["model_type"], "technology": x["technology"], "images": x["images"],
                "uc04_round_id": x["uc04_round_id"], "tier": x["tier"], "depth_band": x["depth_band"],
                "patients": len(x["patients"]), "reference_bundle_sha256": x["reference_bundle_sha256"],
                "eval_manifest": prepared.eval_manifest, "weights_format": WEIGHTS_FORMAT,
                "realism_gate_passed": self.realism_gate_passed}

    def _prepared(self, round_id: str, track: str, tdir: Path, images: dict) -> PreparedRound:
        public = tdir / "round" / "public"
        contract = json.loads((public / "contract.json").read_text())
        return PreparedRound(
            round_id=round_id, track=track, workdir=tdir,
            eval_manifest=(public / "eval_manifest.sha256").read_text().strip(),
            extra={"images": images, "uc04_round_id": contract["round_id"], "patients": contract["patients"],
                   "model_type": self.MODEL_TYPES[track], "technology": self.TECHNOLOGY[track],
                   "tier": contract["tier"], "depth_band": contract["depth_band"],
                   "reference_bundle_sha256": contract["reference_bundle_sha256"]})

    def _config(self, track: str) -> tuple[dict, dict[str, Path]]:
        """The track's uc04sim config with container paths, and the host path of each input file it names
        (resolved as uc04sim does: env vars and ~ expanded, relative to the config's folder)."""
        src = self.configs[track]
        config = json.loads(src.read_text())
        if config.get("technology") != self.TECHNOLOGY[track]:
            raise ValueError(f"{src}: technology must be {self.TECHNOLOGY[track]!r} for {track}")
        inputs = {}
        for section, key in (("resources", "catalogue"), ("regions", "stress_file")):
            value = (config.get(section) or {}).get(key)
            if value:
                host = Path(os.path.expandvars(value)).expanduser()
                inputs[f"{section}.{key}"] = host if host.is_absolute() else src.parent / host
                config[section][key] = f"/inputs/{section}.{key}"
        config["resources"]["reference_fasta"] = f"/reference/{Path(self.reference_name).name}"  # its dir is mounted
        config.setdefault("design", {})["used_bases_file"] = "/state/used_bases.txt"
        return config, inputs

    def _image_id(self, key: str) -> str:
        image_id = self.runner.image_id(self.images[key])
        if image_id is None:
            raise RuntimeError(f"IMAGE_MISSING: {self.images[key]} is not on this host (pull or build it)")
        return image_id

    # ------------------------------------------------------------------ weights
    def validate_submission(self, track: str, weights_dir: Optional[Path], *, salt: bytes) -> Verdict:
        """Load the checkpoint with DeepVariant's own model code (`dv_tools.py dump`, sandboxed), then compare
        the dump with the stock model. A checkpoint that dv_tools refuses, or that crashes or hangs the loader
        (the stock model loaded in the same sandbox), is invalid; any other failure of the step is the owner's
        (RuntimeError: the job is retried). The dump is deleted; the step log is kept unless the weights passed."""
        model_type = self.MODEL_TYPES[track]
        dv_image = self._image_id("deepvariant")
        stock, stock_norms = self._stock(dv_image, model_type)
        work = self.state_dir / "validate" / f"{track}-{secrets.token_hex(4)}"
        out = make_rw_dir(work / "out")
        step = _tool_step(f"dump-{track}", dv_image, ["dump", model_type, "/weights/model.ckpt", "/out"],
                          [Mount(weights_dir, "/weights"), Mount(out, "/out", ro=False)])
        try:
            verdict = self._verdict(_run(self.runner, step, work, check=False), out, stock, stock_norms, salt)
        finally:
            shutil.rmtree(out)
        if verdict.ok:
            shutil.rmtree(work)  # the log; kept for a refused checkpoint or a broken step
        else:
            log.warning("validate %s %s: %s; log kept in %s", track, weights_dir, verdict.reason, work)
        return verdict

    def _verdict(self, res: StepResult, out: Path, stock: Dump, stock_norms: list[float], salt: bytes) -> Verdict:
        if res.exit_code == 3 and not res.timed_out:  # dv_tools refused the weights
            return Verdict(False, f"VALIDATION_FAILED: {_tool_error(res.log_path)}")
        if res.timed_out or res.exit_code > 128:  # the stock model loaded in the same sandbox: the checkpoint
            return Verdict(False, f"VALIDATION_FAILED: loading the checkpoint {_failure(res)}")  # crashed or hung it
        if res.exit_code:  # dv_tools' own error (1, 2: e.g. a full disk) or docker's (125-127): the owner's side
            raise RuntimeError(f"dv_tools dump failed (exit {res.exit_code}); log {res.log_path}")
        try:
            dump = read_dump(out, layout=stock.layout)
            norms = tensor_norms(dump)
        except DumpError as e:
            return Verdict(False, f"VALIDATION_FAILED: {e.message}")
        distance = exact_distance(dump, stock, norms_a=norms, norms_b=stock_norms, cutoff=10 * self.near_copy_eps)
        return Verdict(True, fingerprint=fingerprint(dump), sketch=make_sketch(dump, salt, norms=norms),
                       details={"stock_distance": distance})

    def _stock(self, dv_image: str, model_type: str) -> tuple[Dump, list[float]]:
        """The stock model of the DeepVariant image and its norms: dumped once (under a file lock), loaded once
        per process."""
        d = self.state_dir / "stock" / dv_image.removeprefix("sha256:")[:12] / model_type
        with _stock_lock:
            if d not in _stock_cache:
                d.parent.mkdir(parents=True, exist_ok=True)
                with _locked(d.parent / ".lock"):
                    if not d.is_dir():
                        out = make_rw_dir(d.with_name(d.name + ".partial"))
                        _run(self.runner, _tool_step(f"dump-stock-{model_type}", dv_image,
                                                     ["dump", model_type, "stock", "/out"],
                                                     [Mount(out, "/out", ro=False)]), self.state_dir / "logs")
                        out.rename(d)
                dump = read_dump(d)
                _stock_cache[d] = (dump, tensor_norms(dump))
            return _stock_cache[d]

    # ------------------------------------------------------------------ calls
    def run_baselines(self, prepared: PreparedRound, track: str) -> None:
        """make_examples and the stock model's calls per patient (long_read: + Sniffles2 and `baseline_sv`).
        Patients already done are skipped; any failure raises."""
        tdir, images = prepared.workdir, prepared.extra["images"]
        model_type = self.MODEL_TYPES[track]
        ref, _, ref_mounts = self._reference(prepared)
        for p in prepared.extra["patients"]:
            examples = tdir / "examples" / p
            if not examples.is_dir():
                out = make_rw_dir(tdir / "tmp" / f"examples-{p}")
                step = Step(name=f"make-examples-{p}", image=images["deepvariant"],
                            argv=_make_examples_argv(model_type, ref, p, self.shards),
                            mounts=[Mount(tdir / "round" / "eval", "/round/eval"), *ref_mounts,
                                    Mount(out, "/out", ro=False)],
                            timeout_s=self.patient_timeout_s)
                _run(self.runner, step, tdir / "logs")
                examples.parent.mkdir(exist_ok=True)
                out.rename(examples)
            if not (tdir / "calls" / "baseline" / f"{p}.vcf.gz").is_file():
                why = self._call(prepared, "baseline", p, None, 1)
                if why:
                    raise RuntimeError(f"{prepared.round_id}/{track}: stock DeepVariant failed on {p}: {why}")
        (tdir / "calls" / "baseline" / "image_digest.txt").write_text(f"stock:{images['deepvariant']}:{model_type}\n")
        if track == "long_read":
            self._sniffles(prepared)
            self._merge(prepared, "baseline")

    def run_submission(self, prepared: PreparedRound, track: str, name: str, weights_dir: Optional[Path]) -> Path:
        """The miner's calls: per patient one try and one retry; a patient failing both scores as no calls (a
        header-only VCF and `<P>.failed`). Returns calls/<name> (long_read: calls/<name>_sv)."""
        self._require_baselines(prepared, track)
        dst = prepared.workdir / "calls" / name
        dst.mkdir(parents=True, exist_ok=True)
        _, fasta, _ = self._reference(prepared)
        fai = fasta.with_name(fasta.name + ".fai")
        for p in prepared.extra["patients"]:
            if (dst / f"{p}.vcf.gz").is_file():
                continue
            (dst / f"{p}.failed").unlink(missing_ok=True)  # left by a run that stopped before the vcf below
            why = self._call(prepared, name, p, weights_dir, 1)
            if why:
                log.warning("%s/%s %s %s: %s; retrying once", prepared.round_id, track, name, p, why)
                why = self._call(prepared, name, p, weights_dir, 2)
            if why:
                (dst / f"{p}.failed").write_text(why + "\n")
                write_header_only_vcf(dst / f"{p}.vcf.gz", p, fai)
        (dst / "image_digest.txt").write_text(f"niome:{name}\n")
        return self._merge(prepared, name) if track == "long_read" else dst

    def _reference(self, prepared: PreparedRound) -> tuple[str, Path, list[Mount]]:
        """DeepVariant's reference (container path, host path) and the read-only reference mounts of a DV step."""
        ref_bundle = self.state_dir / prepared.track / "ref_bundle"
        mounts = [Mount(ref_bundle, "/ref_bundle")]  # regions/*.bed (+ noalt fasta)
        if prepared.track == "long_read":
            return f"/ref_bundle/{NOALT}", ref_bundle / NOALT, mounts
        fasta = _pinned(prepared.workdir)["reference"]
        return f"/reference/{fasta.name}", fasta, [*mounts, Mount(fasta.parent, "/reference")]

    def _call(self, prepared: PreparedRound, model: str, patient: str, weights_dir: Optional[Path],
              attempt: int) -> Optional[str]:
        """call_variants + postprocess_variants of one patient in one container (stock checkpoint when
        `weights_dir` is None), the VCF accepted into calls/<model>/. Returns why it failed, or None."""
        tdir = prepared.workdir
        ref, _, ref_mounts = self._reference(prepared)
        checkpoint = STOCK_CHECKPOINTS[self.MODEL_TYPES[prepared.track]]
        examples = tdir / "examples" / patient
        shards = len(list(examples.glob("make_examples.tfrecord-*-of-*.gz")))  # as made, if limits.cpus changed since
        out = make_rw_dir(tdir / "tmp" / f"call-{model}-{patient}")
        mounts = [Mount(examples, "/examples"), *ref_mounts, Mount(out, "/out", ro=False)]
        if weights_dir is not None:
            checkpoint = "/weights/model.ckpt"
            mounts.append(Mount(weights_dir, "/weights"))
        plan = json.loads((tdir / "round" / "secret" / "plans" / f"{patient}.json").read_text())
        step = Step(name=f"call-{model}-{patient}-{attempt}", image=prepared.extra["images"]["deepvariant"],
                    argv=_call_argv(checkpoint, ref, patient, shards, plan["deepvariant_args"]),
                    mounts=mounts, timeout_s=self.patient_timeout_s)
        res = _run(self.runner, step, tdir / "logs", check=False)
        if res.exit_code in DOCKER_EXIT_CODES and not res.timed_out:  # the step never ran: the owner's problem
            raise RuntimeError(f"step {step.name} could not run (exit {res.exit_code}); log {res.log_path}")
        why = _failure(res)
        if why is None:
            try:
                accept_vcf(out / f"{patient}.vcf.gz", tdir / "calls" / model / f"{patient}.vcf.gz", patient)
            except ValueError as e:
                why = f"VCF refused: {e}"
        shutil.rmtree(out)
        return why

    def _sniffles(self, prepared: PreparedRound) -> None:
        """Each patient's Sniffles2 deletions (they do not depend on the model), once: sv/<P>.del.vcf.gz + .csi."""
        tdir = prepared.workdir
        (tdir / "sv").mkdir(exist_ok=True)
        for p in prepared.extra["patients"]:
            done = tdir / "sv" / f"{p}.del.vcf.gz"
            if done.is_file():
                continue
            out = make_rw_dir(tdir / "tmp" / f"sniffles-{p}")
            step = Step(name=f"sniffles-{p}", image=prepared.extra["images"]["uc04sim"],
                        argv=_sniffles_argv(p, self.shards),
                        mounts=[Mount(tdir / "round" / "eval", "/round/eval"),
                                Mount(self.state_dir / "long_read" / "ref_bundle", "/ref_bundle"),
                                Mount(out, "/out", ro=False)],
                        timeout_s=self.patient_timeout_s)
            _run(self.runner, step, tdir / "logs")
            os.replace(out / f"{p}.del.vcf.gz.csi", done.with_name(f"{p}.del.vcf.gz.csi"))
            os.replace(out / f"{p}.del.vcf.gz", done)  # last: it marks the patient done
            shutil.rmtree(out)

    def _merge(self, prepared: PreparedRound, model: str) -> Path:
        """calls/<model>_sv/: each patient's calls of `model` merged with its deletions, in one container."""
        tdir, patients = prepared.workdir, prepared.extra["patients"]
        dst = tdir / "calls" / f"{model}_sv"
        if dst.is_dir():  # renamed into place only once complete
            return dst
        out = make_rw_dir(tdir / "tmp" / f"merge-{model}")
        step = Step(name=f"merge-{model}", image=prepared.extra["images"]["uc04sim"], argv=_merge_argv(patients),
                    mounts=[Mount(tdir / "calls" / model, "/calls"), Mount(tdir / "sv", "/sv"),
                            Mount(out, "/out", ro=False)],
                    timeout_s=self.patient_timeout_s)
        _run(self.runner, step, tdir / "logs")
        staging = tdir / "calls" / f".{model}_sv.partial"
        if staging.exists():
            shutil.rmtree(staging)
        for p in patients:
            accept_vcf(out / f"{p}.vcf.gz", staging / f"{p}.vcf.gz", p)
        identity = (tdir / "calls" / model / "image_digest.txt").read_text().strip()
        (staging / "image_digest.txt").write_text(f"{identity}+sniffles\n")
        shutil.rmtree(out)
        staging.rename(dst)
        return dst

    def _require_baselines(self, prepared: PreparedRound, track: str) -> None:
        manifest = json.loads((prepared.workdir / "round" / "public" / "eval_manifest.json").read_text())
        missing = [f"{b}/{p}" for b in self.baselines(track) for p in manifest["patients"]
                   if not (prepared.workdir / "calls" / b / f"{p}.vcf.gz").is_file()]
        if missing:
            raise NotReady("BASELINE_INCOMPLETE", f"round {prepared.round_id} {track}: no baseline calls for "
                                                  f"{', '.join(missing[:4])}{' …' if len(missing) > 4 else ''}")

    # ------------------------------------------------------------------ scoring
    def score(self, prepared: PreparedRound, track: str, names: list[str], dry_run: bool = False) -> list[TrackResult]:
        """uc04sim evaluate over the baselines and `names` (long_read: their `_sv` calls). A dry run scores a
        copy of the models' calls, so calls/report.json is left as it was."""
        self._require_baselines(prepared, track)
        tdir = prepared.workdir
        baselines = self.baselines(track)
        models = {b: b for b in baselines}  # result name -> evaluate model, the reward reference first
        models.update({n: f"{n}_sv" if track == "long_read" else n for n in names if n not in baselines})
        calls = tdir / "calls"
        if dry_run:  # not the old report.*: copied by root, evaluate (the container user) could not rewrite them
            mounted = make_rw_dir(tdir / "tmp" / f"score-{secrets.token_hex(4)}")
            for model in models.values():
                shutil.copytree(calls / model, mounted / model)
        else:
            mounted = make_rw_dir(calls, fresh=False)  # evaluate writes report.json and report.md into it
        step = Step(name="evaluate", image=prepared.extra["images"]["uc04sim"],
                    argv=["python", "-m", "uc04sim", "evaluate", "--config", CONFIG, "--round", "/round",
                          "--calls", "/calls", "--models", *models.values()],
                    mounts=[*_config_mounts(tdir, _pinned(tdir)), Mount(tdir / "round", "/round"),
                            Mount(mounted, "/calls", ro=False)],
                    timeout_s=EVALUATE_TIMEOUT_S)
        try:
            _run(self.runner, step, tdir / "logs")
            with open(mounted / "report.json", "rb") as f:
                raw = f.read(MAX_REPORT_BYTES + 1)
        finally:
            if dry_run:
                shutil.rmtree(mounted)
        if len(raw) > MAX_REPORT_BYTES:
            raise RuntimeError(f"uc04sim evaluate wrote a report.json larger than {MAX_REPORT_BYTES} bytes")
        report = json.loads(raw)
        reference = float(report[baselines[0]]["final"])
        results = []
        for name, model in models.items():
            e = report[model]
            final = float(e["final"])
            failed = sorted(f.name.removesuffix(".failed") for f in (calls / name).glob("*.failed"))
            results.append(TrackResult(
                name=name, gate=GATE_BASELINE if name in baselines else GATE_ACCEPTED, final=final,
                ci95=(float(e["ci95"][0]), float(e["ci95"][1])), reward_over_baseline=max(0.0, final - reference),
                details={**{k: e.get(k) for k in REPORT_KEYS}, "gate_raw": e["gate"], "failed_patients": failed}))
        return results



# ---------------------------------------------------------------------- dv_tools helpers (miner CLI, adapter test)
def export_stock(runner, dv_image: str, model_type: str, out_dir: Path) -> Path:
    """Write the image's stock `model_type` checkpoint into `out_dir` (replaced); returns its prefix
    `out_dir/model.ckpt` (the .index and .data-00000-of-00001 files of a bundle track)."""
    out = make_rw_dir(out_dir)
    _run(runner, _tool_step(f"export-stock-{out_dir.name}", dv_image, ["export-stock", model_type, "/out"],
                            [Mount(out, "/out", ro=False)]), out_dir.parent)
    return out / "model.ckpt"


def perturb(runner, dv_image: str, model_type: str, weights_dir: Path, rel: float, seed: int, out_dir: Path) -> Path:
    """Write `weights_dir`'s checkpoint plus seeded noise of relative size `rel` into `out_dir` (replaced)."""
    out = make_rw_dir(out_dir)
    _run(runner, _tool_step(f"perturb-{out_dir.name}", dv_image,
                            ["perturb", model_type, "/weights/model.ckpt", str(rel), str(seed), "/out"],
                            [Mount(weights_dir, "/weights"), Mount(out, "/out", ro=False)]), out_dir.parent)
    return out / "model.ckpt"


# ---------------------------------------------------------------------- steps
def _tool_step(name: str, dv_image: str, args: list[str], mounts: list[Mount]) -> Step:
    """A dv_tools.py command in the DeepVariant image (python3 + TensorFlow); no network."""
    return Step(name=name, image=dv_image, argv=["python3", "/tools/dv_tools.py", *args],
                mounts=[Mount(DV_TOOLS, "/tools/dv_tools.py"), *mounts], timeout_s=TOOL_TIMEOUT_S)


def _make_examples_argv(model_type: str, ref: str, patient: str, shards: int) -> list[str]:
    cmd = [f"{DV_BIN}/make_examples", "--mode", "calling", "--ref", ref, "--reads", f"/round/eval/{patient}.bam",
           "--examples", f"/out/make_examples.tfrecord@{shards}.gz", *MAKE_EXAMPLES_FLAGS[model_type]]
    return ["bash", "-c", f"set -euo pipefail; seq 0 {shards - 1} | parallel -q --halt 2 --line-buffer "
                          f"{shlex.join(cmd)} --task {{}}"]


def _call_argv(checkpoint: str, ref: str, patient: str, shards: int, dv_args: list[str]) -> list[str]:
    call = [f"{DV_BIN}/call_variants", "--outfile", CVO, "--examples", f"/examples/make_examples.tfrecord@{shards}.gz",
            "--checkpoint", checkpoint]
    post = [f"{DV_BIN}/postprocess_variants", "--ref", ref, "--infile", CVO, "--outfile", f"/out/{patient}.vcf.gz",
            "--cpus", str(shards), *dv_args]
    return ["bash", "-c", f"set -euo pipefail; mkdir -p /tmp/cvo; {shlex.join(call)}; {shlex.join(post)}"]


def _sniffles_argv(patient: str, threads: int) -> list[str]:
    """Lines 28-32 of the release's scripts/run_sv_baseline.sh: PASS deletions starting in a scored region."""
    p = shlex.quote(patient)
    sniffles = ["sniffles", "--input", f"/round/eval/{patient}.bam", "--vcf", "/out/sv.vcf.gz",
                "--reference", f"/ref_bundle/{NOALT}", "--threads", str(threads), "--sample-id", patient]
    return ["bash", "-c", f"set -euo pipefail; {shlex.join(sniffles)}; "
                          f"bcftools view -f PASS -i 'INFO/SVTYPE=\"DEL\"' -T {SCORED_BED} /out/sv.vcf.gz -Ou"
                          f" | bcftools reheader -s <(echo {p}) - | bcftools sort -Oz -o /out/{p}.del.vcf.gz -"
                          f" && bcftools index -f /out/{p}.del.vcf.gz"]


def _merge_argv(patients: list[str]) -> list[str]:
    """Lines 33-36 of scripts/run_sv_baseline.sh for every patient: small variants + deletions, one VCF."""
    lines = ["set -euo pipefail"]
    for patient in patients:
        p = shlex.quote(patient)
        lines += [f"bcftools view /calls/{p}.vcf.gz -Ou | bcftools reheader -s <(echo {p}) - | bcftools sort -Oz"
                  f" -o /tmp/small.vcf.gz - && bcftools index -f /tmp/small.vcf.gz",
                  f"bcftools concat -a /tmp/small.vcf.gz /sv/{p}.del.vcf.gz -Ou"
                  f" | bcftools sort -Oz -o /out/{p}.vcf.gz -",
                  f"bcftools index -t -f /out/{p}.vcf.gz"]
    return ["bash", "-c", "\n".join(lines)]


def _run(runner, step: Step, logs: Path, *, check: bool = True) -> StepResult:
    """Run `step` with its log at logs/<step name>.log; with `check`, a failure raises RuntimeError."""
    res = runner.run(step, log_path=logs / f"{step.name}.log")
    why = _failure(res)
    log.info("step %s: %s", step.name, why or "ok")
    if check and why:
        raise RuntimeError(f"step {step.name} failed ({why}); log {res.log_path}")
    return res


def _failure(res: StepResult) -> Optional[str]:
    """Why a step failed, or None when it exited 0."""
    if res.timed_out:
        return "timed out"
    return f"exit {res.exit_code}" if res.exit_code else None


def _tool_error(log_path: Path) -> str:
    """The `error` of dv_tools' last JSON line in a step log (stdout and stderr of an untrusted run)."""
    with open(log_path, "rb") as f:
        f.seek(max(0, os.fstat(f.fileno()).st_size - LOG_TAIL_BYTES))
        lines = f.read().decode(errors="replace").splitlines()
    for line in reversed(lines):
        if line.startswith("{"):
            try:
                doc = json.loads(line)
            except ValueError:
                continue
            if isinstance(doc, dict) and "error" in doc:
                return str(doc["error"])[:MAX_ERROR_CHARS]
    return "the weights were refused (no error message in the log)"


def _pinned(tdir: Path) -> dict:
    """What the track's round was designed with (T/prepare.json): `images` (IDs), `inputs` (config input
    files) and `reference` (the FASTA), host paths as Path."""
    pinned = json.loads((tdir / "prepare.json").read_text())
    return {"images": pinned["images"], "inputs": {k: Path(p) for k, p in pinned["inputs"].items()},
            "reference": Path(pinned["reference"])}


def _config_mounts(tdir: Path, pin: dict) -> list[Mount]:
    """config.json, the input files it names and the reference, read-only, as every uc04sim step sees them."""
    return [Mount(tdir / "config.json", CONFIG), *(Mount(p, f"/inputs/{k}") for k, p in pin["inputs"].items()),
            Mount(pin["reference"].parent, "/reference")]


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # released when the file is closed
        yield
