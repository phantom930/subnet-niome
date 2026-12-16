"""uc04_v060 adapter on a FakeRunner: prepare flow and seed, step mounts, a failing miner patient,
validation verdicts, score mapping. The fake handlers write the files the real steps would."""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path

import pytest

from niome_subnet.core.similarity import dump_from_values, exact_distance, write_dump
from niome_subnet.errors import NotReady
from niome_subnet.tasks.runner import Step, StepResult
from niome_subnet.tasks.uc04_v060 import adapter as adapter_module
from niome_subnet.tasks.uc04_v060.adapter import SEED, Uc04Adapter
from niome_subnet.tasks.uc04_v060.vcf import BGZF_EOF

from .fakerunner import FakeRunner

PATIENTS = ["P001", "P002", "P003"]
MINER = "5MinerHotkey"
STOCK = dump_from_values([("conv/kernel", (2, 3), [0.1, -0.2, 0.3, 0.4, -0.5, 0.6]), ("bn/beta", (2,), [1.0, 2.0])])
LIMITS = {"cpus": 4, "memory": "1g", "tmp_size": "1g", "pids_limit": 64, "patient_timeout_s": 60}


def host(step: Step, ctr: str) -> Path:
    return next(m.host for m in step.mounts if m.ctr == ctr)


def write(path: Path, data: bytes | str = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)


def vcf(sample: str) -> bytes:
    cols = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT"
    return gzip.compress(f"##fileformat=VCFv4.2\n{cols}\t{sample}\n".encode()) + BGZF_EOF


def fake_handlers(*, qc_fails: list[str] = (), miner_fails: tuple[str, ...] = (), seeds: list | None = None) -> dict:
    """Handlers that write what each uc04sim / DeepVariant / Sniffles step writes."""
    qc_runs = []

    def build_reference(step):
        write(host(step, "/ref_bundle") / "manifest.json", "{}")
        write(host(step, "/ref_bundle") / "GRCh38_noalt.fa.fai", "chr1\t1000\t6\t60\t61\n")
        return 0

    def design(step):
        rd = host(step, "/round")
        if seeds is not None and any(m.ctr == SEED for m in step.mounts):
            seed = host(step, SEED)
            seeds.append((seed.read_text(), seed.stat().st_mode & 0o777, step.env))
        if "--redesign" in step.argv:
            assert not (rd / "secret/control/P002.bam").exists()  # cleared before the redesign
            return 0
        cfg = json.loads(host(step, "/config/config.json").read_text())
        for p in PATIENTS:
            args = ["--haploid_contigs=chrX", "--par_regions_bed=/x.bed"] if p == "P001" else []
            write(rd / f"secret/plans/{p}.json", json.dumps({"patient": p, "deepvariant_args": args}))
        write(rd / "public/contract.json", json.dumps({"round_id": cfg["round_id"], "tier": "T2", "patients": PATIENTS,
                                                        "depth_band": [8, 20], "reference_bundle_sha256": "ab" * 32}))
        return 0

    def render(step):
        only = step.argv[step.argv.index("--only") + 1:-3] if "--only" in step.argv else PATIENTS
        for p in only:
            for name in (f"eval/{p}.bam", f"eval/{p}.bam.bai", f"secret/control/{p}.bam", f"secret/render/{p}.json"):
                write(host(step, "/round") / name)
        return 0

    def qc(step):
        qc_runs.append(step.name)
        failed = list(qc_fails) if len(qc_runs) == 1 else []
        write(host(step, "/round") / "secret/qc/failed.txt", "".join(p + "\n" for p in failed))
        return 1 if failed else 0

    def seal(step):
        rd = host(step, "/round")
        write(rd / "public/eval_manifest.json", json.dumps({"patients": PATIENTS}))
        write(rd / "public/eval_manifest.sha256", "abc123\n")
        write(rd / "secret/truth_bundle.tar")
        return 0

    def call(step):
        patient = step.name.split("-")[-2]
        if MINER in step.name and patient in miner_fails:
            return 1
        write(host(step, "/out") / f"{patient}.vcf.gz", vcf(patient))
        return 0

    def sniffles(step):
        patient = step.name.split("-")[1]
        write(host(step, "/out") / f"{patient}.del.vcf.gz", vcf(patient))
        write(host(step, "/out") / f"{patient}.del.vcf.gz.csi")
        return 0

    def merge(step):
        for p in PATIENTS:
            write(host(step, "/out") / f"{p}.vcf.gz", vcf(p))
        return 0

    def evaluate(step):
        models = step.argv[step.argv.index("--models") + 1:]
        if host(step, "/calls").name.startswith("score-"):  # a dry run: a copy of the models' calls, no old report
            assert sorted(p.name for p in host(step, "/calls").iterdir()) == sorted(models)
        report = {m: {"gate": "baseline" if i == 0 else "accepted", "final": 0.5 + 0.1 * i, "ci95": [0.4, 0.9],
                      "recall": {"known_snv": 1.0}, "allele_score": 0.7, "stress_score": None}
                  for i, m in enumerate(models)}
        write(host(step, "/calls") / "report.json", json.dumps(report))
        return 0

    def make_examples(step):
        for i in range(4):
            write(host(step, "/out") / f"make_examples.tfrecord-0000{i}-of-00004.gz")
        write(host(step, "/out") / "make_examples.tfrecord-00000-of-00004.gz.example_info.json")
        return 0

    return {"build-reference": build_reference, "design-round": design, "render": render, "qc": qc, "seal": seal,
            "make-examples": make_examples, "call-": call, "sniffles": sniffles, "merge": merge, "evaluate": evaluate}


