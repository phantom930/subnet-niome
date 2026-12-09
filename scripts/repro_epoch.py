#!/usr/bin/env python3
"""Reproduce a validator epoch's scoring exactly, from the published task seed, with the validator's own code.

    python3 scripts/repro_epoch.py --epoch 1 \\
        --model uid94=work/dv_v4_gpu_b/model.dvw \\
        --model uid181:418ed0c960db5989d2221e64850adeebc18f209feb851255467e945ba75ddb46=king.npz \\
        --vs uid181

Steps, each the validator's own function and configuration:
  1. the epoch's task seed and digest from the leaderboard API (``/leaderboard?epoch=N``: task.seed,
     task.digest), or ``--seed`` / ``--digest``;
  2. ``tasks.source.get_task`` builds the task (default Config: 24 windows, pinned resources and minimap2)
     and compares sha256(pack_task) with the published digest. That digest is not portable: reads.bam's
     @PG header lines embed the builder's absolute paths and a random mkdtemp name, so no rebuild (not even
     the validator's own) reproduces it. A header-free content digest is printed instead, and exact
     agreement with the published scores is the real check (``--strict-digest`` stops on a mismatch);
  3. each model is opened like ``validator.intake`` (``bundle.load`` -> ``save_npz``); a .npz (a published
     king) is packed first; base DeepVariant is added as in ``validator.epoch``;
  4. ``validator.evaluate.score_entries`` with a DVRuntime configured exactly as ``validator.neuron``
     (threads, batch size, size filter, anchored candidates, argmax postprocess);
  5. composite and components as ``king.decide`` / ``evaluate.components``, rounded as the leaderboard
     (``publish.pct``), and compared field by field with the published rows (matched by model hash).
``--vs LABEL`` adds the validator's paired-window bootstrap of every other model against LABEL, with the
epoch's own bootstrap RNG (``rng(seed, "bootstrap")``) and its margin rule (would it take the crown).

Model specs: ``LABEL=PATH`` or ``LABEL:MODEL_HASH=PATH`` (MODEL_HASH = the committed hash, matched against
leaderboard rows; default for a .dvw: its file sha256). Per-model VCFs and window counts are kept under
--workdir (the validator deletes its copies).
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import urllib.request

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from niome.config import PROTOCOL_VERSION, Config  # noqa: E402
from niome.dv import bundle as B  # noqa: E402
from niome.dv.runtime import DVRuntime  # noqa: E402
from niome.scoring.metrics import composite, paired_bootstrap  # noqa: E402
from niome.seeding import rng  # noqa: E402
from niome.tasks.source import get_task, verify_resources  # noqa: E402
from niome.validator.evaluate import components, score_entries  # noqa: E402
from niome.validator.king import BASE_HOTKEY, Entry  # noqa: E402
from niome.validator.publish import pct  # noqa: E402

API = "https://niome-leaderboard.genomes.io/api"


class KeepingRuntime(DVRuntime):
    """The validator's runtime; also copies each scored VCF out before score_entries deletes it."""
    keep_dir: str = ""

    def call(self, task_rel, model_rel, out_vcf, log=None):
        r = super().call(task_rel, model_rel, out_vcf, log=log)
        for ext in ("", ".tbi"):
            if os.path.exists(out_vcf + ext):
                shutil.copyfile(out_vcf + ext, os.path.join(self.keep_dir, os.path.basename(out_vcf) + ext))
        return r


