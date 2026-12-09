"""Helpers that run INSIDE the pinned DeepVariant image (its python + TensorFlow). No niome imports.

    python3 dvtools.py export-base OUT.npz                 # stock WGS saved model -> npz (keras names)
    python3 dvtools.py npz2ckpt WEIGHTS.npz CKPT_DIR       # npz -> keras checkpoint call_variants can load
    python3 dvtools.py filter IN.tfrecord.gz OUT.tfrecord.gz MIN_LEN   # keep SV-sized candidate sites
    python3 dvtools.py finetune ...                        # see finetune()
"""
import json
import math
import os
import sys

os.environ.setdefault("TF_USE_LEGACY_KERAS", "1")
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")
DV_ZIP = "/opt/deepvariant/bin/call_variants.zip"


def _runfiles() -> str:
    """DeepVariant's python sources (keras_modeling, nucleus protos) ship only inside the image's
    py_binary zips. Unpack call_variants.zip once to /opt/dvrun (or /tmp/dvrun) and reuse it."""
    if os.environ.get("DV_RUNFILES"):
        return os.environ["DV_RUNFILES"]
    bases = ("/opt/dvrun", "/tmp/dvrun")
    for base in bases:
        rf = os.path.join(base, "runfiles")
        if os.path.isdir(os.path.join(rf, "com_google_deepvariant", "third_party")):
            return rf
    import shutil
    import zipfile
    for base in bases:
        part = base + ".part"
        try:
            shutil.rmtree(part, ignore_errors=True)
            with zipfile.ZipFile(DV_ZIP) as z:
                z.extractall(part)
            shutil.rmtree(base, ignore_errors=True)
            os.rename(part, base)
            return os.path.join(base, "runfiles")
        except OSError:
            shutil.rmtree(part, ignore_errors=True)
    raise SystemExit(f"cannot unpack {DV_ZIP} to {' or '.join(bases)}; set DV_RUNFILES")


RUNFILES = _runfiles()
sys.path[:0] = [RUNFILES, os.path.join(RUNFILES, "com_google_deepvariant")]

SHAPE = [100, 221, 7]
BASE_MODEL = "/opt/models/wgs"


def _model():
    from deepvariant import keras_modeling
    return keras_modeling.inceptionv3(SHAPE, init_backbone_with_imagenet=False)


def _key(v):
    n = v.name
    return n[:-2] if n.endswith(":0") else n


def export_base(out):
    import numpy as np
    import tensorflow as tf
    loaded = tf.saved_model.load(BASE_MODEL)
    vs = {_key(v): v.numpy() for v in loaded.variables}
    m = _model()
    names = [_key(w) for w in m.weights]
    missing = [n for n in names if n not in vs]
    if missing:
        raise SystemExit(f"saved model lacks {len(missing)} keras weights, e.g. {missing[:3]}")
    np.savez(out, **{n: vs[n].astype(np.float32) for n in names})
    print(json.dumps({"tensors": len(names), "params": int(sum(vs[n].size for n in names))}))


def npz2ckpt(npz, ckpt_dir):
    import numpy as np
    m = _model()
    _load_npz(m, npz)
    os.makedirs(ckpt_dir, exist_ok=True)
    m.save_weights(os.path.join(ckpt_dir, "model"))
    with open(os.path.join(BASE_MODEL, "model.example_info.json")) as fh:
        info = json.load(fh)
    with open(os.path.join(ckpt_dir, "model.example_info.json"), "w") as fh:
        json.dump(info, fh)
    print("ckpt", os.path.join(ckpt_dir, "model"))


def _variant(example):
    from third_party.nucleus.protos import variants_pb2
    v = variants_pb2.Variant()
    v.ParseFromString(example.features.feature["variant/encoded"].bytes_list.value[0])
    return v


def _sv_sized(v, min_len):
    """SV-sized site: some ALT changes the length by >= min_len, or replaces >= min_len reference bases
    with a same-length sequence (an explicit inversion)."""
    r = len(v.reference_bases)
    return any(abs(len(a) - r) >= min_len or (len(a) == r >= min_len) for a in v.alternate_bases)


def filter_examples(src, dst, min_len):
    """Keep every example of a candidate site whose REF/ALT length difference is >= min_len for any ALT.
    Whole sites are kept, so multi-allelic genotyping in postprocess_variants is unchanged."""
    import tensorflow as tf
    min_len = int(min_len)
    opts = tf.io.TFRecordOptions(compression_type="GZIP")
    n_in = n_out = 0
    with tf.io.TFRecordWriter(dst, opts) as w:
        for rec in tf.data.TFRecordDataset([src], compression_type="GZIP"):
            n_in += 1
            ex = tf.train.Example()
            ex.ParseFromString(rec.numpy())
            v = _variant(ex)
            if _sv_sized(v, min_len):
                w.write(rec.numpy())
                n_out += 1
    print(json.dumps({"examples_in": n_in, "examples_out": n_out}))