@pytest.fixture
def setup(tmp_path):
    def make(track: str, *, dev: bool = True, **handler_args):
        src = tmp_path / "configs" / f"{track}.json"
        write(src.parent / "catalogue.tsv", "allele\n")
        write(src, json.dumps({"round_id": "dev-0001", "technology": Uc04Adapter.TECHNOLOGY[track], "dev_round": dev,
                               "dev_master_seed": "dev-c", "resources": {"reference_fasta": "${UC04_REF}",
                                                                        "catalogue": "catalogue.tsv"},
                               "regions": {"panel": []}, "design": {"used_bases_file": "used_bases.txt"}}))
        write(tmp_path / "ref" / "ref.fa.fai", "chr1\t1000\t6\t60\t61\nchrX\t500\t1100\t60\t61\n")
        runner = FakeRunner(fake_handlers(**handler_args))
        adapter = Uc04Adapter(configs={track: src}, reference_dir=tmp_path / "ref", reference_name="ref.fa",
                              images={"uc04sim": "uc04sim:0.6.0", "deepvariant": "google/deepvariant:1.6.1"},
                              limits=LIMITS, state_dir=tmp_path / "state", runner=runner, tracks=(track,))
        return adapter, runner
    return make


def test_prepare_production_with_one_redesign_and_the_seed_only_in_design(setup, tmp_path):
    seeds: list = []
    adapter, runner = setup("short_read", dev=False, qc_fails=["P002"], seeds=seeds)
    seed_file = tmp_path / "keys" / "r0001" / "seed"
    write(seed_file, "f" * 64 + "\n")
    prepared = adapter.prepare_round("r0001", "short_read", tmp_path / "work", seed_file)

    assert [s.name for s in runner.steps] == ["build-reference", "design-round", "render", "qc-0", "design-round-1",
                                              "render-1", "qc-1", "seal"]
    assert runner.steps[4].argv[-4:] == ["--redesign", "P002", "--threads", "4"]
    assert runner.steps[5].argv[-6:-2] == ["--with-control", "--only", "P002", "--force"]
    # The seed: a 0400 copy mounted into design-round only, through UC04_MASTER_SEED_FILE; deleted afterwards.
    assert seeds == [("f" * 64 + "\n", 0o400, {"UC04_MASTER_SEED_FILE": SEED})] * 2
    for s in runner.steps:
        has_seed = any(m.ctr == SEED for m in s.mounts)
        assert has_seed == s.name.startswith("design-round")
        assert "UC04_MASTER_SEED" not in s.env
        assert s.network == (s.name.split("-")[0] in ("build", "design", "render"))
    assert sorted(p.name for p in seed_file.parent.iterdir()) == ["seed"]
    # Derived config: the production round id, no dev seed, container paths.
    cfg = json.loads((prepared.workdir / "config.json").read_text())
    assert cfg["round_id"] == "r0001-short_read" and "dev_master_seed" not in cfg and "dev_round" not in cfg
    assert cfg["resources"]["catalogue"] == "/inputs/resources.catalogue"
    assert cfg["resources"]["reference_fasta"] == "/reference/ref.fa"
    assert cfg["design"]["used_bases_file"] == "/state/used_bases.txt"
    assert host(runner.steps[0], "/inputs/resources.catalogue") == tmp_path / "configs" / "catalogue.tsv"

    contract = adapter.public_contract(prepared)
    assert contract["patients"] == 3 and contract["eval_manifest"] == "abc123"
    assert contract["uc04_round_id"] == "r0001-short_read" and contract["model_type"] == "WGS"
    assert contract["images"]["deepvariant"] == runner.image_id("google/deepvariant:1.6.1")
    loaded = adapter.load_prepared("r0001", "short_read", tmp_path / "work", contract)
    assert loaded == prepared

    runner.steps.clear()  # resumable: a prepared round runs nothing again
    adapter.prepare_round("r0001", "short_read", tmp_path / "work", seed_file)
    assert runner.steps == []
    # Once the round is designed, a resumed prepare keeps its images, inputs and reference, whatever the config
    # says now.
    adapter.images = {"uc04sim": "uc04sim:retagged", "deepvariant": "deepvariant:retagged"}
    adapter.configs = {}
    adapter.reference_dir, adapter.reference_name = tmp_path / "moved", "other.fa"
    (prepared.workdir / "round" / "secret" / "truth_bundle.tar").unlink()
    assert adapter.prepare_round("r0001", "short_read", tmp_path / "work", seed_file) == prepared
    assert [s.name for s in runner.steps] == ["render", "qc-0", "seal"]
    assert {s.image for s in runner.steps} == {runner.image_id("uc04sim:0.6.0")}
    assert host(runner.steps[0], "/inputs/resources.catalogue") == tmp_path / "configs" / "catalogue.tsv"
    assert host(runner.steps[0], "/reference") == tmp_path / "ref"


