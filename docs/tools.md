# Tools reference

Every command, script, helper, external binary and environment variable in the repo, with all flags.
`--help` on any of them prints the same flags. For background, see the linked docs.

| tool | kind | for |
|---|---|---|
| [`niome-validator`](#niome-validator) | CLI | long-running validator loop |
| [`niome-miner`](#niome-miner) | CLI | export base, pack, validate, eval, seal, submit, status |
| [`niome-task`](#niome-task) | CLI | build one evaluation/training task of any component from a seed |
| [`niome-score`](#niome-score) | CLI | score calls against a task's truth (any component) |
| [`niome.components.conformance`](#niomecomponentsconformance) | module | check a task component against the contract |
| [`niome.components.rd.prepare`](#niomecomponentsrdprepare) | module | build the `rd` reference bundle and print its pins |
| [`scripts/finetune_dv.py`](#scriptsfinetune_dvpy) | script | reference miner fine-tune |
| [`scripts/benchmark.py`](#scriptsbenchmarkpy) | script | held-out benchmark vs stock DeepVariant |
| [`scripts/repro_epoch.py`](#scriptsrepro_epochpy) | script | reproduce a validator epoch's scores from its published task seed |
| [`scripts/run_local_epoch.py`](#scriptsrun_local_epochpy) | script | full two-epoch local competition |
| [`scripts/build_resources.py`](#scriptsbuild_resourcespy) | script | resources and reference cache |
| [`scripts/deepvariant/pull_image.py`](#scriptsdeepvariantpull_imagepy) | script | DeepVariant 1.10.0 rootfs without Docker |
| [`scripts/deepvariant/run_bench.sh`](#scriptsdeepvariantrun_benchsh) | script | stock `run_deepvariant` on tasks |
| [`scripts/deepvariant/gpu_rootfs_prep.sh`](#scriptsdeepvariantgpu_rootfs_prepsh) | script | DeepVariant `-gpu` rootfs for GPU fine-tuning (miner-only) |
| [`dvtools.py`](#niomedvtoolsdvtoolspy) | in-image helper | weights export/import, example filter, fine-tune |
| [`DVRuntime`](#dvruntime-niomedvruntimepy) | library | how everything calls DeepVariant |
| [minimap2 2.28](#minimap2-228-required) | external binary | read alignment for tasks |

The five CLIs are installed by `pip install -e .` (`[project.scripts]` in `pyproject.toml`); each can
also be run as `python3 -m <module>`.

## Setup in four commands

```bash
pip install -e .
mkdir -p tools && curl -L https://github.com/lh3/minimap2/releases/download/v2.28/minimap2-2.28_x64-linux.tar.bz2 \
  | tar -xj -C tools                                     # -> tools/minimap2-2.28_x64-linux/minimap2
python3 scripts/build_resources.py --with-reference      # resources + 0.9 GB GRCh38 cache
python3 scripts/deepvariant/pull_image.py /opt/dv-root 1.10.0   # ~2.1 GB, resumable
python3 -m niome.components.rd.prepare                   # only for the rd component: bundle, GIAB, 8.7 GB index
```

---

## CLIs

### `niome-validator`

Module `niome.validator.neuron`. Two roles ([validation.md](validation.md) B.5):

- `--role owner` (the hotkey of `EpochSpec.owner_uid`): each poll, write the envelope key to
  `<public>/validator_key.json` if needed, evaluate the newest epoch whose seed block exists, (re)assert
  weights.
- `--role follower` (default): each poll, copy the owner's on-chain weight row (mapped by hotkey onto the
  current metagraph) when it changes and at least every `weights_interval_blocks`. No DeepVariant,
  resources, key or public directory needed.

RPC errors skip a poll, never kill the loop. Full guide: [validator.md](validator.md).

```bash
niome-validator --role owner --netuid N --wallet.name V --wallet.hotkey H \
  --workdir /data/svs --public /srv/svs-public --dv-root /opt/dv-root
niome-validator --netuid N --wallet.name V --wallet.hotkey H --workdir /data/svs-follow
```

| flag | required | meaning |
|---|---|---|
| `--role` | | `owner` or `follower` (default) |
| `--netuid` | yes | subnet uid |
| `--network` | | subtensor network (default `finney`; `test` or a ws:// endpoint) |
| `--wallet.name`, `--wallet.hotkey` | | validator wallet |
| `--workdir` | yes | private working dir: tasks, state, envelope key |
| `--public` | owner | public dir (submissions list, leaderboards, king `.npz`); serve it over HTTP |
| `--key` | | X25519 envelope key file (default `<workdir>/envelope.key`, mode 0600) |
| `--config` | | JSON overrides for the protocol specs ([validation.md](validation.md)) |
| `--dv-root` | | unpacked DeepVariant 1.10.0 rootfs (chroot backend) |
| `--dv-backend` | | `chroot` (default) or `docker` |
| `--base-npz` | | stock weights (default `<workdir>/base.npz`, exported on first start) |
| `--mock` | | MockChain JSON instead of subtensor (dev; allows `file://` envelopes) |
| `--skip-resource-check` | | dev only: skip the resource sha256 check |
| `--poll` | | seconds between polls (default 60) |
| `--once` | | run one poll and exit |

### `niome-miner`

Module `niome.miner.submit`. `niome-miner COMMAND [path] [flags]`. Step-by-step:
[miner.md](miner.md).

| command | `path` | uses flags | does |
|---|---|---|---|
| `export-base` | out `.npz` | `--dv-root --dv-backend` | stock DeepVariant WGS weights (378 tensors) to start from |
| `pack` | in `.npz` | `--out --name` | npz of all tensors -> `.dvw` bundle |
| `validate` | `.dvw` | `--base --config` | the validator's exact intake checks (shapes, finiteness, copy-of-base) |
| `eval` | `.dvw` | `--task --base --dv-root --dv-backend --config` | run DeepVariant with your weights on a task and score it |
| `seal` | `.dvw` | `--out --key-source --netuid --network --wallet.* --mock` | encrypt to every permitted validator key from the key sources, bound to hotkey, open epoch, model hash |
| `pay` | | `--netuid --network --wallet.* --mock` | transfer the submission fee; prints the payment reference |
| `submit` | | `--envelope --url [--payment B-I \| --pay] --netuid --network --wallet.* --mock` | commit `<COMMIT_PREFIX>` (hashes + URL + payment) on channel 0 |
| `status` | | `--netuid --network --wallet.* --mock` | your commitment and the current epoch window |

| flag | meaning |
|---|---|
| `--base` | stock weights `.npz` (from `export-base`) |
| `--task` | task directory (from `niome-task`) |
| `--name` | model name stored in the bundle |
| `--out` | output path |
| `--envelope` | sealed envelope file (from `seal`) |
| `--url` | public URL where the envelope is hosted |
| `--key-source` | URL of a validator's `validator_key.json` or a combined key list; repeatable (default: `NIOME_KEY_SOURCES`) |
| `--dv-root`, `--dv-backend` | DeepVariant runtime, as for the validator |
| `--netuid`, `--network`, `--wallet.name`, `--wallet.hotkey` | chain and wallet |
| `--config` | spec overrides JSON |
| `--mock` | MockChain JSON file |

```bash
niome-miner export-base base.npz --dv-root /opt/dv-root
niome-miner pack model.npz --out model.dvw --name my-ft
niome-miner validate model.dvw --base base.npz
niome-miner eval model.dvw --task work/bench/bench00 --base base.npz --dv-root /opt/dv-root
niome-miner seal model.dvw --out model.env --netuid N --key-source https://val1.example/validator_key.json
niome-miner submit --envelope model.env --url https://host/model.env --netuid N
niome-miner status --netuid N --wallet.hotkey H
```

### `niome-task`

Module `niome.components.cli` (`task_main`). Builds a task deterministically from a seed with a task
component (default: the config's `ComponentSpec`): `sv` (windows, planted SVs, simulated 10x reads,
minimap2) or `rd` (patients from real 1000 Genomes reads with planted alleles). Details:
[benchmark.md](benchmark.md).

| flag | required | meaning |
|---|---|---|
| `--seed` | yes | any string; validators use the epoch seed block, training uses `train-<i>`, benchmarks `bench-<i>` |
| `--out` | yes | task directory (`task.json`, `files.json`, `public/`, `private/`) |
| `--component` | | `sv` or `rd` (default from the config) |
| `--params` | | JSON overrides of the component's params, e.g. `'{"stress": {"per_context": 4}}'` |
| `--config` | | spec overrides JSON |
| `--windows` | | `sv`: number of windows (`task.n_windows`) |
| `--patients` | | `rd`: number of patients (`design.n_patients`) |
| `--skip-resource-check` | | dev only: skip the pinned-resource checks |

### `niome-score`

Module `niome.components.cli` (`score_main`). Scores calls with the component, version and params
recorded in the task's `task.json`, and prints the composite, its components and the per-stratum counts.

| flag | required | meaning |
|---|---|---|
| `--task` | yes | task directory (with `private/`) |
| `--calls` | yes | `SAMPLE_ID=VCF`, repeatable (sample ids from `task.json`); one bare VCF path for a one-sample task |
| `--config` | | only its resource paths are used |
| `--json` | | write the summary JSON here |

### `niome.components.conformance`

`python3 -m niome.components.conformance --component NAME [--windows N | --patients N | --params JSON]
[--seed S] [--workdir DIR] [--dv ROOT]`. Builds the task three times (twice with one seed, once with
another) and checks params handling, resources, determinism of the task digest, the task layout, the counts
of an empty call set, rejection of a corrupt VCF, `score == score_batch`, that the truth scores ≥ 0.99, and
(with `--dv`) that stock DeepVariant runs in the task's call mode. Exit status = number of failures.
Contract: `niome/components/SKILL.md`.

### `niome.components.rd.prepare`

`python3 -m niome.components.rd.prepare [--out resources/rd] [--threads 8] [--print-pins]`. Downloads the
GIAB v3.3 stratifications (the seven stress lists and `Union/GRCh38_notinalldifficultregions`, the easy-region
pool for control regions) and the 1000 Genomes sample index and pedigree, genotypes every base at every
catalogue allele, builds the minimap2 short-read index of the pinned reference (about 2 minutes, 11 GB
of memory), and prints the sha256 pins (`rd/component.py::PINS`).

---

## Scripts

### `scripts/finetune_dv.py`

Reference miner ([training.md](training.md)). Phases run in order:

| phase | does |
|---|---|
| `examples` | SV discovery + labeled training-mode `make_examples` on `work/train/t*` (built with `niome-task --seed train-<i>`; tasks from an older protocol are refused, so regenerate them) |
| `train` | `dvtools finetune` -> `work/dv_ref/model.npz` |
| `pack` | -> `work/dv_ref/model.dvw`, validated |
| `recal` | `dvtools bnrecal` on `--model` in `--out`: recompute its BatchNorm moving statistics on `--tasks` (no weight updates), project to `--max-rel` if set -> `<model>.recal.npz` |

| flag | meaning |
|---|---|
| `--tasks` | glob of training task dirs under `work/train/` (default `t*`), or several comma-separated globs (their union, e.g. `t?,t??,t???`) |
| `--dv-root` | rootfs (default `$NIOME_DV_ROOT` or `/opt/dv-root`) |
| `--backend` | `chroot` or `docker` |
| `--steps`, `--lr`, `--batch` | SGD steps, learning rate, batch size |
| `--train-from` | first trainable InceptionV3 block (e.g. `mixed9`); earlier layers stay frozen |
| `--save-every` | also save `model.step<N>.npz` every N training steps, for learning curves; default `0` (off) |
| `--model` | `pack`: weights file in `--out` to pack (default `model.npz`; e.g. `model.step300.npz` → `model.step300.dvw`) |
| `--seed` | RNG seed |
| `--out` | output dir for `base.npz`, `model.npz`, `model.dvw` and logs (default `work/dv_ref_200`) |
| `--train-dir` | directory of `niome-task` training tasks (default `work/train`) |
| `--val-tasks` | glob of prepared `work/train` tasks held out for validation loss/accuracy (never trained on) |
| `--val-n` | tasks held out (last by name) when `--val-tasks` is not given; default 2, `0` = none. Tasks with `bench-*` seeds are always refused |
| `--gpu` | `train` only: run `finetune` on the GPU. `--dv-root` must be a DeepVariant `-gpu` rootfs prepared by `gpu_rootfs_prep.sh`; sets `CUDA_VISIBLE_DEVICES=0`, `TF_FORCE_GPU_ALLOW_GROWTH=true` and the `/proc` shim. `examples`, `pack` and every scoring step stay on the CPU image |
| `--examples-from` | `train`: DV root whose exchange holds the prepared examples (e.g. `/opt/dv-root` when `--dv-root` is the GPU rootfs); they are hard-linked into `--dv-root`'s exchange first, replacing stale copies |
| `--lr-schedule` | `train`: `const` (default) or `cosine` (decay from `--lr` to 0 over the steps after `--warmup`) |
| `--warmup` | `train`: steps of linear ramp from 0 to `--lr` (default 0) |
| `--init` | `train`: npz to start from (default: the stock `base.npz` in `--out`), e.g. a previous `model.npz` |
| `--in-ram` | `train`: hold the examples in memory instead of a disk memmap (~0.15 MB each; the memmap needs up to twice that on disk while it grows) |
| `--packed` | `train`: hold the examples zlib-compressed in memory (~4 KB each, ~40x less than `--in-ram`; each batch is decompressed as it is drawn), for more examples than `--in-ram` fits (~2 million per 340 GB); implies `--in-ram` |
| `--dropout` | `train`: rate of the model's dropout before the classification head, applied in every training step (DeepVariant trains with 0.2). Default: the old behaviour, 0.2 only with `--bn train` (the model runs in training mode only then; frozen BatchNorm layers stay in inference mode either way). Not with `--bn beta` |
| `--ema` | `train`: save an exponential moving average of the weights instead of the last ones, decay per step (e.g. `0.9999` ≈ the last 10k steps); checkpoints too. The final log line shows the raw weights' validation result as well; with `--bn train` the BatchNorm statistics are recomputed for the averaged weights. Default `0` (off) |
| `--label-smoothing` | `train`: label smoothing of the training loss (DeepVariant uses 0.01); reported losses stay unsmoothed. Default `0` |
| `--weight-decay` | `train`: L2 penalty `WD * sum(w^2)` over the trained conv and classification kernels, the form of DeepVariant's own regularizers (its model uses 4e-5). Default `0` |
| `--class-weights` | `train`: per-label loss weights `w0,w1,w2` for 0/0, 0/1, 1/1 (e.g. `1,1,2` doubles hom-alt); reported losses stay unweighted. Default unweighted |
| `--hard-bp` | `train`: mark hard pairs, a 0/0 candidate within this many bp of a variant candidate of the same kind (DEL, INS/DUP, INV) in the same task, both sides marked. Protocol v4 near-miss decoys shifted 1–2 bp from a real SV cause nearly all decoy false positives. Training and validation logs then add `hard`: `ref_called` (hard 0/0 examples called as variants) and `var_acc` (hard variant examples genotyped right). Default `0` (off) |
| `--hard-frac` | `train`: fraction of each batch drawn from the hard pairs, the rest uniformly from all examples; needs `--hard-bp`. Default `0` (uniform sampling, as before) |
| `--bn` | `train`: `frozen` (default; BatchNorm fixed, inference statistics), `train` (BatchNorm layers in the trained range learn gamma/beta and update their moving statistics, which are recomputed for the final weights before saving; see `--recal-batches`), or `beta` (offsets learn, layers stay in inference mode, so the moving statistics stay the base's) |
| `--optimizer` | `train`: `sgd` (momentum 0.9, default) or `adam` |
| `--max-rel` | `train`: project every tensor to `‖w − base‖ ≤ MAX_REL·‖base‖` every 10 steps and before each save (anchor: the stock `base.npz` in `--out`), keeping the bundle under the validator's 1.0 per-tensor cap; e.g. `0.95`. Default `0` (off) |
| `--recal-batches` | `train --bn train` and `recal`: training-mode forward batches that recompute the BatchNorm statistics (default 1000; `0` skips it in `train`) |

The `train` flags are recorded in the packed bundle's notes when the same flags are passed to `pack`.

### `scripts/benchmark.py`

Benchmarks `.dvw` bundles against stock DeepVariant on held-out tasks (`bench-<i>` seeds) with the
validator's exact pipeline and a paired bootstrap ([benchmark.md](benchmark.md)).

```bash
python3 scripts/benchmark.py work/dv_ref/model.dvw --tasks 4 --windows 6 --out work/bench/report_dv.json
python3 scripts/benchmark.py model.dvw --component rd --tasks 2 --patients 8
```

| flag | meaning |
|---|---|
| `bundles...` | positional `.dvw` files; stock DeepVariant ("base") is always included |
| `--component` | `sv` or `rd` (default from the config) |
| `--config`, `--params` | spec overrides JSON; component param overrides JSON |
| `--tasks` | number of held-out tasks (default 4) |
| `--windows` | `sv`: windows per task (default 6) |
| `--patients` | `rd`: patients per task |
| `--seed-prefix` | task seed prefix (default `bench`, giving `bench-<i>`) |
| `--workdir` | where tasks and calls go (default `work/bench`) |
| `--dv-root`, `--backend` | DeepVariant runtime |
| `--base-npz` | stock weights (exported if missing) |
| `--out` | report JSON |

`benchmark.py` runs DeepVariant with `DVRuntime`'s default 16 threads; validators use `DVSpec.threads`
(1). Use `repro_epoch.py` when scores must equal a validator's exactly.

### `scripts/repro_epoch.py`

Reproduces a validator epoch's scoring with the validator's own code: the published task seed
(`/api/leaderboard?epoch=N` → `task.seed`), `tasks.source.get_task` (default `Config`, 24 windows),
models opened as `validator.intake` does, `validator.evaluate.score_entries` with a `DVRuntime` configured
as `validator.neuron`, and composite/components rounded as the leaderboard. Each result is compared
field by field with the published row of the same model hash.

```bash
python3 scripts/repro_epoch.py --epoch 1 --model uid94=work/dv_v4_gpu_b/model.dvw \
  --model uid181:<model hash>=king.npz --vs uid181
```

The published `task.digest` cannot be reproduced: `reads.bam`'s `@PG` header lines hold the builder's
absolute paths and a random temp-dir name. The script prints it (expect a mismatch) and a header-free
content digest; exact agreement with the published scores is the check.

| flag | meaning |
|---|---|
| `--epoch` | epoch to reproduce (required) |
| `--model` | `LABEL=PATH` or `LABEL:MODEL_HASH=PATH`; `.dvw` or a published king `.npz`; repeat. `MODEL_HASH` (the committed hash) matches a leaderboard row; default for a `.dvw` is its file sha256 |
| `--vs` | label of a reference entry (e.g. the king): the validator's paired-window bootstrap of every other model against it, with the epoch's own RNG (`rng(seed, "bootstrap")`) and margin rule |
| `--workdir` | task, private npz, kept VCFs, `report.json` and `counts.npz` go under `<workdir>/epoch_<N>/` (default `work/repro`) |
| `--dv-root` | rootfs (default `$NIOME_DV_ROOT` or `/opt/dv-root`) |
| `--base-npz` | stock weights for bundle validation (default `work/dv_v4/base.npz`) |
| `--api` | leaderboard API base (default `https://niome-leaderboard.genomes.io/api`) |
| `--seed`, `--digest`, `--no-api` | offline: give the task seed (and digest) instead of reading the API |
| `--strict-digest` | stop if the task digest differs from the published one |
| `--skip-resource-check` | skip the pinned-resource sha256 check |

### `scripts/run_local_epoch.py`

Two epochs on a MockChain with real DeepVariant and adversarial miners (copy, NaN, wrong key, hash
mismatch, near-copy, duplicate), an owner validator (uid 0) that evaluates and a follower that copies
its weights. Prints `LOCAL_EPOCH_OK` when every check holds, including that the follower ends with the
owner's weight vector.

| flag | meaning |
|---|---|
| `--workdir` | scratch dir (default `work/local`) |
| `--component` | `sv` (default) or `rd` |
| `--windows` | `sv`: windows per task |
| `--patients` | `rd`: patients per task (default 4) |
| `--fresh` | wipe the workdir first |
| `--model` | the strong `.dvw` (e.g. `work/dv_ref/model.dvw`) |
| `--weak` | optional weaker fine-tune `.npz` |
| `--base-npz` | stock weights |
| `--dv-root` | rootfs |

### `scripts/build_resources.py`

| flag | meaning |
|---|---|
| `--local-data DIR` | use pre-downloaded inputs instead of downloading |
| `--with-reference` | also fetch the 0.9 GB GRCh38 no-alt reference into `resources/cache/` |
| `--rebuild` | rebuild the committed small resources (`mendelian_genes.bed.gz`, `clinvar_sv.tsv.gz`) |

Validators check every resource against `RESOURCE_SHA256` in `niome/config.py`.

### `scripts/deepvariant/pull_image.py`

```bash
python3 scripts/deepvariant/pull_image.py [ROOTFS] [TAG]     # defaults: /agent/dv-root 1.10.0
```

Pulls `google/deepvariant:<TAG>` (amd64) from Docker Hub into a plain directory, applying whiteouts.
No Docker needed. Resumable: finished layers are recorded in `<ROOTFS>.layers`, downloads staged in
`<ROOTFS>.pull`. The result is the rootfs for `--dv-root` with the chroot backend (needs root for
`chroot`).

### `scripts/deepvariant/run_bench.sh`

```bash
scripts/deepvariant/run_bench.sh ROOTFS TASK_DIR [TASK_DIR ...]
```

Runs stock `run_deepvariant` (WGS) on task BAMs inside the rootfs; writes
`<task>/deepvariant.vcf.gz`. Reference from `$NIOME_REF` (default
`resources/cache/GRCh38.fa.gz`). Works where mount/unshare are not permitted and stays under a 1 GB
cgroup. Score the output with `niome-score --task TASK_DIR --calls TASK_DIR/deepvariant.vcf.gz`.

### `scripts/deepvariant/gpu_rootfs_prep.sh`

```bash
python3 scripts/deepvariant/pull_image.py /opt/dv-root-gpu 1.10.0-gpu      # ~9.8 GB download, ~17 GB on disk
sudo bash scripts/deepvariant/gpu_rootfs_prep.sh /opt/dv-root-gpu
python3 scripts/finetune_dv.py train --gpu --dv-root /opt/dv-root-gpu --examples-from /opt/dv-root ...
```

Miner-side and training only. Prepares the `-gpu` rootfs for chroot use without mounts:
- the `/dev`, `/proc` and `/sys` prep from `run_bench.sh`
- the GPU device nodes and a `/proc/driver/nvidia` snapshot
- the host driver's userspace libraries (exact running version) in `/usr/local/nvidia/lib64`
- `noprocname.c`, built inside the image as `/usr/local/lib/libnoprocname.so`

Without the shim, `libcuda` fails `cuInit` with `CUDA_ERROR_OPERATING_SYSTEM`, because a static `/proc` has no
`/proc/self/task/<tid>/comm` for naming its threads. The script ends by checking that TensorFlow sees the GPU.
Re-run it after a host driver update or a re-pull. `make_examples`, `call_variants` and benchmarks must keep
using the pinned CPU image, so your numbers match the validators'.

---

## DeepVariant layer

### `niome/dv/tools/dvtools.py`

Runs **inside** the pinned image (its Python + TensorFlow); no niome imports. Normally invoked by
`DVRuntime`, but usable directly in the rootfs:

| command | arguments | does |
|---|---|---|
| `export-base` | `OUT.npz` | stock WGS saved model (`/opt/models/wgs`) -> npz keyed by keras weight name |
| `npz2ckpt` | `NPZ CKPT_DIR` | rebuild DeepVariant's own InceptionV3 and assign the tensors; writes a checkpoint `call_variants` loads (weights never become code) |
| `filter` | `IN.tfrecord.gz OUT.tfrecord.gz MIN_LEN` | keep only SV-sized candidate sites |
| `finetune` | `EXAMPLES INIT_NPZ OUT_NPZ steps lr batch min_len seed train_from [val_examples save_every lr_schedule warmup in_ram(0 memmap / 1 RAM / z zlib in RAM) class_weights bn optimizer max_rel anchor_npz recal_batches hard_bp hard_frac dropout ema label_smoothing weight_decay]` | SGD+momentum (or Adam) on training examples (comma-separated list, or `@FILE` naming a file of comma- or newline-separated paths; `DVRuntime` always passes `@FILE`, since thousands of tasks inline exceed the kernel's 128 KiB argv-string limit), layers before `train_from` frozen, BatchNorm fixed unless `bn=train` (offsets and statistics, statistics recomputed at the end) or `bn=beta` (offsets only), optional per-label loss weights, hard-pair oversampling (`hard_bp`, `hard_frac`) per-tensor projection to `max_rel` of the anchor's norm, and DeepVariant-style regularisation (dropout before the head, weight moving average, label smoothing, L2 on the trained kernels; all off by default); always writes all tensors |
| `bnrecal` | `EXAMPLES IN_NPZ OUT_NPZ [batches batch min_len seed val_examples max_rel anchor_npz]` (EXAMPLES as for `finetune`) | recompute BatchNorm moving statistics of `IN_NPZ` by training-mode forward passes (no weight updates), optional projection; prints validation accuracy before and after |

DeepVariant's Python sources (`deepvariant.keras_modeling`, `third_party.nucleus` protos) exist in the image
only inside `/opt/deepvariant/bin/*.zip`. On first use `dvtools.py` unpacks `call_variants.zip` to
`/opt/dvrun` (or `/tmp/dvrun` if `/opt` is read-only) and reuses it afterwards. Set `DV_RUNFILES` to
point at an existing `runfiles/` directory instead. Without this step, `filter` fails with
`ModuleNotFoundError: No module named 'third_party'`.

### `DVRuntime` (`niome/dv/runtime.py`)

| backend | runs |
|---|---|
| `chroot` | `chroot <root> /usr/bin/env -i ...`; exchange dir must be `<root>/svs` |
| `docker` | `docker run --rm --network none --memory 4g -v <exchange>:/svs <image@digest>` (exchange default `/tmp/svs-exchange`) |

All files move through the exchange dir, seen as `/svs` inside the image; the reference is staged at
`/svs/ref/GRCh38.fa.gz`. Per task: `make_examples` once -> SV-size filter once -> per model
`npz2ckpt` -> `call_variants` -> `postprocess_variants`. Pinned values (image digest, batch size,
`min_len`, threads, timeout) are in `DVSpec` ([validation.md](validation.md)). Threads are pinned via
`TF_NUM_INTRAOP_THREADS`/`OMP_NUM_THREADS`, `PYTHONHASHSEED=0`, no GPU. The one exception is
`DVRuntime.train_env`: extra environment applied to `finetune` only (miner GPU training via
`finetune_dv.py --gpu`). Scoring steps never use it.

---

## External binaries

### minimap2 2.28 (required)

Task alignment is part of the protocol: every validator must use **minimap2 2.28-r1209**
(`MINIMAP2_VERSION`), recorded in each task's provenance. `tools/` is gitignored, so it is not in the
repo or source tarball. Install:

```bash
mkdir -p tools
curl -L -o tools/minimap2-2.28_x64-linux.tar.bz2 \
  https://github.com/lh3/minimap2/releases/download/v2.28/minimap2-2.28_x64-linux.tar.bz2
sha256sum tools/minimap2-2.28_x64-linux.tar.bz2
# 51f2cf0e486d0f9f88ace1aa58fdc56571382a676ea0889ae607301c60693377
tar -xjf tools/minimap2-2.28_x64-linux.tar.bz2 -C tools
sha256sum tools/minimap2-2.28_x64-linux/minimap2
# 56e910107685c2448c5b673e094098bfdf70472bfa46f0b38c617edb8438e0dd
tools/minimap2-2.28_x64-linux/minimap2 --version     # 2.28-r1209
```

Lookup order: `$NIOME_MINIMAP2`, then `tools/minimap2-2.28_x64-linux/minimap2`, then `minimap2`
on `PATH` (must still be 2.28).

### DeepVariant 1.10.0

The rootfs from `pull_image.py` (chroot) or the pinned image digest (docker). See above.

### Not used

Delly, truvari and other SV callers/matchers are not dependencies: matching is reimplemented in
`niome/components/sv/scoring/`. bcftools and samtools are not needed either: `rd` uses pysam
(sort, index, fixmate, markdup, a read pileup for QC). A `tools/delly_*` directory left from earlier experiments can be deleted.

---

## Environment variables

| variable | default | used by |
|---|---|---|
| `NIOME_DV_ROOT` | `/opt/dv-root` (`DVSpec.root`); scripts default `/agent/dv-root` | DeepVariant rootfs |
| `NIOME_MINIMAP2` | `tools/minimap2-2.28_x64-linux/minimap2` | minimap2 binary |
| `NIOME_RESOURCES` | `<repo>/resources` | resources dir (cache in `<resources>/cache`) |
| `NIOME_REF` | `resources/cache/GRCh38.fa.gz` | `run_bench.sh` reference |
| `NIOME_KEY_SOURCES` | unset | comma-separated validator key URLs for `niome-miner seal` (overridden by `--key-source`) |
| `NIOME_TASK_SALT` | empty | `seeding.task_seed`: extra salt mixed into every epoch's task seed. **Changes the task**: a task built with a salt cannot be rebuilt from the published seed without it |
| `NIOME_SCHEDULE_SOURCE` | unset | `niome-miner seal/pay/submit/status`: URL of a validator's `schedule.json` (overridden by `--schedule-source`) |
| `NIOME_RD_WORKERS` | 4 | `rd` build: patients rendered in parallel (does not change the task) |
| `NIOME_RD_THREADS` | set per worker | `rd` build: minimap2 / sort threads per patient (does not change the task) |
| `NIOME_RD_MM2_SLOTS` | from free memory | `rd` build: minimap2 processes at once on the host (each holds the 8.7 GB index, ~11 GB RSS; shared across builds through lock files in `resources/rd/.locks`) |
| `DV_RUNFILES` | auto: `/opt/dvrun/runfiles`, unpacked from `call_variants.zip` | `dvtools.py` inside the image |