def _load_npz(m, npz):
    import numpy as np
    z = np.load(npz, allow_pickle=False)
    for w in m.weights:
        a = z[_key(w)]
        if tuple(a.shape) != tuple(w.shape):
            raise SystemExit(f"{_key(w)}: shape {a.shape} != {tuple(w.shape)}")
        w.assign(a.astype(np.float32))


def _save_npz(m, out):
    import numpy as np
    np.savez(out, **{_key(w): w.numpy().astype(np.float32) for w in m.weights})


def _paths(spec):
    """Comma-separated paths, or "@<file>": a file of comma- or newline-separated paths. A long task list
    passed inline exceeds the kernel's 128 KiB limit on one argv string (E2BIG from exec of chroot)."""
    if spec.startswith("@"):
        with open(spec[1:]) as f:
            spec = f.read().replace("\n", ",")
    return [s for s in spec.split(",") if s]


def _site(v, file_idx, chroms):
    """(file index, contig id, start, kind) of a biallelic candidate; kind 0 DEL / 1 INS (DUPs are written as
    insertions) / 2 same-length replacement (INV). Used to find hard pairs (see _hard_pairs)."""
    r, a = len(v.reference_bases), len(v.alternate_bases[0]) if v.alternate_bases else 0
    kind = 2 if r == a else (0 if r > a else 1)
    return (file_idx, chroms.setdefault(v.reference_name, len(chroms)), int(v.start), kind)


def _hard_pairs(S, Y, max_bp):
    """Boolean mask of the examples in a hard pair: a 0/0 example and a variant (label 1 or 2) example of the
    same kind in the same file whose starts differ by 1..max_bp. Protocol v4 near-miss decoys sit 1-40 bp
    from a real SV; the 1-2 bp ones are nearly every decoy false positive. Both sides are marked, so
    oversampling teaches the exact-vs-shifted breakpoint difference instead of a blanket bias against calls."""
    import numpy as np
    hard = np.zeros(len(Y), bool)
    if max_bp <= 0 or not len(Y):
        return hard
    order = np.lexsort((S[:, 2], S[:, 3], S[:, 1], S[:, 0]))      # by file, contig, kind, start
    s, y = S[order], Y[order]
    grp = np.concatenate([[True], np.any(s[1:, [0, 1, 3]] != s[:-1, [0, 1, 3]], axis=1)])
    gid = np.cumsum(grp)
    # a task has at most one candidate per start, so partners within max_bp bp are within max_bp rows
    for d in range(1, min(max_bp, len(y) - 1) + 1):
        same = (gid[d:] == gid[:-d]) & (s[d:, 2] - s[:-d, 2] <= max_bp)
        pair = same & ((y[d:] == 0) != (y[:-d] == 0))
        hard[order[d:][pair]] = True
        hard[order[:-d][pair]] = True
    return hard


class _Packed:
    """Example images held zlib-compressed in memory (level 3: ~40x smaller than uint8 arrays, ~4 KB each), so
    several million examples fit where ~2 million raw ones exhaust RAM. Indexing (int, index array, boolean mask
    or slice) decompresses those rows into a fresh uint8 array, in a thread pool (zlib releases the GIL)."""

    def __init__(self, blobs):
        self.blobs = blobs
        self.shape = (len(blobs), *SHAPE)
        self.dtype = "uint8"
        self._pool = None

    def __len__(self):
        return len(self.blobs)

    def _rows(self, ids):
        import zlib
        import numpy as np
        from concurrent.futures import ThreadPoolExecutor
        if self._pool is None:
            self._pool = ThreadPoolExecutor(8)
        out = np.empty((len(ids), *SHAPE), np.uint8)
        flat = out.reshape(len(ids), -1)
        chunks = [range(k, min(len(ids), k + 8)) for k in range(0, len(ids), 8)]

        def fill(ks):
            for k in ks:
                flat[k] = np.frombuffer(zlib.decompress(self.blobs[ids[k]]), np.uint8)
        list(self._pool.map(fill, chunks))
        return out

    def __getitem__(self, key):
        import numpy as np
        if isinstance(key, slice):
            return self._rows(list(range(*key.indices(len(self.blobs)))))
        ids = np.asarray(key)
        if ids.dtype == bool:
            ids = np.flatnonzero(ids)
        if ids.ndim == 0:
            return self._rows([int(ids)])[0]
        return self._rows([int(i) for i in ids])