def test_a_config_fixed_after_a_failed_attempt_applies_on_the_retry(setup, tmp_path):
    adapter, runner = setup("short_read")
    handlers = runner.handlers
    runner.handlers = {**handlers, "build-reference": lambda step: 1}
    with pytest.raises(RuntimeError, match="step build-reference failed"):
        adapter.prepare_round("dev", "short_read", tmp_path / "work", None)
    src = adapter.configs["short_read"]
    write(src.parent / "fixed.tsv", "allele\n")
    src.write_text(src.read_text().replace("catalogue.tsv", "fixed.tsv"))
    runner.handlers = handlers
    adapter.prepare_round("dev", "short_read", tmp_path / "work", None)
    assert host(runner.steps[-1], "/inputs/resources.catalogue") == src.parent / "fixed.tsv"


def test_a_reference_name_with_a_dir_part(setup, tmp_path):
    adapter, runner = setup("short_read")
    adapter.reference_dir, adapter.reference_name = tmp_path, "ref/ref.fa"
    prepared = adapter.prepare_round("dev", "short_read", tmp_path / "work", None)
    assert json.loads((prepared.workdir / "config.json").read_text())["resources"]["reference_fasta"] == \
        "/reference/ref.fa"
    assert host(runner.steps[0], "/reference") == tmp_path / "ref"


def test_dev_mode_needs_a_dev_config(setup, tmp_path):
    adapter, _ = setup("short_read", dev=False)
    with pytest.raises(ValueError, match="dev_round"):
        adapter.prepare_round("dev", "short_read", tmp_path / "work", None)


