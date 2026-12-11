# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

NIOME is a Bittensor subnet in which miners submit **fine-tuned weights only** (a `.dvw` bundle of the 378 tensors of DeepVariant 1.10.0's WGS InceptionV3). Models are scored on hidden tasks built each epoch by a **task component**: `rd` (the default: a rare-disease gene panel on real 1000 Genomes reads, with planted pathogenic alleles and hard-context stress sites) or `sv` (simulated structural variants). Epochs are king-of-the-hill and last 2–3 days. **Only the subnet owner's validator builds tasks and scores models.** Every other validator is a follower that copies the owner's on-chain weight row. The protocol is v6 (`PROTOCOL_VERSION = 6`, commitments `svs6|…`).

`docs/` is detailed and authoritative. Start at `docs/README.md`. `docs/tools.md` lists every CLI flag, script and environment variable. `docs/validation.md` covers every protocol parameter and the intake statuses. `docs/benchmark.md` covers both components' task generation and scoring, and `docs/glossary.md` defines the terms.

## Commands

```bash
pip install -e '.[dev,chain]'                     # chain extra = bittensor (only needed for real-chain runs)
python3 scripts/build_resources.py --with-reference   # resources/ + 0.9 GB GRCh38 into resources/cache/
python3 -m niome.components.rd.prepare            # rd pinned bundle into resources/rd/ (~9 GB, 8.7 GB minimap2 sr index)
python3 scripts/deepvariant/pull_image.py /opt/dv-root 1.10.0   # ~2.1 GB rootfs, no Docker; resumable
# minimap2 2.28-r1209 must be at tools/minimap2-2.28_x64-linux/minimap2 (or $NIOME_MINIMAP2); see docs/tools.md

python3 -m pytest -q                              # tests/, fake DV runtime, no TensorFlow
python3 -m pytest tests/test_rd.py -q             # one file
python3 -m pytest tests/test_follower.py::<name>  # one test

# build and score a task with either component (rd reads the 1000 Genomes S3 mirror while building)
niome-task --component rd --seed dev-0 --out work/t --patients 2
niome-task --component sv --seed dev-0 --out work/t --windows 2
niome-score --task work/t --calls P001=p1.vcf.gz [--calls P002=p2.vcf.gz]   # one bare VCF for a 1-sample task
niome-miner eval model.dvw --task work/t --base base.npz --dv-root /opt/dv-root
python3 -m niome.components.conformance --component sv --windows 2      # component contract checks

NIOME_DV_ROOT=/opt/dv-root python3 scripts/run_local_epoch.py --fresh [--component sv|rd]   # 2 MockChain epochs, real DV; prints LOCAL_EPOCH_OK
```

No linter or formatter is configured.

Scratch output goes under `work/` (gitignored): `work/train/t*`, `work/bench/<component>/bench*`, `work/dv_ref/`, `work/local/`. Task seeds are namespaced so they never collide: `train-<i>` for training, `bench-<i>` for benchmarks, and block-hash-derived seeds for validators. `finetune_dv.py` refuses `bench-*` tasks.

## Architecture: the invariants that span files

**Components** (`niome/components/`). A component owns one task. `build(seed, dir, params)` writes the task directory (`task.json`, `files.json`, `public/`, `private/`). `evaluate` turns per-sample VCFs into integer counts `(units, …)`, and `score` maps the summed counts to a composite in [0, 1]. Axis 0 is the unit of independence: **windows for `sv` and patients for `rd`**. The subnet sums over axis 0, the king bootstrap resamples it, and the subnet never looks inside the other axes. The contract is in `components/base.py` (`TaskComponent`, `EvalResult`, `paired_bootstrap`). It is checked by `components/conformance.py` and selected by `ComponentSpec` in `config.py` (`name="rd"`, `params` merged over the component's defaults). The CLI entry points are `components/cli.py` (`niome-task`, `niome-score`).
- `sv`: `components/sv/{genome,scoring,strata.py,spec.py}`. Here `spec.py` holds `TaskSpec`, `MatchParams` and `ScoreWeights`, and the scorer is truvari-5.x-equivalent (see below).
- `rd`: `components/rd/`. `pools` (control regions) → `stress` (GIAB stress windows) → `design` (the only stage that writes truth) → `render` (real CRAM reads, haplotype planter, minimap2 `-ax sr`) → `qc` (writes `private/eval.json`) → `evaluate`. Its pinned inputs are `rd/component.py::PINS`, built by `rd/prepare.py`.

**Determinism.** A task must be re-derivable from the published seed for audit, and must be byte-identical given the seed, component version and params.
- All randomness goes through `niome/seeding.py` (`rng(seed, *labels)`, SHA-256 → numpy). This includes the bootstrap RNG, which is seeded from the task seed.
- Inputs are pinned. `config.RESOURCE_SHA256` covers the shared reference and the sv resources, and the component's `PINS` cover the rest. minimap2 must be `2.28-r1209` (`resources.py`), and `tasks/source.verify_resources` runs before every build.
- Chain reads take `block=`. Commitments and neurons are read **as of `close − 1`**, never at head.
- Any change to a component, its version or params, a resource pin, minimap2, or the DeepVariant image digest is a **protocol change** and must bump `PROTOCOL_VERSION` (and with it `COMMIT_PREFIX`) in `niome/config.py`.

**Validator roles** (`validator/neuron.py`, `--role`):
- `owner`: the hotkey of `EpochSpec.owner_uid` (119). It advertises the envelope key, runs epochs, publishes results and sets weights. Miners seal only to its key.
- `follower`: the default. It reads the owner's weight row (`chain.weights_of`, `last_weights_block`), resolves uids to hotkeys with the metagraph **at the block the row was set**, maps them by hotkey onto the current metagraph (a deregistered hotkey's share goes to the owner uid) and sets the same weights. It needs no DeepVariant, resources or key.

**Epoch pipeline** (`validator/epoch.run_epoch`, owner only):
1. Intake (`validator/intake.py`, `validator/fees.py`): decode `svs6|epoch|model_hash|env_sha256|url[|payblock-idx]`, check the submission fee (`FeeSpec`, 0.2 TAO from the hotkey's coldkey), then fetch, decrypt, validate and run copy checks. Every per-entry step is wrapped, so one bad entry gets a status and never stalls the epoch. The statuses are `unpaid`, `fee-reused`, `fetch`, `hash`, `no-key`, `decrypt`, `invalid`, `base-copy`, `near-copy` and `duplicate`. Evaluation can add `run`, `empty` and `copy-output`, and a defending king can get `missing` or `deregistered`.
2. The submissions list is published **before** scoring.
3. Base DeepVariant and the defending king (reloaded from `public/kings/<hash>.npz`; legacy kings use `.dvw`) are added as entries.
4. `tasks/source.get_task` → `cfg.task_component()` → `comp.build`. A build is reused only if `source.json` matches the seed, component, version and params hash.
5. `validator/evaluate.run_models` / `score_entries`: `make_examples` runs **once per sample**, in the task's `call_mode` (`anchored` for sv: the task's candidates plus an SV-size filter, then argmax `cvo2vcf`; `standard` for rd: DV's own candidates, then `postprocess_variants`, with haploid X/Y and PAR flags for male samples). Then, per model, `npz2ckpt` → `call_variants` → the VCF step → `comp.evaluate`.
6. `validator/king.decide`: a challenger takes the crown iff it beats the king by the margin (0.05) **and** the paired-unit bootstrap CI low is > 0. Weights are computed by hotkey and only mapped to uids at set time.
7. Publish the leaderboard (with the task digest, component, version and params hash), and the king's `.npz` only for a new king. Then delete private material, including the task's `private/` truth and `source.json`.

**Trust boundaries. Keep them intact when editing:**
- Miner weights never become code. Host-side validation (`dv/bundle.py`) is numpy only, with `allow_pickle=False`, strict zip and member checks, and a cap on each tensor's relative delta.
- `niome/dv/tools/dvtools.py` runs **inside** the DeepVariant image with the image's own Python and TensorFlow. It must not import `niome`. It rebuilds DeepVariant's own `keras_modeling.inceptionv3` and only assigns tensors.
- `dv/runtime.DVRuntime` is the only way the repo invokes DeepVariant: `chroot` (default; needs root, and the exchange dir must be `<root>/svs`) or `docker` (untested). All files move through the exchange dir, which is mounted at `/svs` inside the image. Scoring steps always run with `CUDA_VISIBLE_DEVICES=""`. `DVRuntime.train_env` (miner GPU training) applies to `finetune` only.
- Envelope downloads (`privacy/envelope.py`) resolve DNS once, reject non-public IPs, pin the connection to the vetted IP, follow no redirects, and enforce size caps and deadlines. `file://` URLs are accepted only under `--mock`.
- Privacy: `--workdir` and `--public` must not overlap. Decrypted weights, envelopes, per-model VCFs, DV work dirs and the task truth are deleted at the end of every epoch. Nothing but the king's tensors is ever published.

**Model identity.** The on-chain model hash is the sha256 of the `.dvw` file, and it names the published king (`kings/<model hash>.npz`). The tensor digest is `bundle.canonical_digest`: sha256 over the sorted (name, shape, float32 LE bytes) of each tensor. It is independent of zip layout and storage dtype, and it is what dedupe and king reloading check against.

**Chain layer:** `chain/base.py` defines the `Chain` protocol and the `Submission` codec. `chain/mock.py` (`MockChain`) is a JSON-file chain with history, used by `--mock` and `run_local_epoch.py`. `chain/bittensor_chain.py` imports bittensor lazily, so the package works without the `chain` extra. Commitment selection depends on the commit block. Through `recommit_until_block` (9,637,000), the latest write in the window wins. After it, the first write wins, and is located by binary search over historical storage plus the block's events and extrinsic. That search needs an archive RPC.

**Scoring.**
- `sv` (`components/sv/scoring/`) reimplements `truvari bench --pctseq 0 --pick single --dup-to-ins` with no dependency on truvari, and must stay truvari-5.x-equivalent. Counts are `counts[window, stratum, 6]`. The composite is genotype-strict, `E = max(0, 1 − (FN+FP)/truth)`, with weights 0.55 macro, 0.30 rare and 0.15 difficult.
- `rd` (`components/rd/evaluate.py`) scores a unit as correct only if every member has the exact genotype. Counts are `(patients, strata, 4)`. The composite blends allele recall (disease and stress strata) with the solved-patient rate and penalises false alarms. See `docs/benchmark.md` §4.2.

## Gotchas

- **The DeepVariant rootfs default differs between files.** `DVSpec`, `finetune_dv.py` and `benchmark.py` default to `$NIOME_DV_ROOT` or `/opt/dv-root`. `run_local_epoch.py`, `pull_image.py`, `run_bench.sh`, `scripts/mount.sh` and the `DVRuntime` dataclass default to `/agent/dv-root`. Set `NIOME_DV_ROOT` or pass `--dv-root` explicitly.
- `rd` builds are heavy. Each minimap2 process holds the 8.7 GB index (~11 GB RSS), and builds fetch CRAMs from the 1000 Genomes S3 mirror. Two patients take about 13 minutes. `NIOME_RD_WORKERS`, `NIOME_RD_THREADS` and `NIOME_RD_MM2_SLOTS` tune parallelism without changing the task.
- `scripts/mount.sh [ROOT]` bind-mounts `proc`, `sys` and `dev` into the rootfs with `sudo mount`. It will not work in an unprivileged container. `scripts/deepvariant/run_bench.sh` and `gpu_rootfs_prep.sh` are written to work without mount/unshare.
- `call_variants` at batch 32 stays under 1 GB, but the default batch of 1,024 is OOM-killed in a 1 GB cgroup. On small hosts, run one heavy DeepVariant step at a time.
- `tasks.source.get_task` keeps unused parameters (`chain`, `key`, …) for caller compatibility.
- The reference miner `scripts/finetune_dv.py` trains on `sv` tasks only (`niome-task --component sv --seed train-<i>`), even though `rd` is the default validator component.
- `niome/components/SKILL.md` (the full component contract) is referenced by code and docs but is not in the repository. Use `components/base.py` and `conformance.py` as the source of truth.
- `docs/tools.md` claims to list every flag and environment variable. Update it, together with `docs/validation.md` for parameters and `docs/glossary.md` for terms, whenever a CLI, spec or status changes.