def fetch_epoch(api: str, epoch: int) -> dict:
    req = urllib.request.Request(f"{api}/leaderboard?epoch={epoch}", headers={"User-Agent": "niome-validator"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def content_digest(task_dir: str) -> str:
    """sha256 over the task's content: every TASK_FILES file except reads.bam(.bai), plus reads.bam's
    alignment records (not its header, whose @PG lines carry build paths)."""
    import pysam
    from niome.tasks.source import TASK_FILES
    h = hashlib.sha256()
    for rel in sorted(TASK_FILES):
        p = os.path.join(task_dir, rel)
        if rel.startswith("public/reads.bam") or not os.path.exists(p):
            continue
        h.update(rel.encode() + b"\0" + open(p, "rb").read())
    with pysam.AlignmentFile(os.path.join(task_dir, "public", "reads.bam")) as bam:
        for r in bam.fetch(until_eof=True):
            h.update(r.to_string().encode() + b"\n")
    return h.hexdigest()


def parse_model(spec: str):
    label, path = spec.split("=", 1)
    mhash = None
    if ":" in label:
        label, mhash = label.split(":", 1)
    return label, mhash, path


def open_model(label, mhash, path, base, priv):
    """Like validator.intake._open: validated bundle -> 0600 npz for the runtime."""
    if path.endswith(".npz"):
        data = B.pack(B.load_npz_weights(path), name=label, notes="repro_epoch: packed from published npz")
        file_hash = None
    else:
        data = open(path, "rb").read()
        file_hash = hashlib.sha256(data).hexdigest()
    m = B.load(data, base=base)
    model_hash = mhash or file_hash or m.sha256
    e = Entry(label, None, model_hash, 0)
    e.digest = m.sha256
    e.npz_path = m.save_npz(os.path.join(priv, f"{label}_{model_hash[:16]}.npz"))
    os.chmod(e.npz_path, 0o600)
    e.valid, e.status = True, "ok"
    return e, file_hash


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--epoch", type=int, required=True)
    ap.add_argument("--model", action="append", default=[], help="LABEL[:MODEL_HASH]=PATH (.dvw or .npz); repeat")
    ap.add_argument("--vs", default=None, help="label of the reference entry (e.g. the king) for the bootstrap")
    ap.add_argument("--workdir", default=os.path.join(HERE, "work", "repro"))
    ap.add_argument("--dv-root", default=os.environ.get("NIOME_DV_ROOT", "/opt/dv-root"))
    ap.add_argument("--base-npz", default=os.path.join(HERE, "work", "dv_v4", "base.npz"),
                    help="stock DeepVariant weights (bundle validation, as the validator's base.npz)")
    ap.add_argument("--api", default=API)
    ap.add_argument("--seed", default=None, help="task seed (default: the published one)")
    ap.add_argument("--digest", default=None, help="expected task digest (default: the published one)")
    ap.add_argument("--no-api", action="store_true", help="offline: needs --seed (and --digest to verify)")
    ap.add_argument("--skip-resource-check", action="store_true")
    ap.add_argument("--strict-digest", action="store_true", help="stop if the task digest differs from the published")
    a = ap.parse_args()

    cfg = Config()
    published = {} if a.no_api else fetch_epoch(a.api, a.epoch)
    if not a.no_api and published.get("epoch") != a.epoch:
        raise SystemExit(f"API answered epoch {published.get('epoch')}, not {a.epoch}")
    seed = a.seed or published.get("task", {}).get("seed")
    want_digest = a.digest or published.get("task", {}).get("digest")
    if not seed:
        raise SystemExit("no task seed: the API does not publish one for this epoch; pass --seed")
    print(f"[repro] epoch {a.epoch} protocol {PROTOCOL_VERSION} seed {seed}", flush=True)

    if not a.skip_resource_check:
        verify_resources(cfg)
    ep = os.path.join(a.workdir, f"epoch_{a.epoch}")
    task_dir, priv, run_dir, keep = (os.path.join(ep, d) for d in ("task", "private", "runs", "vcf"))
    for d in (priv, keep):
        os.makedirs(d, mode=0o700, exist_ok=True)
    src = get_task(None, cfg, a.epoch, seed, 0, task_dir, log=print)
    if src.get("seed") != seed:
        raise SystemExit(f"{task_dir} holds the task for seed {src.get('seed')}; use another --workdir")
    ok = want_digest is None or src["digest"] == want_digest
    print(f"[repro] task digest {src['digest']} published {want_digest}: {'MATCH' if ok else 'MISMATCH'}",
          flush=True)
    print(f"[repro] content digest (BAM records + every other task file, no BAM header): "
          f"{content_digest(task_dir)}", flush=True)
    if not ok:
        if a.strict_digest:
            raise SystemExit("the rebuilt task's digest differs from the published one (--strict-digest)")
        print("[repro] digest differs as expected (reads.bam @PG lines hold paths and a random temp dir); "
              "the score comparison below decides", flush=True)

    rt = KeepingRuntime(backend=cfg.dv.backend, root=a.dv_root, image=cfg.dv.image, threads=cfg.dv.threads,
                        batch_size=cfg.dv.batch_size, min_len=cfg.match.sizefilt, timeout_s=cfg.dv.timeout_s,
                        candidates=cfg.dv.candidates, postprocess=cfg.dv.postprocess)
    rt.keep_dir = keep
    base = B.base_weights(a.base_npz)
    base_e = Entry(BASE_HOTKEY, None, B.SPEC["base_digest"], -1, valid=True, status="ok", is_base=True,
                   digest=B.SPEC["base_digest"])
    entries, labels = [base_e], {id(base_e): "base"}
    for spec in a.model:
        label, mhash, path = parse_model(spec)
        e, fh = open_model(label, mhash, path, base, priv)
        entries.append(e)
        labels[id(e)] = label
        print(f"[repro] {label}: {path} model hash {e.model_hash[:16]} (file {fh[:16] if fh else '-'}) "
              f"digest {e.digest[:16]}", flush=True)

    # the validator's exchange name is epoch_<N>; a digest-qualified name keeps cached examples task-specific
    score_entries(entries, task_dir, run_dir, cfg, rt, f"repro_epoch_{a.epoch}_{src['digest'][:12]}", None,
                  lambda *x, **k: print(*x, flush=True))
    for e in entries:
        e.score = composite(e.counts.sum(0), cfg.weights)[0] if e.valid and e.counts is not None else 0.0

    rows = {r["model"]: r for r in published.get("rows", [])}
    base_row = next((r for r in published.get("rows", []) if r.get("base")), None)
    report = {"epoch": a.epoch, "seed": seed, "task_digest": src["digest"], "digest_match": ok, "entries": {}}
    counts = {}
    print(f"\n{'entry':10s} {'status':7s} {'score':>7s} {'published':>9s}  components (ours | published)")
    all_match = True
    for e in entries:
        lab = labels[id(e)]
        comps = {k: pct(v) for k, v in components(e, cfg).items()}
        pub = base_row if e.is_base else rows.get(e.model_hash)
        mine = {"status": e.status, "score_pct": pct(e.score) if e.valid else 0.0, "components_pct": comps}
        same = None
        if pub is not None:
            same = (pub["status"] == mine["status"] and pub["score_pct"] == mine["score_pct"]
                    and pub["components_pct"] == comps)
            all_match &= same
        report["entries"][lab] = {**mine, "model_hash": e.model_hash, "digest": e.digest,
                                  "output_hash": e.output_hash, "published": pub and
                                  {k: pub[k] for k in ("uid", "status", "score_pct", "components_pct")},
                                  "match": same}
        if e.counts is not None:
            counts[lab] = e.counts
        tag = "" if same is None else ("MATCH" if same else "DIFF")
        print(f"{lab:10s} {e.status:7s} {mine['score_pct']:7.2f} {pub['score_pct'] if pub else '-':>9}  {tag}")
        for k, v in comps.items():
            pv = pub["components_pct"].get(k) if pub else None
            print(f"{'':20s}{k:15s} {v:7.2f} | {pv if pv is not None else '-'}")

    if a.vs:
        ref = next((e for e in entries if labels[id(e)] == a.vs), None)
        if ref is None or ref.counts is None:
            raise SystemExit(f"--vs {a.vs}: no scored entry with that label")
        print(f"\npaired-window bootstrap vs {a.vs} (validator RNG rng(seed,'bootstrap'), "
              f"{cfg.epoch.bootstrap_reps} reps, margin {cfg.epoch.margin}):")
        report["vs"] = {"ref": a.vs, "comparisons": {}}
        for e in entries:
            if e is ref or e.is_base or e.counts is None:
                continue
            obs, lo, hi, p = paired_bootstrap(e.counts, ref.counts, cfg.epoch.bootstrap_reps, rng(seed, "bootstrap"),
                                              cfg.weights, cfg.epoch.bootstrap_alpha)
            win = obs >= cfg.epoch.margin and lo > 0
            report["vs"]["comparisons"][labels[id(e)]] = {"diff": obs, "ci_lo": lo, "ci_hi": hi,
                                                          "p_not_better": p, "would_take_crown": win}
            print(f"  {labels[id(e)]:10s} diff {obs:+.4f}  95% CI [{lo:+.4f}, {hi:+.4f}]  "
                  f"P(not better) {p:.3f}  takes the crown: {win}")

    with open(os.path.join(ep, "report.json"), "w") as fh:
        json.dump(report, fh, indent=1, default=float)
    np.savez(os.path.join(ep, "counts.npz"), **counts)
    checked = [v["match"] for v in report["entries"].values() if v["match"] is not None]
    print(f"\n[repro] {sum(checked)}/{len(checked)} published rows reproduced exactly"
          + ("" if all_match else " -- DIFFERENCES above") + f"; report {ep}/report.json", flush=True)


if __name__ == "__main__":
    main()