def test_miner_steps_reuse_examples_and_a_failing_patient_gets_no_calls(setup, tmp_path):
    adapter, runner = setup("short_read", miner_fails=("P002",))
    prepared = adapter.prepare_round("dev", "short_read", tmp_path / "work", None)
    assert prepared.extra["uc04_round_id"] == "dev-0001"
    adapter.reference_dir, adapter.reference_name = tmp_path / "moved", "other.fa"  # the round's stays pinned
    adapter.run_baselines(prepared, "short_read")
    tdir = prepared.workdir
    assert host(runner.steps[-1], "/reference") == tmp_path / "ref" and "/reference/ref.fa" in runner.steps[-1].argv[-1]
    assert (tdir / "calls/baseline/image_digest.txt").read_text() == \
        f"stock:{runner.image_id('google/deepvariant:1.6.1')}:WGS\n"
    runner.steps.clear()

    weights = tmp_path / "bundle" / "short_read"
    weights.mkdir(parents=True)
    out = adapter.run_submission(prepared, "short_read", MINER, weights)
    assert out == tdir / "calls" / MINER
    assert [s.name for s in runner.steps] == [f"call-{MINER}-P001-1", f"call-{MINER}-P002-1", f"call-{MINER}-P002-2",
                                              f"call-{MINER}-P003-1"]  # no make_examples: the baseline's are reused
    for s in runner.steps:
        assert host(s, "/weights") == weights and "--checkpoint /weights/model.ckpt" in s.argv[-1]
        assert "--examples /examples/make_examples.tfrecord@4.gz" in s.argv[-1]
        assert host(s, "/examples") == tdir / "examples" / s.name.split("-")[-2]
        assert not s.network and sorted(m.ctr for m in s.mounts) == ["/examples", "/out", "/ref_bundle", "/reference",
                                                                     "/weights"]
        assert [m.ctr for m in s.mounts if not m.ro] == ["/out"] and host(s, "/out").parent == tdir / "tmp"
        assert not any(m.host.resolve().is_relative_to(tdir / "round") for m in s.mounts)  # no round/secret
    assert "--haploid_contigs=chrX" in runner.steps[0].argv[-1]  # P001's plan args go to postprocess_variants
    assert (out / "P002.failed").read_text().startswith("exit 1")
    with gzip.open(out / "P002.vcf.gz", "rt") as f:
        lines = f.read().splitlines()
    assert lines[-1].endswith("\tFORMAT\tP002") and "##contig=<ID=chrX,length=500>" in lines
    assert not (out / "P001.failed").exists() and (out / "image_digest.txt").read_text() == f"niome:{MINER}\n"

    # A run stopped between P002's marker and its vcf, then resumed: P002 now succeeds, the marker goes.
    (out / "P002.vcf.gz").unlink()
    runner.handlers = {**runner.handlers, "call-": fake_handlers()["call-"]}
    adapter.run_submission(prepared, "short_read", MINER, weights)
    assert not (out / "P002.failed").exists()

    # Docker could not run a miner's step (e.g. the pinned image was removed): the owner's failure, no marker.
    runner.handlers = {f"call-{MINER}-P003": lambda step: 125, **runner.handlers}
    (out / "P003.vcf.gz").unlink()
    with pytest.raises(RuntimeError, match="could not run"):
        adapter.run_submission(prepared, "short_read", MINER, weights)
    assert not (out / "P003.failed").exists()