def _load_labeled(examples, min_len, mm_path, sites=False, packed=False):
    """SV-sized labeled examples from tfrecord.gz files (see _paths) -> (uint8 memmap X, labels Y).
    Images go to a disk-backed memmap, so thousands of examples fit a small memory budget.
    ``mm_path`` None keeps them in RAM instead (no disk use; the memmap's doubling copy needs up to
    twice the final image size on disk, ~24 GB per 100k examples).
    ``sites`` True also returns S, an (n, 4) int64 array of _site rows (file, contig, start, kind).
    ``packed`` True returns X as a _Packed store (zlib in memory; ``mm_path`` is ignored)."""
    import numpy as np
    import tensorflow as tf
    S, chroms = [], {}
    if packed:
        import zlib
        from concurrent.futures import ThreadPoolExecutor
        size = int(np.prod(SHAPE))
        pool, futs, pend, Y, n = ThreadPoolExecutor(8), [], [], [], 0

        def squeeze(raws):
            return [zlib.compress(r, 3) for r in raws]
        for fi, src in enumerate(_paths(examples)):
            for rec in tf.data.TFRecordDataset([src], compression_type="GZIP"):
                ex = tf.train.Example()
                ex.ParseFromString(rec.numpy())
                v = _variant(ex)
                if not _sv_sized(v, min_len):
                    continue
                f = ex.features.feature
                raw = f["image/encoded"].bytes_list.value[0]
                if len(raw) != size:
                    raise ValueError(f"{src}: image of {len(raw)} bytes, expected {size} ({SHAPE})")
                pend.append(raw)
                Y.append(int(f["label"].int64_list.value[0]))
                if sites:
                    S.append(_site(v, fi, chroms))
                n += 1
                if len(pend) == 512:
                    futs.append(pool.submit(squeeze, pend))
                    pend = []
                    if len(futs) >= 64 and not futs[-64].done():   # bound the raw images waiting to compress
                        futs[-64].result()
        if pend:
            futs.append(pool.submit(squeeze, pend))
        blobs = []
        for fu in futs:
            blobs.extend(fu.result())
        pool.shutdown()
        X = _Packed(blobs)
        Y = np.array(Y, dtype=np.int64)
        return (X, Y, np.array(S, dtype=np.int64).reshape(-1, 4)) if sites else (X, Y)
    if mm_path is None:
        # Fixed-size uint8 blocks (each its own mmap-backed allocation), copied into the final array one
        # block at a time and freed as they go: peak memory ~ the final array plus one block (keeping the
        # raw bytes objects until the end doubled it, and the freed small chunks stayed in the heap).
        bs, blocks, Y, n = 4096, [], [], 0
        for fi, src in enumerate(_paths(examples)):
            for rec in tf.data.TFRecordDataset([src], compression_type="GZIP"):
                ex = tf.train.Example()
                ex.ParseFromString(rec.numpy())
                v = _variant(ex)
                if not _sv_sized(v, min_len):
                    continue
                f = ex.features.feature
                if n % bs == 0:
                    blocks.append(np.empty((bs, *SHAPE), np.uint8))
                blocks[-1][n % bs] = np.frombuffer(f["image/encoded"].bytes_list.value[0], np.uint8).reshape(SHAPE)
                Y.append(int(f["label"].int64_list.value[0]))
                if sites:
                    S.append(_site(v, fi, chroms))
                n += 1
        X = np.empty((n, *SHAPE), np.uint8)
        for k in range(len(blocks)):
            lo = k * bs
            X[lo:min(n, lo + bs)] = blocks[k][:min(n, lo + bs) - lo]
            blocks[k] = None
        Y = np.array(Y, dtype=np.int64)
        return (X, Y, np.array(S, dtype=np.int64).reshape(-1, 4)) if sites else (X, Y)
    n, Y, cap = 0, [], 256
    X = np.lib.format.open_memmap(mm_path + ".npy", mode="w+", dtype=np.uint8, shape=(cap, *SHAPE))
    for fi, src in enumerate(_paths(examples)):
        for rec in tf.data.TFRecordDataset([src], compression_type="GZIP"):
            ex = tf.train.Example()
            ex.ParseFromString(rec.numpy())
            v = _variant(ex)
            if not _sv_sized(v, min_len):
                continue
            if sites:
                S.append(_site(v, fi, chroms))
            f = ex.features.feature
            if n == cap:
                X.flush()
                del X
                cap *= 2
                old = np.load(mm_path + ".npy", mmap_mode="r")
                X2 = np.lib.format.open_memmap(mm_path + ".tmp.npy", mode="w+", dtype=np.uint8, shape=(cap, *SHAPE))
                X2[:n] = old[:n]
                X2.flush()
                del old, X2
                os.replace(mm_path + ".tmp.npy", mm_path + ".npy")
                X = np.load(mm_path + ".npy", mmap_mode="r+")
            X[n] = np.frombuffer(f["image/encoded"].bytes_list.value[0], np.uint8).reshape(SHAPE)
            Y.append(int(f["label"].int64_list.value[0]))
            n += 1
    X.flush()
    Y = np.array(Y, dtype=np.int64)
    return (X[:n], Y, np.array(S, dtype=np.int64).reshape(-1, 4)) if sites else (X[:n], Y)


