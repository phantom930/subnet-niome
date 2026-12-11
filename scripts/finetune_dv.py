#!/usr/bin/env python3
"""Reference miner: fine-tune DeepVariant WGS on seeded training tasks and pack a .dvw.

    python3 scripts/finetune_dv.py examples          # training-mode make_examples on work/train/t*
    python3 scripts/finetune_dv.py train             # dvtools finetune -> work/dv_ref/model.npz
    python3 scripts/finetune_dv.py pack              # -> work/dv_ref/model.dvw (validated)

GPU training (miner-side only; examples and every scoring step stay on the pinned CPU image):
    python3 scripts/finetune_dv.py train --gpu --dv-root /opt/dv-root-gpu --examples-from /opt/dv-root ...
with /opt/dv-root-gpu prepared by scripts/deepvariant/gpu_rootfs_prep.sh.

Training tasks come from `niome-task --component sv --seed train-<i>` (any seed: they are not evaluation seeds).
This reference miner trains on the ``sv`` component's anchored candidates only.
Examples come from the same candidates validators use (protocol v4: the task's private/candidates.vcf.gz,
every planted SV plus hard decoys from components/sv/genome/decoys.py, imported into make_examples); each candidate is labeled with the genotype of the truth SV the scorer
would match it to, or 0/0. Only SV-sized candidates (>= 30 bp) are used, the same filter validators apply.
"""
import argparse
import glob
import json
import os
import shutil
import sys

import pysam

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from niome.config import PROTOCOL_VERSION, Config  # noqa: E402
from niome.dv import bundle as B  # noqa: E402
from niome.dv.runtime import DVRuntime  # noqa: E402

OUT = os.path.join(HERE, "work", "dv_ref")   # --out
TRAIN = os.path.join(HERE, "work", "train")              # --train-dir


def explicit_truth(src: str, dst: str) -> str:
    tmp = dst[:-3]
    with pysam.VariantFile(src) as vin, pysam.VariantFile(tmp, "w", header=vin.header) as vout:
        for r in vin:
            if all(not a.startswith("<") for a in (r.alts or ())):
                vout.write(r)
    pysam.tabix_compress(tmp, dst, force=True)
    pysam.tabix_index(dst, preset="vcf", force=True)
    os.remove(tmp)
    return dst


HELD_OUT_PREFIXES = ("bench",)  # seeds scripts/benchmark.py evaluates on: never train on them


def tasks(pattern):
    """Task dirs matching ``pattern``: one glob, or several separated by commas (their union)."""
    out = sorted({d for pat in pattern.split(",") if pat for d in glob.glob(os.path.join(TRAIN, pat))
                  if os.path.isdir(d)})
    for d in out:
        outer = os.path.join(d, "task.json")
        if os.path.exists(outer) and json.load(open(outer)).get("component", "sv") != "sv":
            raise SystemExit(f"{d} is not an sv task (this script trains on sv's anchored candidates)")
        meta = os.path.join(d, "public", "task.json")
        if not os.path.exists(meta):
            raise SystemExit(f"{d} is incomplete (no public/task.json): delete or regenerate it")
        if json.load(open(meta)).get("protocol") != PROTOCOL_VERSION:
            raise SystemExit(f"{d} was built by an older protocol: regenerate it with niome-task "
                             f"(v{PROTOCOL_VERSION} task BAMs differ)")
        seed_txt = os.path.join(d, "private", "seed.txt")
        seed = open(seed_txt).read().strip() if os.path.exists(seed_txt) else ""
        if seed.startswith(HELD_OUT_PREFIXES):
            raise SystemExit(f"{d} has benchmark seed {seed!r}: training on it leaks the evaluation set")
    return out


def ready(rt, dirs):
    return [task_rel(t) for t in dirs if os.path.exists(rt.host(f"{task_rel(t)}/done.json"))]


def task_rel(t):
    return f"tasks/{os.path.basename(TRAIN)}_v{PROTOCOL_VERSION}_{os.path.basename(t)}"


# preload shim built by scripts/deepvariant/gpu_rootfs_prep.sh: lets libcuda start in a chroot whose /proc
# is a static snapshot (unprivileged containers cannot mount procfs)
GPU_SHIM = "/usr/local/lib/libnoprocname.so"


