# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

NIOME is a Bittensor subnet in which miners submit **fine-tuned weights only** (a `.dvw` bundle of the 378 tensors of DeepVariant 1.10.0's WGS InceptionV3) for short-read structural-variant calling. Validators run king-of-the-hill epochs of 2–3 days on hidden genomes that each validator generates deterministically from a post-close block hash. `docs/` is detailed and authoritative. Start at `docs/README.md`. `docs/tools.md` lists every CLI flag, script, and environment variable, and `docs/validation.md` lists every protocol parameter.

## Commands

```bash
pip install -e '.[dev,chain]'                     # chain extra = bittensor (only needed for real-chain runs)
python3 scripts/build_resources.py --with-reference   # resources/ + 0.9 GB GRCh38 into resources/cache/
python3 scripts/deepvariant/pull_image.py /opt/dv-root 1.10.0   # ~2.1 GB rootfs, no Docker; resumable
# minimap2 2.28-r1209 must be at tools/minimap2-2.28_x64-linux/minimap2 (or $NIOME_MINIMAP2); see docs/tools.md

python3 -m pytest -q                              # testpaths = tests/
python3 -m pytest tests/test_scoring.py::test_matches_truvari_delly_chr20   # single test
NIOME_SLOW=1 python3 -m pytest -q                 # also runs the real-DeepVariant test (marker `dv`)

# small end-to-end loop without the chain
niome-task --seed dev-0 --out work/t --windows 2  # build a task (needs minimap2 + reference cache)
niome-score --task work/t --calls calls.vcf.gz    # score any VCF against the task's truth
niome-miner eval model.dvw --task work/t --base base.npz --dv-root /opt/dv-root

NIOME_DV_ROOT=/opt/dv-root python3 scripts/run_local_epoch.py --fresh   # 2 MockChain epochs, real DV, ~7 min; prints LOCAL_EPOCH_OK
```

**The `tests/` directory is not in this checkout.** `pyproject.toml` and the docs refer to it, and the README says the suite uses a fake DeepVariant runtime and needs no TensorFlow. As things stand, `pytest` collects nothing. `scripts/run_local_epoch.py` is the only end-to-end check that ships. No linter or formatter is configured.

Scratch output goes under `work/` (gitignored): `work/train/t*`, `work/bench/bench*`, `work/dv_ref/`, `work/local/`. Task seeds are namespaced so they never collide: `train-<i>` for training, `bench-<i>` for benchmarks, and block-hash-derived seeds for validators.

## Architecture: the invariants that span files

**Cross-validator determinism is the core constraint.** Honest validators must reach identical tasks, scores, and king decisions from chain state alone.
- All randomness goes through `niome/seeding.py` (`rng(seed, *labels)`, SHA-256 → numpy). This includes the bootstrap RNG, which is seeded from the task seed.
- Task inputs are pinned: `config.RESOURCE_SHA256` (verified at validator start-up), minimap2 `2.28-r1209` (`tasks/source.verify_minimap2`), and windows-mode alignment only.
- Chain reads take `block=`. Commitments and neurons are read **as of `close − 1`**, never at head.
- Any change to `TaskSpec`, `MatchParams`, `ScoreWeights`, the resource pins, minimap2, or the DeepVariant image digest is a **protocol change** and must bump `PROTOCOL_VERSION` in `niome/config.py`. `DVSpec.min_len` must equal `MatchParams.sizefilt`; `neuron.py` passes `sizefilt` as the runtime's `min_len`.

**Epoch pipeline** (`validator/epoch.run_epoch`, driven by `validator/neuron.step`):
1. Intake (`validator/intake.py`): decode the `svs3|epoch|model_hash|env_sha256|url` commitment, then fetch, decrypt, validate, and run copy checks. Every per-entry step is wrapped, so one bad entry gets a failure status (`fetch`, `hash`, `no-key`, `decrypt`, `invalid`, `base-copy`, `near-copy`, `duplicate`) and never stalls the epoch.
2. The submissions list is published **before** scoring.
3. Base DeepVariant and the defending king (reloaded from `public/kings/<hash>.dvw`) are added as entries.
4. Build the task (`tasks/source.get_task` → `genome/task.build_task`).
5. `validator/evaluate.score_entries`: `make_examples` runs once per task, followed by an SV-size filter. Then, per model: `npz2ckpt` → `call_variants` → `postprocess_variants` → scoring.
6. `validator/king.decide`: a challenger takes the crown iff it beats the king by the margin **and** the paired-window-bootstrap CI low is > 0. Weights are computed by hotkey and only mapped to uids at set time.
7. Publish the leaderboard and, only for a new king, its `.dvw`. Then delete the private material.

**Trust boundaries. Keep them intact when editing:**
- Miner weights never become code. Host-side validation (`dv/bundle.py`) is numpy only, with `allow_pickle=False`, strict zip and member checks, and a cap on each tensor's relative delta.
- `niome/dv/tools/dvtools.py` runs **inside** the DeepVariant image with the image's own Python and TensorFlow. It must not import `niome`. It rebuilds DeepVariant's own `keras_modeling.inceptionv3` and only assigns tensors.
- `dv/runtime.DVRuntime` is the only way the repo invokes DeepVariant: `chroot` (default; needs root, and the exchange dir must be `<root>/svs`) or `docker` (untested). All files move through the exchange dir, which is mounted at `/svs` inside the image.
- Envelope downloads (`privacy/envelope.py`) resolve DNS once, reject non-public IPs, pin the connection to the vetted IP, follow no redirects, and enforce size caps and deadlines. `file://` URLs are accepted only under `--mock`.
- Privacy: `--workdir` and `--public` must not overlap. Decrypted weights, envelopes, per-model VCFs, and DV work dirs are deleted at the end of every epoch. Nothing but the king's bundle is ever published.

**Model identity** is `bundle.canonical_digest`: sha256 over the sorted (name, shape, float32 LE bytes) of each tensor. It is independent of zip layout and storage dtype. This is the on-chain hash and the published king's filename.

**Chain layer:** `chain/base.py` defines the `Chain` protocol and the `Submission` codec. `chain/mock.py` (`MockChain`) is a JSON-file chain with history, used by `--mock` and `run_local_epoch.py`. `chain/bittensor_chain.py` imports bittensor lazily, so the package works without the `chain` extra.

**Scoring** (`scoring/` + `strata.py`) reimplements `truvari bench --pctseq 0 --pick single --dup-to-ins` with no dependency on truvari. Changes must stay truvari-5.x-equivalent. Counts are kept as `counts[window, stratum, 6]`, and the window is the unit the bootstrap resamples.

## Gotchas

- **The DeepVariant rootfs default differs between files.** `DVSpec`, `finetune_dv.py`, and `benchmark.py` default to `$NIOME_DV_ROOT` or `/opt/dv-root`. `run_local_epoch.py`, `pull_image.py`, `run_bench.sh`, `scripts/mount.sh`, and the `DVRuntime` dataclass default to `/agent/dv-root`. Set `NIOME_DV_ROOT` or pass `--dv-root` explicitly.
- `scripts/mount.sh [ROOT]` bind-mounts `proc`, `sys`, and `dev` into the rootfs with `sudo mount`. It will not work in an unprivileged container. `scripts/deepvariant/run_bench.sh` is written to work without mount/unshare.
- `call_variants` at batch 32 stays under 1 GB, but the default batch of 1,024 is OOM-killed in a 1 GB cgroup. On small hosts, run one heavy DeepVariant step at a time.
- `tasks.source.get_task` keeps unused parameters (`chain`, `key`, …) for caller compatibility. The v2 realtime queue and owner-committed tasks were removed, and the docs' pointer to them (commit `af9b24a`) is not in this repo's history.
- `docs/tools.md` claims to list every flag and environment variable. Update it, together with `docs/validation.md` for parameters, whenever a CLI or spec changes.