def _projector(m, cap, anchor_npz):
    """tf.function projecting every weight to ||w - anchor|| <= cap * ||anchor|| (None when cap <= 0)."""
    import numpy as np
    import tensorflow as tf
    if cap <= 0:
        return None
    if anchor_npz:
        za = np.load(anchor_npz, allow_pickle=False)
        anchors = [tf.constant(za[_key(w)].astype(np.float32)) for w in m.weights]
    else:
        anchors = [tf.constant(w.numpy()) for w in m.weights]
    anorms = [float(np.linalg.norm(a.numpy().astype(np.float64))) for a in anchors]

    @tf.function
    def project():
        for w, a, an in zip(m.weights, anchors, anorms):
            if an == 0.0:
                w.assign(a)
            else:
                d = w - a
                w.assign(a + d * tf.minimum(1.0, cap * an / (tf.norm(d) + 1e-12)))
    return project


def _recal_bn(m, X, rng, n, b):
    """Recompute BatchNorm moving statistics for the current weights: ``n`` forward passes in training
    mode on random batches of ``X``, no weight updates (momentum 0.9 for the first fifth, then 0.99)."""
    import numpy as np
    import tensorflow as tf
    bn_cls = tf.keras.layers.BatchNormalization
    state = [(layer, layer.trainable, getattr(layer, "momentum", None)) for layer in m.layers]
    bns = [layer for layer in m.layers if isinstance(layer, bn_cls)]
    for layer in m.layers:
        layer.trainable = isinstance(layer, bn_cls)   # a non-trainable BN layer never updates its stats
    n1 = max(1, n // 5)
    for count, mom in ((n1, 0.9), (max(0, n - n1), 0.99)):
        for layer in bns:
            layer.momentum = mom
        f = tf.function(lambda x: m(x, training=True))
        for _ in range(count):
            idx = np.sort(rng.integers(0, len(X), b))
            f((np.asarray(X[idx]).astype(np.float32) - 128.0) / 128.0)
    for layer, tr, mom in state:
        layer.trainable = tr
        if mom is not None:
            layer.momentum = mom
    print(json.dumps({"bn_recal": {"batches": n, "batch": b, "bn_layers": len(bns)}}), flush=True)


def bnrecal(examples, in_npz, out_npz, batches="1000", batch="64", min_len="30", seed="0", val_examples="",
            max_rel="0", anchor_npz=""):
    """Recompute the BatchNorm moving statistics of ``in_npz`` on labeled examples (no weight updates),
    then project every tensor to ``max_rel`` of the anchor's norm if > 0; writes ``out_npz``. For models
    trained with bn=train, whose stored statistics lag their final weights."""
    import numpy as np
    import tensorflow as tf
    tf.random.set_seed(int(seed))
    X, Y = _load_labeled(examples, int(min_len), None)
    Xv, Yv = _load_labeled(val_examples, int(min_len), None)
    m = _model()
    _load_npz(m, in_npz)

    def ev(Xs, Ys):
        if not len(Ys):
            return None
        p = np.concatenate([m((np.asarray(Xs[i:i + 32]).astype(np.float32) - 128) / 128, training=False).numpy()
                            for i in range(0, len(Ys), 32)])
        acc = p.argmax(1) == Ys
        return {"acc": round(float(acc.mean()), 4),
                "acc_by_label": [round(float(acc[Ys == k].mean()), 4) if (Ys == k).any() else None for k in range(3)]}
    print(json.dumps({"examples": int(len(Y)), "val_before": ev(Xv, Yv)}), flush=True)
    _recal_bn(m, X, np.random.default_rng(int(seed)), int(batches), int(batch))
    project = _projector(m, float(max_rel), anchor_npz)
    if project is not None:
        project()
    print(json.dumps({"val_after": ev(Xv, Yv)}), flush=True)
    _save_npz(m, out_npz)


def finetune(examples, init_npz, out_npz, steps="200", lr="1e-4", batch="8", min_len="30", seed="0",
             train_from="mixed9", val_examples="", save_every="0", lr_schedule="const", warmup="0", in_ram="0",
             class_weights="", bn="frozen", optimizer="sgd", max_rel="0", anchor_npz="", recal_batches="1000",
             hard_bp="0", hard_frac="0", dropout="", ema="0", label_smoothing="0", weight_decay="0"):
    """Fine-tune DeepVariant on labeled examples (make_examples --mode training), keeping only
    SV-sized candidates (|len(REF)-len(ALT)| >= min_len). ``examples`` / ``val_examples`` are
    comma-separated lists of tfrecord.gz files; the validation set is never trained on and is what the
    reported loss/accuracy should be judged by (training-set accuracy only measures memorisation).
    SGD+momentum, small batches; layers up to ``train_from`` (an InceptionV3 block name, e.g. mixed9)
    stay frozen, BatchNorm statistics are never updated. Every weight -- trained or not -- is written
    out, so the result is always a full DeepVariant checkpoint.
    ``lr_schedule``: ``const`` (default) or ``cosine`` (decay from ``lr`` to 0 over the steps after
    warmup); ``warmup`` > 0 ramps the rate linearly from 0 to ``lr`` over that many steps.
    ``in_ram`` "1" keeps the examples in memory instead of a disk-backed memmap; "z" keeps them zlib-compressed
    in memory (_Packed: ~4 KB instead of ~155 KB each, rows decompressed per batch).
    ``class_weights``: "w0,w1,w2" per-label loss weights for 0/0, 0/1, 1/1 (e.g. "1,1,2" doubles the
    hom-alt examples' weight); empty = unweighted. Reported train/val losses stay unweighted.
    ``bn``: ``frozen`` (default: BatchNorm layers fixed, inference statistics) or ``train`` (BatchNorm
    layers in the trained range learn gamma/beta and update their moving statistics on this data) or
    ``beta`` (BatchNorm offsets learn, but the layers run in inference mode, so the moving statistics stay
    exactly the init's; the published epoch-1 king's tensors fit this recipe).
    ``optimizer``: ``sgd`` (momentum 0.9, default) or ``adam``.
    ``max_rel`` > 0 projects every tensor back to ||w - anchor|| <= max_rel * ||anchor|| (every 10 steps
    and before every save), keeping a bundle inside the validator's per-tensor delta cap; the anchor is
    ``anchor_npz`` (the stock base) or, if empty, the initial weights. Zero-norm anchor tensors stay fixed.
    With bn=train the BatchNorm moving statistics are recomputed for the final weights before saving
    (``recal_batches`` forward passes, see _recal_bn): the running averages lag weights that the
    projection keeps moving, and the validator scores in inference mode with the stored statistics.
    ``hard_bp`` > 0 marks hard pairs (_hard_pairs: a 0/0 candidate within ``hard_bp`` bp of a same-kind variant
    candidate, both sides marked) and ``hard_frac`` of every batch is drawn from them (the rest uniformly
    from all examples). Logs then add ``hard``: the 0/0 hard examples called as variants (``ref_called``)
    and the variant hard examples called with the right genotype (``var_acc``).
    Regularisation as in DeepVariant's own trainer (dv_config), all off by default:
    ``dropout``: rate of the model's Dropout layer before the classification head, applied in every training
    step. Empty keeps the old behaviour: the model's built-in 0.2 runs only with bn=train, because the model is
    called in training mode only then (with bn=frozen the frozen BatchNorm layers stay in inference mode even
    when the model runs in training mode, so dropout can be switched on there). Not with bn=beta.
    ``ema`` > 0: the saved weights are an exponential moving average of the trained weights (decay per step,
    e.g. 0.9999 ~ the last 10k steps); periodic logs show the raw weights, the final line both. With bn=train
    the BatchNorm statistics are recomputed for the averaged weights.
    ``label_smoothing``: training-loss label smoothing (DeepVariant uses 0.01); reported losses stay unsmoothed.
    ``weight_decay``: L2 penalty weight_decay * sum(w^2) over the trained kernels (conv and classification),
    the form of DeepVariant's own L2 regularizers (default model 4e-5)."""
    import numpy as np
    import tensorflow as tf
    tf.random.set_seed(int(seed))
    np.random.seed(int(seed))
    min_len = int(min_len)
    ram, packed = in_ram in ("1", "z"), in_ram == "z"
    hbp, hfrac = int(hard_bp), float(hard_frac)
    if not 0.0 <= hfrac < 1.0:
        raise SystemExit(f"hard_frac must be in [0, 1), got {hard_frac!r}")
    X, Y, S = _load_labeled(examples, min_len, None if ram else out_npz + ".images.u8", sites=True, packed=packed)
    if not len(Y):
        raise SystemExit("no SV-sized labeled examples")
    Xv, Yv, Sv = _load_labeled(val_examples, min_len, None if ram else out_npz + ".val.u8", sites=True, packed=packed)
    H, Hv = _hard_pairs(S, Y, hbp), _hard_pairs(Sv, Yv, hbp)
    hard_idx = np.flatnonzero(H)
    if hfrac > 0 and not len(hard_idx):
        raise SystemExit(f"hard_frac {hfrac} but no hard pairs within {hbp} bp")
    del S, Sv
    print(json.dumps({"examples": int(len(Y)), "labels": np.bincount(Y, minlength=3).tolist(),
                      "val_examples": int(len(Yv)), "val_labels": np.bincount(Yv, minlength=3).tolist(),
                      "epochs": round(int(steps) * int(batch) / len(Y), 1)}), flush=True)
    if hbp > 0:
        print(json.dumps({"hard_bp": hbp, "hard_frac": hfrac,
                          "hard": np.bincount(Y[H], minlength=3).tolist(), "val_hard": np.bincount(Yv[Hv], minlength=3).tolist(),
                          "hard_epochs": round(int(steps) * int(batch) * hfrac / max(1, len(hard_idx)), 1)}), flush=True)
    m = _model()
    _load_npz(m, init_npz)
    names = [layer.name for layer in m.layers]
    start = names.index(train_from) + 1 if train_from in names else 0
    if bn not in ("frozen", "train", "beta"):
        raise SystemExit(f"unknown bn mode {bn!r}")
    bn_train = bn == "train"   # "beta": BatchNorm offsets learn, inference-mode statistics stay the base's
    for i, layer in enumerate(m.layers):
        layer.trainable = i >= start and (bn != "frozen" or not isinstance(layer, tf.keras.layers.BatchNormalization))
    print(json.dumps({"train_from": train_from, "trainable_params": int(sum(int(tf.size(w)) for w in m.trainable_weights)),
                      "gpus": len(tf.config.list_physical_devices("GPU"))}), flush=True)
    if lr_schedule not in ("const", "cosine"):
        raise SystemExit(f"unknown lr_schedule {lr_schedule!r}")
    peak, n_steps, warm = float(lr), int(steps), int(warmup)

    def lr_at(i):
        if i < warm:
            return peak * (i + 1) / warm
        if lr_schedule == "cosine":
            return peak * 0.5 * (1.0 + math.cos(math.pi * (i - warm) / max(1, n_steps - warm)))
        return peak

    if optimizer == "adam":
        opt = tf.keras.optimizers.Adam(learning_rate=lr_at(0))
    elif optimizer == "sgd":
        opt = tf.keras.optimizers.SGD(learning_rate=lr_at(0), momentum=0.9)
    else:
        raise SystemExit(f"unknown optimizer {optimizer!r}")
    cap = float(max_rel)
    project = _projector(m, cap, anchor_npz)
    print(json.dumps({"bn": bn, "optimizer": optimizer, "max_rel": cap,
                      "anchor": "anchor_npz" if anchor_npz else "init"}), flush=True)
    loss_fn = tf.keras.losses.CategoricalCrossentropy()
    cw = [float(v) for v in class_weights.split(",")] if class_weights else [1.0, 1.0, 1.0]
    if len(cw) != 3 or min(cw) <= 0:
        raise SystemExit(f"class_weights wants three positive numbers, got {class_weights!r}")
    print(json.dumps({"class_weights": cw}), flush=True)
    cw_t = tf.constant(cw, tf.float32)
    drop = float(dropout) if str(dropout).strip() else None
    ema_d, smooth, wd = float(ema), float(label_smoothing), float(weight_decay)
    if drop is not None and not 0.0 <= drop < 1.0:
        raise SystemExit(f"dropout must be in [0, 1), got {dropout!r}")
    if drop is not None and bn == "beta":
        raise SystemExit("dropout needs bn=frozen or bn=train (bn=beta keeps BatchNorm in inference mode by "
                         "running the whole model in inference mode)")
    if not 0.0 <= ema_d < 1.0 or not 0.0 <= smooth < 1.0 or wd < 0:
        raise SystemExit(f"need 0 <= ema < 1, 0 <= label_smoothing < 1, weight_decay >= 0; got {ema}, "
                         f"{label_smoothing}, {weight_decay}")
    drops = [layer for layer in m.layers if isinstance(layer, tf.keras.layers.Dropout)]
    if drop is not None:
        for layer in drops:
            layer.rate = drop
    train_mode = bn_train or (drop is not None and bn == "frozen")
    train_loss_fn = tf.keras.losses.CategoricalCrossentropy(label_smoothing=smooth) if smooth else loss_fn
    decay_vars = [w for w in m.trainable_weights if _key(w).endswith("/kernel")]
    shadow = [tf.Variable(w.numpy(), trainable=False) for w in m.trainable_weights] if ema_d else []
    print(json.dumps({"dropout": drop if drop is not None else ("model 0.2, bn=train only"),
                      "dropout_layers": [layer.rate for layer in drops], "train_mode": train_mode, "ema": ema_d,
                      "label_smoothing": smooth, "weight_decay": wd, "decayed_kernels": len(decay_vars) if wd else 0}),
          flush=True)

    @tf.function
    def step(x, y):
        with tf.GradientTape() as t:
            p = m((tf.cast(x, tf.float32) - 128.0) / 128.0, training=train_mode)
            loss = train_loss_fn(y, p, sample_weight=tf.reduce_sum(y * cw_t, axis=1))
            total = loss + wd * tf.add_n([tf.reduce_sum(tf.square(w)) for w in decay_vars]) if wd else loss
        g = t.gradient(total, m.trainable_weights)
        opt.apply_gradients(zip(g, m.trainable_weights))
        for s, w in zip(shadow, m.trainable_weights):
            s.assign(ema_d * s + (1.0 - ema_d) * w)
        return loss

    def swap_ema():   # exchange the trained weights and their moving average
        for s, w in zip(shadow, m.trainable_weights):
            raw = w.numpy()
            w.assign(s)
            s.assign(raw)

    def evaluate(Xs, Ys, idx=None, hard=None):   # idx: sorted subset of rows (default all); hard: mask over them
        if idx is not None:
            p = np.concatenate([m((np.asarray(Xs[idx[i:i + 32]]).astype(np.float32) - 128) / 128,
                                  training=False).numpy() for i in range(0, len(idx), 32)])
            Ys = Ys[idx]
        else:
            p = np.concatenate([m((np.asarray(Xs[i:i + 32]).astype(np.float32) - 128) / 128,
                                  training=False).numpy() for i in range(0, len(Ys), 32)])
        loss = float(loss_fn(tf.one_hot(Ys, 3), p))
        acc = (p.argmax(1) == Ys)
        per_class = [round(float(acc[Ys == k].mean()), 4) if (Ys == k).any() else None for k in range(3)]
        out = {"loss": round(loss, 4), "acc": round(float(acc.mean()), 4), "acc_by_label": per_class}
        if hard is not None and hard.any():
            ref, var = hard & (Ys == 0), hard & (Ys != 0)
            out["hard"] = {"n": [int(ref.sum()), int(var.sum())],
                           "ref_called": round(float((p[ref].argmax(1) != 0).mean()), 4) if ref.any() else None,
                           "var_acc": round(float(acc[var].mean()), 4) if var.any() else None}
        return out

    tr_idx = np.sort(np.random.default_rng(int(seed) + 1).permutation(len(Y))[:512])  # fixed train probe
    # fixed probe of training hard pairs (up to 1024): progress on them, not generalisation
    hp_idx = np.sort(np.random.default_rng(int(seed) + 3).permutation(hard_idx)[:1024]) if len(hard_idx) else None

    def train_probe():
        r = evaluate(X, Y, tr_idx)
        if hp_idx is not None:
            r["hard"] = evaluate(X, Y, hp_idx, np.ones(len(hp_idx), bool))["hard"]
        return r

    def val_eval():
        return evaluate(Xv, Yv, hard=Hv if hbp > 0 else None)

    first = {"step": -1, "train": train_probe()}
    if len(Yv):
        first["val"] = val_eval()
    print(json.dumps(first), flush=True)
    rng = np.random.default_rng(int(seed))
    b = int(batch)
    every = max(1, int(steps) // 10)
    save_every = int(save_every)   # >0: also write out_npz with .step<N>.npz checkpoints
    for i in range(int(steps)):
        if hfrac > 0:
            nh = int(rng.binomial(b, hfrac))
            idx = np.sort(np.concatenate([rng.integers(0, len(Y), b - nh), hard_idx[rng.integers(0, len(hard_idx), nh)]]))
        else:
            idx = np.sort(rng.integers(0, len(Y), b))
        if lr_schedule != "const" or warm:
            opt.learning_rate.assign(lr_at(i))
        loss = step(np.asarray(X[idx]), tf.one_hot(Y[idx], 3))
        if project is not None and (i % 10 == 9 or i == int(steps) - 1):
            project()
        if i % every == 0 or i == int(steps) - 1:
            row = {"step": i, "lr": round(lr_at(i), 7), "batch_loss": round(float(loss), 4), "train": train_probe()}
            if len(Yv):
                row["val"] = val_eval()
            print(json.dumps(row), flush=True)
        if save_every and (i + 1) % save_every == 0 and i + 1 < int(steps):
            if shadow:
                swap_ema()   # checkpoints hold the averaged weights, like the final save
            if project is not None:
                project()
            _save_npz(m, out_npz[:-4] + f".step{i + 1}.npz")
            if shadow:
                swap_ema()
            print(json.dumps({"checkpoint": i + 1}), flush=True)
    if project is not None:
        project()
    if shadow:
        if len(Yv):
            print(json.dumps({"raw_weights": {"val": val_eval()}}), flush=True)
        swap_ema()
        if project is not None:
            project()
        print(json.dumps({"ema_weights": "swapped in"}), flush=True)
    if bn_train and int(recal_batches) > 0:
        _recal_bn(m, X, rng, int(recal_batches), b)
        if project is not None:
            project()
    # final training-set accuracy on at most 50k fixed rows (a full pass over >1M examples takes ~30 min)
    fin_idx = np.sort(np.random.default_rng(int(seed) + 2).permutation(len(Y))[:50000])
    final = {"train": evaluate(X, Y, tr_idx if bn_train else fin_idx, H[tr_idx if bn_train else fin_idx] if hbp > 0 else None)}
    if len(Yv):
        final["val"] = val_eval()
    print(json.dumps(final), flush=True)
    _save_npz(m, out_npz)
    del X, Xv
    for path in (out_npz + ".images.u8.npy", out_npz + ".val.u8.npy"):
        if os.path.exists(path):
            os.remove(path)


def cvo2vcf(cvo, fai, out_vcf, qual_filter="1.0"):
    """Protocol v4 postprocess: one VCF record per call_variants output, genotype = argmax of the
    model's probabilities. Unlike postprocess_variants it never overrides the model: no AD=0
    uncall (DeepVariant assigns no reads to some imported SV alleles, e.g. long insertions, and
    would force ./. whatever the weights say) and no overlap resolution (candidates are biallelic,
    one per start). QUAL = -10 log10 P(0/0); FILTER RefCall (0/0) / LowQual (QUAL < qual_filter) /
    PASS, as in DeepVariant. Writes plain VCF sorted in .fai contig order."""
    import math
    import tensorflow as tf
    from deepvariant.protos import deepvariant_pb2
    contigs = [line.split("\t")[:2] for line in open(fai) if line.strip()]
    order = {c: i for i, (c, _) in enumerate(contigs)}
    rows = []
    for rec in tf.data.TFRecordDataset(cvo.split(","), compression_type="GZIP"):
        o = deepvariant_pb2.CallVariantsOutput()
        o.ParseFromString(rec.numpy())
        v, p = o.variant, list(o.genotype_probabilities)
        if len(v.alternate_bases) != 1 or len(p) != 3:
            continue                              # v4 candidates are biallelic
        k = max(range(3), key=lambda i: p[i])
        gt = ("0/0", "0/1", "1/1")[k]
        q = min(99.0, -10 * math.log10(max(p[0], 1e-10)))
        gq = int(min(99, round(-10 * math.log10(max(1 - p[k], 1e-10)))))
        flt = "RefCall" if k == 0 else ("LowQual" if q < float(qual_filter) else "PASS")
        rows.append((order[v.reference_name], v.start, v.reference_name, v.reference_bases,
                     v.alternate_bases[0], f"{q:.1f}", flt, v.end, gt, gq))
    rows.sort(key=lambda r: (r[0], r[1], r[4]))
    with open(out_vcf, "w") as fh:
        fh.write("##fileformat=VCFv4.2\n")
        fh.write('##FILTER=<ID=PASS,Description="All filters passed">\n')
        fh.write('##FILTER=<ID=RefCall,Description="Genotyping model thinks this site is reference">\n')
        fh.write('##FILTER=<ID=LowQual,Description="Confidence in this variant being real is below calling threshold">\n')
        fh.write('##INFO=<ID=END,Number=1,Type=Integer,Description="End position (0-based exclusive)">\n')
        fh.write('##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n')
        fh.write('##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Conditional genotype quality">\n')
        for c, n in contigs:
            fh.write(f"##contig=<ID={c},length={n}>\n")
        fh.write("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSAMPLE\n")
        for _, s, c, ref, alt, q, flt, e, gt, gq in rows:
            fh.write(f"{c}\t{s + 1}\t.\t{ref}\t{alt}\t{q}\t{flt}\tEND={e}\tGT:GQ\t{gt}:{gq}\n")
    print(json.dumps({"cvo2vcf": len(rows)}))


if __name__ == "__main__":
    cmd, args = sys.argv[1], sys.argv[2:]
    {"export-base": export_base, "npz2ckpt": npz2ckpt, "filter": filter_examples,
     "finetune": finetune, "bnrecal": bnrecal, "cvo2vcf": cvo2vcf}[cmd](*args)