def _link_or_copy(src, dst):
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def sync_examples(src_root, rt, dirs):
    """Hard-link prepared example dirs from another DV root's exchange (e.g. the CPU rootfs that ran the
    examples phase) into ``rt``'s exchange. A copy whose done.json differs from the source is replaced."""
    n = 0
    for t in dirs:
        rel = task_rel(t)
        src, dst = os.path.join(src_root, "svs", rel), rt.host(rel)
        s_done, d_done = os.path.join(src, "done.json"), os.path.join(dst, "done.json")
        if not os.path.exists(s_done):
            continue
        if os.path.exists(d_done) and open(s_done, "rb").read() == open(d_done, "rb").read():
            continue
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(src, dst, copy_function=_link_or_copy)
        n += 1
    print(f"[train] synced {n} example dirs from {src_root}", flush=True)


def main():
    global OUT, TRAIN
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phase", choices=["examples", "train", "pack", "recal"])
    ap.add_argument("--tasks", default="t*", help="task dirs in --train-dir: a glob, or comma-separated globs")
    ap.add_argument("--dv-root", default=os.environ.get("NIOME_DV_ROOT", "/opt/dv-root"))
    ap.add_argument("--backend", default="chroot")
    ap.add_argument("--steps", type=int, default=300)
    ap.add_argument("--lr", type=float, default=1e-4)
    ap.add_argument("--batch", type=int, default=8)
    ap.add_argument("--train-from", default="mixed9")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--lr-schedule", choices=["const", "cosine"], default="const",
                    help="train: constant rate, or cosine decay from --lr to 0 over the steps after --warmup")
    ap.add_argument("--warmup", type=int, default=0, help="train: steps of linear ramp from 0 to --lr")
    ap.add_argument("--init", default=None,
                    help="train: npz to start from (default: the stock base in --out); e.g. a previous "
                         "model.npz to keep training it")
    ap.add_argument("--class-weights", default="",
                    help="train: per-label loss weights 'w0,w1,w2' for 0/0, 0/1, 1/1 (e.g. 1,1,2 doubles hom-alt); "
                         "default unweighted")
    ap.add_argument("--bn", choices=["frozen", "train", "beta"], default="frozen",
                    help="train: BatchNorm layers fixed (default), trained (gamma/beta + moving statistics), or "
                         "beta (offsets trained, base inference statistics kept)")
    ap.add_argument("--optimizer", choices=["sgd", "adam"], default="sgd", help="train: SGD+momentum (default) or Adam")
    ap.add_argument("--max-rel", type=float, default=0.0,
                    help="train: project each tensor to ||w-base|| <= MAX_REL*||base|| during training (stock base in "
                         "--out as the anchor); keeps the bundle under the validator's 1.0 per-tensor cap (e.g. 0.95)")
    ap.add_argument("--recal-batches", type=int, default=1000,
                    help="train with --bn train / recal: forward batches that recompute BatchNorm statistics for "
                         "the final weights (recal reads --model in --out, writes <model>.recal.npz)")
    ap.add_argument("--hard-bp", type=int, default=0,
                    help="train: hard pairs = a 0/0 candidate within this many bp of a same-kind variant candidate "
                         "(v4 near-miss decoys shifted 1-2 bp cause nearly all decoy false positives); 0 = off")
    ap.add_argument("--hard-frac", type=float, default=0.0,
                    help="train: fraction of each batch drawn from the hard pairs (needs --hard-bp); 0 = uniform")
    ap.add_argument("--dropout", type=float, default=None,
                    help="train: rate of the model's dropout before the classification head, applied in every "
                         "training step (DeepVariant trains with 0.2); default: only with --bn train, at 0.2")
    ap.add_argument("--ema", type=float, default=0.0,
                    help="train: save an exponential moving average of the weights, decay per step (e.g. 0.9999 "
                         "~ the last 10k steps); 0 = off")
    ap.add_argument("--label-smoothing", type=float, default=0.0,
                    help="train: label smoothing of the training loss (DeepVariant uses 0.01); 0 = off")
    ap.add_argument("--weight-decay", type=float, default=0.0,
                    help="train: L2 penalty WD*sum(w^2) over the trained kernels (DeepVariant's model: 4e-5); 0 = off")
    ap.add_argument("--in-ram", action="store_true",
                    help="train: hold the examples in memory instead of a disk memmap (~0.15 MB each; the "
                         "memmap needs up to twice that on disk while it grows)")
    ap.add_argument("--packed", action="store_true",
                    help="train: hold the examples zlib-compressed in memory (~4 KB each instead of ~0.15 MB; each "
                         "batch is decompressed as it is drawn), for more examples than --in-ram fits (~2 million "
                         "per 340 GB); implies --in-ram")
    ap.add_argument("--model", default="model.npz", help="pack: weights file in --out to pack (e.g. model.step300.npz)")
    ap.add_argument("--save-every", type=int, default=0,
                    help="also save model.step<N>.npz every N steps (learning curves; pack them with --model)")
    ap.add_argument("--val-tasks", default=None,
                    help="glob of prepared work/train tasks to hold out for validation (default: the last --val-n)")
    ap.add_argument("--val-n", type=int, default=2, help="tasks held out when --val-tasks is not given (0 = none)")
    ap.add_argument("--out", default=OUT, help="output dir for base.npz, model.npz, model.dvw and logs")
    ap.add_argument("--train-dir", default=TRAIN, help="directory holding the niome-task training tasks")
    ap.add_argument("--gpu", action="store_true",
                    help="train: run finetune on the GPU; --dv-root must be a DeepVariant -gpu rootfs prepared by "
                         "scripts/deepvariant/gpu_rootfs_prep.sh (examples and scoring stay on the CPU image)")
    ap.add_argument("--examples-from", default=None,
                    help="train: DV root whose exchange holds the prepared examples (e.g. /opt/dv-root when "
                         "--dv-root is the GPU rootfs); they are hard-linked into --dv-root's exchange first")
    a = ap.parse_args()
    if a.hard_frac and a.hard_bp <= 0:
        ap.error("--hard-frac needs --hard-bp > 0")
    if not 0.0 <= a.hard_frac < 1.0:
        ap.error("--hard-frac must be in [0, 1)")
    OUT, TRAIN = os.path.abspath(a.out), os.path.abspath(a.train_dir)
    rt = DVRuntime(backend=a.backend, root=a.dv_root)
    if a.gpu:
        if a.phase != "train":
            ap.error("--gpu applies to the train phase only")
        if not os.path.isdir(os.path.join(a.dv_root, "usr", "local", "cuda")):
            ap.error(f"--gpu needs a DeepVariant -gpu rootfs as --dv-root ({a.dv_root} has no CUDA)")
        rt.train_env = {"CUDA_VISIBLE_DEVICES": "0", "TF_FORCE_GPU_ALLOW_GROWTH": "true"}
        if os.path.exists(os.path.join(a.dv_root, GPU_SHIM.lstrip("/"))):
            rt.train_env["LD_PRELOAD"] = GPU_SHIM
    os.makedirs(OUT, exist_ok=True)
    log = os.path.join(OUT, f"{a.phase}.log")
    cfg = Config.load(None)
    if a.phase == "examples":
        rt.stage_reference(cfg.paths.reference)
        for t in tasks(a.tasks):
            name = os.path.basename(task_rel(t))
            truth = os.path.join(t, "private", "truth.vcf.gz")
            if rt.candidates == "dv":  # stock caller labels only explicit alleles
                truth = explicit_truth(truth, os.path.join(OUT, "truth_tmp.vcf.gz"))
            rel = rt.prepare_task(t, name, log=log, truth=truth, confident=os.path.join(t, "private", "confident.bed"))
            print(f"[examples] {name}: {rt.n_examples(rel)} bytes of SV-sized examples", flush=True)
    elif a.phase == "train":
        if a.examples_from:
            sync_examples(a.examples_from, rt, tasks(a.tasks) + (tasks(a.val_tasks) if a.val_tasks else []))
        rels = ready(rt, tasks(a.tasks))
        if a.val_tasks:
            val = ready(rt, tasks(a.val_tasks))
            rels = [r for r in rels if r not in val]
        else:  # hold out the last --val-n tasks (by name) so the reported accuracy is not memorisation
            k = a.val_n if 0 < a.val_n < len(rels) else 0
            val, rels = rels[len(rels) - k:], rels[:len(rels) - k]
        if not rels:
            raise SystemExit(f"no prepared training tasks match {a.tasks!r} (run the examples phase first)")
        print(f"[train] {len(rels)} train tasks, {len(val)} validation tasks: {[os.path.basename(v) for v in val]}",
              flush=True)
        base = os.path.join(OUT, "base.npz")
        if not os.path.exists(base):
            rt.export_base(base, log=log)
        init = os.path.abspath(a.init) if a.init else base
        if a.init:
            B.load_npz_weights(init)   # fail early on a missing / malformed file
            print(f"[train] starting from {init}", flush=True)
        rt.finetune(rels, init, os.path.join(OUT, "model.npz"), steps=a.steps, lr=a.lr, batch=a.batch,
                    seed=a.seed, train_from=a.train_from, val_rels=val, log=log, save_every=a.save_every,
                    lr_schedule=a.lr_schedule, warmup=a.warmup, in_ram=a.in_ram, class_weights=a.class_weights,
                    bn=a.bn, optimizer=a.optimizer, max_rel=a.max_rel, anchor_npz=base if a.max_rel > 0 else None,
                    recal_batches=a.recal_batches, hard_bp=a.hard_bp, hard_frac=a.hard_frac, packed=a.packed,
                    dropout=a.dropout, ema=a.ema, label_smoothing=a.label_smoothing, weight_decay=a.weight_decay)
        with open(log) as fh:  # echo the metric lines (the log also holds the Keras model summary)
            for line in fh.read().splitlines()[-15:]:
                if line.startswith("{"):
                    print("   ", line)
        print(f"[train] done -> {OUT}/model.npz", flush=True)
    elif a.phase == "recal":  # recompute BatchNorm moving statistics of --model (e.g. a --bn train checkpoint)
        if a.examples_from:
            sync_examples(a.examples_from, rt, tasks(a.tasks) + (tasks(a.val_tasks) if a.val_tasks else []))
        rels = ready(rt, tasks(a.tasks))
        val = ready(rt, tasks(a.val_tasks)) if a.val_tasks else []
        rels = [r for r in rels if r not in val]
        if not rels:
            raise SystemExit(f"no prepared tasks match {a.tasks!r} (run the examples phase first)")
        base = os.path.join(OUT, "base.npz")
        src = os.path.join(OUT, a.model)
        dst = os.path.join(OUT, a.model[:-4] + ".recal.npz")
        print(f"[recal] {src} on {len(rels)} tasks, {a.recal_batches} batches of {a.batch} -> {dst}", flush=True)
        rt.bnrecal(rels, src, dst, batches=a.recal_batches, batch=a.batch, seed=a.seed, val_rels=val,
                   max_rel=a.max_rel, anchor_npz=base if a.max_rel > 0 else None, log=log)
        with open(log) as fh:
            for line in fh.read().splitlines()[-6:]:
                if line.startswith("{"):
                    print("   ", line)
        print(f"[recal] done -> {dst}", flush=True)
    else:
        base = B.base_weights(os.path.join(OUT, "base.npz"))
        w = B.load_npz_weights(os.path.join(OUT, a.model))
        data = B.pack(w, name="niome-reference-ft", notes=f"{a.train_from}+ fine-tune, steps={a.steps} lr={a.lr} schedule={a.lr_schedule}"
                                                         f" warmup={a.warmup}" + (f" init={os.path.basename(a.init)}" if a.init else "")
                                                         + (f" class_weights={a.class_weights}" if a.class_weights else "")
                                                         + (f" bn={a.bn}" if a.bn != "frozen" else "")
                                                         + (f" optimizer={a.optimizer}" if a.optimizer != "sgd" else "")
                                                         + (f" max_rel={a.max_rel}" if a.max_rel else "")
                                                         + (f" hard={a.hard_bp}bp/{a.hard_frac}" if a.hard_frac else ""))
        m = B.load(data, base=base)
        dvw = a.model[:-4] + ".dvw"
        with open(os.path.join(OUT, dvw), "wb") as fh:
            fh.write(data)
        print(f"[pack] {dvw} {len(data)} bytes, model hash {m.file_sha256}, tensor digest {m.sha256}, delta {m.stats}")


if __name__ == "__main__":
    main()
