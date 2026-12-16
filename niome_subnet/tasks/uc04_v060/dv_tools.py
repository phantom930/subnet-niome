#!/usr/bin/env python3
"""DeepVariant 1.6.1 weights tool. Runs inside google/deepvariant:1.6.1 (python3.8, TensorFlow 2.11, numpy),
mounted read-only; it imports nothing from niome_subnet.

  dump         TYPE PREFIX|stock OUT      -> OUT/tensors.bin, then OUT/tensors.json
  export-stock TYPE OUT                   -> OUT/model.ckpt.index, OUT/model.ckpt.data-00000-of-00001
  perturb      TYPE PREFIX REL SEED OUT   -> the same two files as export-stock

TYPE is WGS or ONT_R104. PREFIX is a TF checkpoint prefix (`PREFIX.index` + `PREFIX.data-00000-of-00001`);
`stock` is the image's own model of that type.

The model is DeepVariant's own `keras_modeling.inceptionv3`, executed from the image's call_variants.zip,
and weights are loaded with `model.load_weights`, as call_variants loads a checkpoint. Loading is strict:
every variable is first filled with NaN, then every model object must be matched by the checkpoint and
every value must be finite, so weights call_variants would only load in part are refused. A dump is every
variable in model order as little-endian float32 (`tensors.bin`) plus its name, shape and byte offset
(`tensors.json`, written last: its presence means the dump is complete). perturb adds seeded Gaussian
noise of relative size REL to every variable (multiplicative for batch-norm moving variances).

Exit codes: 0 ok, 2 usage, 3 invalid weights, 1 anything else. On 0 and 3 the last stdout line is one JSON
object; on 3 it is {"ok": false, "code": "INVALID_WEIGHTS", "error": "..."}.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import sys
import time
import types
import zipfile

ZIP = "/opt/deepvariant/bin/call_variants.zip"
ZIP_PKG = "runfiles/com_google_deepvariant/deepvariant/"
SHAPES = {"WGS": (100, 221, 7), "ONT_R104": (100, 199, 9)}  # example shape (the model's input) per type
STOCK = {"WGS": "/opt/models/wgs", "ONT_R104": "/opt/models/ont_r104"}  # SavedModel dirs in the image
N_VARIABLES = 378
ARGC = {"dump": 4, "export-stock": 3, "perturb": 6}  # len(argv) with the command and TYPE


class InvalidWeights(Exception):
    pass


def keras_modeling() -> types.ModuleType:
    """DeepVariant's keras_modeling.py and dv_constants.py, executed from call_variants.zip as package
    `deepvariant`. dv_utils is an empty stub: inceptionv3() never uses it, and the real one needs the
    bazel runfiles tree."""
    zf = zipfile.ZipFile(ZIP)
    pkg = types.ModuleType("deepvariant")
    pkg.__path__ = []
    sys.modules["deepvariant"] = pkg
    for name in ("dv_constants", "dv_utils", "keras_modeling"):  # keras_modeling imports the other two
        mod = types.ModuleType("deepvariant." + name)
        mod.__file__ = ZIP + "/" + ZIP_PKG + name + ".py"
        sys.modules[mod.__name__] = mod
        setattr(pkg, name, mod)
        if name != "dv_utils":
            exec(compile(zf.read(ZIP_PKG + name + ".py"), mod.__file__, "exec"), mod.__dict__)
    return pkg.keras_modeling


def build(model_type: str):
    """The model exactly as call_variants builds it, with uninitialised (random) weights."""
    km = keras_modeling()
    with contextlib.redirect_stdout(sys.stderr):  # inceptionv3() prints model.summary()
        model = km.inceptionv3(SHAPES[model_type], init_backbone_with_imagenet=False)
    if len(model.weights) != N_VARIABLES:
        raise RuntimeError("model has %d variables, expected %d" % (len(model.weights), N_VARIABLES))
    return model


def name_of(v) -> str:
    return v.name[:-2] if v.name.endswith(":0") else v.name


def check_prefix(prefix: str) -> None:
    """Only the checkpoint-prefix form: nothing at PREFIX itself (a SavedModel dir there would make
    call_variants run its graph), regular .index and .data files, an object-based checkpoint."""
    import tensorflow as tf
    for path in (prefix + ".index", prefix + ".data-00000-of-00001"):
        if not os.path.isfile(path) or os.path.islink(path):
            raise InvalidWeights(path + " missing or not a regular file")
    if os.path.lexists(prefix):
        raise InvalidWeights(prefix + " exists itself (only the prefix form is allowed)")
    try:
        keys = tf.train.load_checkpoint(prefix).get_variable_to_shape_map()
    except Exception as e:
        raise InvalidWeights("unreadable checkpoint: %s" % e)
    if "_CHECKPOINTABLE_OBJECT_GRAPH" not in keys:
        raise InvalidWeights("not an object-based (Keras TF-format) checkpoint")


def load(model, src: str) -> None:
    """call_variants' own `model.load_weights(src)`, made strict (module docstring). `src` is a checked
    prefix or a stock SavedModel dir (Keras then reads `<dir>/variables/variables`)."""
    import numpy as np
    import tensorflow as tf
    for v in model.weights:
        v.assign(tf.fill(tf.shape(v), float("nan")))
    try:
        status = model.load_weights(src)
        status.assert_existing_objects_matched()
        status.expect_partial()  # extra objects (optimizer slots, counters) are fine
    except Exception as e:
        raise InvalidWeights("load_weights: %s: %s" % (type(e).__name__, " ".join(str(e).split())[:400]))
    for v in model.weights:
        if not np.isfinite(v.numpy()).all():
            raise InvalidWeights("variable %s not loaded or non-finite" % name_of(v))


def dump(variables: list, out: str) -> dict:
    import numpy as np
    entries, offset = [], 0
    with open(os.path.join(out, "tensors.bin"), "xb") as fh:
        for v in variables:
            data = np.ascontiguousarray(v.numpy(), dtype="<f4").tobytes()
            fh.write(data)
            entries.append({"name": name_of(v), "shape": [int(d) for d in v.shape], "offset": offset})
            offset += len(data)
    doc = json.dumps({"version": 1, "tensors": entries}, separators=(",", ":"), sort_keys=True)
    with open(os.path.join(out, "tensors.json"), "x") as fh:  # written last: the dump is complete
        fh.write(doc)
    return {"tensors": len(entries), "bytes": offset}


def save(model, out: str) -> dict:
    """Write OUT/model.ckpt.index and OUT/model.ckpt.data-00000-of-00001 (TF format)."""
    model.save_weights(os.path.join(out, "model.ckpt"))
    os.remove(os.path.join(out, "checkpoint"))  # save_weights' bookkeeping file, not part of the prefix
    return {"files": sorted(os.listdir(out))}


def perturb(variables: list, rel: float, seed: int) -> dict:
    """Seeded noise of relative size `rel` (in model order); returns the achieved relative L2 change."""
    import numpy as np
    rng = np.random.Generator(np.random.PCG64(seed))
    num = den = 0.0
    for v in variables:
        x = v.numpy().astype(np.float64)
        noise = rng.standard_normal(x.shape)  # always drawn, so each variable's noise depends only on the seed
        if name_of(v).endswith("/moving_variance"):
            new = x * np.exp(noise * rel)  # stays positive
        else:
            new = x + noise * (rel * math.sqrt(float(np.mean(np.square(x)))))
        new = new.astype(np.float32)
        num += float(np.sum(np.square(new.astype(np.float64) - x)))
        den += float(np.sum(np.square(x)))
        v.assign(new)
    return {"relative_l2": math.sqrt(num / den)}


def main(argv: list[str]) -> int:
    t0 = time.monotonic()
    if not argv or ARGC.get(argv[0]) != len(argv) or argv[1] not in SHAPES:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, model_type, *args = argv
    os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")  # before TensorFlow is first imported
    import tensorflow  # noqa: F401  (imported here to time it)
    t_tf = time.monotonic()
    model = build(model_type)
    t_build = time.monotonic()
    if cmd == "dump":
        src, out = args
        if src == "stock":
            src = STOCK[model_type]
        else:
            check_prefix(src)
        load(model, src)
        result = dump(model.weights, out)
    elif cmd == "export-stock":
        (out,) = args
        load(model, STOCK[model_type])
        result = save(model, out)
    else:
        src, rel, seed, out = args
        check_prefix(src)
        load(model, src)
        result = perturb(model.weights, float(rel), int(seed))
        result.update(save(model, out))
    result.update({"ok": True, "cmd": cmd, "model_type": model_type,
                   "t_import_tf": round(t_tf - t0, 2), "t_build": round(t_build - t_tf, 2),
                   "t_total": round(time.monotonic() - t0, 2)})
    print(json.dumps(result, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except InvalidWeights as e:
        print(json.dumps({"ok": False, "code": "INVALID_WEIGHTS", "error": str(e)}), flush=True)
        sys.exit(3)