def test_long_read_baselines_and_score(setup, tmp_path):
    adapter, runner = setup("long_read")
    prepared = adapter.prepare_round("dev", "long_read", tmp_path / "work", None)
    with pytest.raises(NotReady) as e:
        adapter.score(prepared, "long_read", ["baseline_sv", "baseline"])
    assert e.value.code == "BASELINE_INCOMPLETE"

    adapter.run_baselines(prepared, "long_read")
    tdir = prepared.workdir
    assert (tdir / "calls/baseline_sv/image_digest.txt").read_text().endswith(":ONT_R104+sniffles\n")
    assert sorted(p.name for p in (tdir / "sv").iterdir())[:2] == ["P001.del.vcf.gz", "P001.del.vcf.gz.csi"]
    call = next(s for s in runner.steps if s.name.startswith("call-baseline"))
    assert "--checkpoint /opt/models/ont_r104" in call.argv[-1] and "--ref /ref_bundle/GRCh38_noalt.fa" in call.argv[-1]
    assert not any(m.ctr == "/reference" for m in call.mounts)

    weights = tmp_path / "bundle" / "long_read"
    weights.mkdir(parents=True)
    assert adapter.run_submission(prepared, "long_read", MINER, weights) == tdir / "calls" / f"{MINER}_sv"
    merge = runner.steps[-1]
    assert merge.name == f"merge-{MINER}" and host(merge, "/calls") == tdir / "calls" / MINER
    assert [m.ctr for m in merge.mounts if not m.ro] == ["/out"] and not merge.network

    adapter.score(prepared, "long_read", ["baseline_sv", "baseline", MINER], dry_run=True)
    assert not (tdir / "calls" / "report.json").exists()  # a dry run scores a copy
    results = adapter.score(prepared, "long_read", ["baseline_sv", "baseline", MINER])
    ev = runner.steps[-1]
    assert ev.argv[ev.argv.index("--models") + 1:] == ["baseline_sv", "baseline", f"{MINER}_sv"]
    assert [m.ctr for m in ev.mounts if not m.ro] == ["/calls"] and host(ev, "/calls") == tdir / "calls"
    assert [(r.name, r.gate) for r in results] == [("baseline_sv", "baseline"), ("baseline", "baseline"),
                                                   (MINER, "accepted")]
    assert results[2].final == pytest.approx(0.7) and results[2].reward_over_baseline == pytest.approx(0.2)
    assert results[2].ci95 == (0.4, 0.9) and results[2].details["gate_raw"] == "accepted"
    assert results[2].details["allele_score"] == 0.7 and results[2].details["failed_patients"] == []
    assert adapter.score(prepared, "long_read", [MINER], dry_run=True) == results  # with a real report in calls/


def test_validate_submission_verdicts(setup, tmp_path):
    adapter, runner = setup("short_read")
    miner = dump_from_values([("conv/kernel", (2, 3), [0.1, -0.2, 0.3, 0.4, -0.5, 0.6001]),
                              ("bn/beta", (2,), [1.0, 2.0])])
    outcome = {"exit": 0}
    bad_log = tmp_path / "bad.log"
    bad_log.write_text('some warning\n{"ok": false, "code": "INVALID_WEIGHTS", "error": "load_weights: no bias"}\n'
                       "TF shutdown noise\n")

    def dump(step):
        if "stock" in step.argv:
            write_dump(host(step, "/out"), STOCK)
            return 0
        assert host(step, "/weights") == weights and not step.network
        assert [m.ctr for m in step.mounts if not m.ro] == ["/out"]
        if outcome["exit"] == 3:
            return StepResult(3, False, bad_log)
        write_dump(host(step, "/out"), miner)
        return outcome["exit"]

    runner.handlers["dump"] = dump
    weights = tmp_path / "w"
    weights.mkdir()
    v = adapter.validate_submission("short_read", weights, salt=b"s" * 32)
    assert v.ok and v.fingerprint and v.sketch.names == ["conv/kernel", "bn/beta"]
    assert v.details["stock_distance"] == pytest.approx(exact_distance(miner, STOCK))

    outcome["exit"] = 3
    v = adapter.validate_submission("short_read", weights, salt=b"s" * 32)
    assert not v.ok and v.reason == "VALIDATION_FAILED: load_weights: no bias"

    # The stock model loads in the same sandbox: a checkpoint that crashes or hangs the loader is invalid.
    outcome["exit"] = 139
    v = adapter.validate_submission("short_read", weights, salt=b"s" * 32)
    assert not v.ok and v.reason == "VALIDATION_FAILED: loading the checkpoint exit 139"
    outcome["exit"] = StepResult(137, True, bad_log)
    v = adapter.validate_submission("short_read", weights, salt=b"s" * 32)
    assert not v.ok and v.reason == "VALIDATION_FAILED: loading the checkpoint timed out"

    for code in (1, 125):  # dv_tools' own error (e.g. a full disk), docker could not run it: the owner's side
        outcome["exit"] = code
        with pytest.raises(RuntimeError, match=f"dv_tools dump failed \\(exit {code}\\)"):
            adapter.validate_submission("short_read", weights, salt=b"s" * 32)
    assert [s.name for s in runner.steps].count("dump-stock-WGS") == 1  # the stock dump is made once
    # The dump dirs are gone; the step log is kept for each checkpoint that did not pass.
    assert [sorted(f.name for f in p.iterdir()) for p in (tmp_path / "state" / "validate").iterdir()] == \
        [["dump-short_read.log"]] * 5
