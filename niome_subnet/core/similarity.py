"""Weight fingerprints, salted sketches and distances for the duplicate gates (plan §G.7).

Dump (written by `dv_tools.py dump` inside the sandbox, so untrusted): `tensors.json` =
`{"version": 1, "tensors": [{"name", "shape", "offset"}, ...]}` in model order, `offset` = byte offset
into `tensors.bin` (little-endian float32, contiguous). `read_dump` checks both files and reads the
values into one `array("f")`. NaN and inf are caught by `tensor_norms`: they make a tensor's norm
non-finite.

Distance between two models a and b in the same layout, over their tensors t:
    D = sqrt(sum_t |a_t - b_t|^2) / sqrt(sum_t (|a_t|^2 + |b_t|^2) / 2)
`exact_distance` sums over every coordinate. A sketch keeps each tensor's exact norm and its values
at k coordinates i_j = HMAC-SHA256(salt, f"{name}|{j}")[:8] mod size, j < k, drawn with replacement
(every coordinate when size <= k). `distance` estimates |a_t - b_t|^2 as (size_t / n_t) times the sum
over the n_t samples: unbiased, and exact for small tensors. The salt is the owner's secret, so a
miner cannot aim a change at the sampled coordinates. A tensor counts by its share of the model's
squared norm, so doubling one bias stays a near-copy. The denominator comes from the norms, so both
distances stop early and return inf as soon as the running numerator puts D above `cutoff`.

Pure Python: the inner loops are C-level `math.dist` / `math.hypot` over `array("f")` slices. Measured
here on InceptionV3-sized data (378 tensors, 21.8M values): `read_dump` 0.15 s, `tensor_norms` 0.6 s,
`make_sketch` 0.3 s plus norms (0.02 s once the coordinates are cached), `exact_distance` 1.6-2 s with
norms given (35 ms for a far pair under a cutoff), `distance` of two sketches (~150k samples) 6 ms.

Sketch file (`.sk`, owner-written): one JSON line {"v": 2, "salt_id", "k", "tensors": [[name, size,
norm, n], ...]}, then the samples as little-endian float32.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import stat
import sys
from array import array
from dataclasses import dataclass
from functools import lru_cache
from itertools import accumulate
from pathlib import Path
from typing import BinaryIO, Iterable, Iterator, Sequence

SKETCH_K = 1024
SKETCH_VERSION = 2
DUMP_JSON = "tensors.json"
DUMP_BIN = "tensors.bin"
MAX_DUMP_JSON_BYTES = 4 << 20

Layout = list[tuple[str, tuple[int, ...]]]


class DumpError(Exception):
    code = "DUMP_INVALID"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


@dataclass
class Dump:
    layout: Layout
    values: array  # array("f") with every value, in layout order

    def tensors(self) -> Iterator[tuple[str, int, int]]:
        """(name, start, size) of every tensor's range in `values`."""
        start = 0
        for name, shape in self.layout:
            size = math.prod(shape)
            yield name, start, size
            start += size


@dataclass
class Sketch:
    salt_id: str  # sha256(salt).hexdigest()[:16]
    names: list[str]
    sizes: list[int]
    norms: list[float]  # exact L2 norm of every tensor
    values: array  # array("f"): the samples of every tensor, concatenated in order
    offsets: list[int]  # tensor t's samples are values[offsets[t]:offsets[t + 1]]
    k: int = SKETCH_K


# ----------------------------------------------------------------------------- dumps
def _open_regular(path: Path) -> BinaryIO:
    """Open an untrusted file: not a symlink (O_NOFOLLOW), a regular file (O_NONBLOCK: a FIFO cannot hang)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        raise DumpError(f"cannot open {path.name}: {e.strerror}") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise DumpError(f"{path.name} is not a regular file")
    return os.fdopen(fd, "rb")


def _parse_layout(raw: bytes, nbytes: int) -> Layout:
    """The layout `tensors.json` describes: offsets contiguous from 0, exactly `nbytes` of float32 values."""
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError):
        raise DumpError(f"{DUMP_JSON} is not valid JSON") from None
    if not isinstance(doc, dict) or doc.get("version") != 1 or not isinstance(doc.get("tensors"), list):
        raise DumpError(f'{DUMP_JSON} must be {{"version": 1, "tensors": [...]}}')
    layout: Layout = []
    total = 0
    for t in doc["tensors"]:
        if not (isinstance(t, dict) and isinstance(t.get("name"), str) and isinstance(t.get("shape"), list)):
            raise DumpError(f"{DUMP_JSON}: every tensor needs a string name and a list shape")
        name, shape = t["name"], t["shape"]
        if type(t.get("offset")) is not int or t["offset"] != 4 * total:
            raise DumpError(f"{DUMP_JSON}: tensor {name[:64]!r} does not start at byte {4 * total}")
        size = 1
        for dim in shape:
            if type(dim) is not int or dim < 0:
                raise DumpError(f"{DUMP_JSON}: tensor {name[:64]!r} has a bad shape")
            size *= dim
            if 4 * (total + size) > nbytes:  # also stops a hostile product of dims early
                raise DumpError(f"{DUMP_JSON} describes more values than {DUMP_BIN} holds")
        total += size
        layout.append((name, tuple(shape)))
    if 4 * total != nbytes:
        raise DumpError(f"{DUMP_BIN} has {nbytes} bytes, {DUMP_JSON} describes {4 * total}")
    return layout


def read_dump(dir: Path, *, layout: Layout | None = None) -> Dump:
    """Read and check an untrusted dump; `layout` (names and shapes) must match when given. Raises DumpError."""
    with _open_regular(dir / DUMP_JSON) as f:
        raw = f.read(MAX_DUMP_JSON_BYTES + 1)
    if len(raw) > MAX_DUMP_JSON_BYTES:
        raise DumpError(f"{DUMP_JSON} is larger than {MAX_DUMP_JSON_BYTES} bytes")
    with _open_regular(dir / DUMP_BIN) as f:
        nbytes = os.fstat(f.fileno()).st_size
        found = _parse_layout(raw, nbytes)
        if layout is not None and found != layout:
            raise DumpError("the dump's tensor names and shapes differ from the model's")
        values = array("f", [0.0]) * (nbytes // 4)
        if f.readinto(values) != nbytes:
            raise DumpError(f"{DUMP_BIN} changed while it was read")
    if sys.byteorder == "big":
        values.byteswap()
    return Dump(found, values)


def dump_from_values(tensors: list[tuple[str, tuple[int, ...], Sequence[float]]]) -> Dump:
    """A dump built in memory (tests and the mock adapter); values are rounded to float32."""
    values = array("f")
    for name, shape, vals in tensors:
        if len(vals) != math.prod(shape):
            raise ValueError(f"tensor {name!r}: {len(vals)} values for shape {tuple(shape)}")
        values.extend(vals)
    return Dump([(name, tuple(shape)) for name, shape, _ in tensors], values)


def _le_bytes(values: array) -> memoryview:
    """The float32 values as little-endian bytes (a view without a copy on little-endian hosts)."""
    if sys.byteorder == "big":
        values = array("f", values)
        values.byteswap()
    return memoryview(values).cast("B")


def write_dump(dir: Path, dump: Dump) -> None:
    """Write `dump` in the format `dv_tools.py dump` writes (tests and tools)."""
    dir.mkdir(parents=True, exist_ok=True)
    entries = [{"name": name, "shape": list(shape), "offset": 4 * start}
               for (name, shape), (_, start, _) in zip(dump.layout, dump.tensors())]
    (dir / DUMP_JSON).write_text(json.dumps({"version": 1, "tensors": entries}))
    (dir / DUMP_BIN).write_bytes(_le_bytes(dump.values))


def fingerprint(d: Dump) -> str:
    """sha256 over every tensor in order: u64 length ‖ JSON [name, shape] ‖ its little-endian float32 bytes."""
    h = hashlib.sha256()
    raw = _le_bytes(d.values)
    for (name, shape), (_, start, size) in zip(d.layout, d.tensors()):
        head = json.dumps([name, shape]).encode()
        h.update(len(head).to_bytes(8, "little") + head)
        h.update(raw[4 * start:4 * (start + size)])
    return h.hexdigest()


def tensor_norms(d: Dump) -> list[float]:
    """The L2 norm of every tensor. DumpError if one is not finite (the tensor holds a NaN or an inf)."""
    view = memoryview(d.values)
    norms = []
    for name, start, size in d.tensors():
        norm = math.hypot(*view[start:start + size])
        if not math.isfinite(norm):
            raise DumpError(f"tensor {name[:64]!r} has a NaN or infinite value")
        norms.append(norm)
    return norms


# ----------------------------------------------------------------------------- sketches and distances
@lru_cache(maxsize=None)
def _coordinates(salt: bytes, name: str, size: int, k: int) -> tuple[int, ...]:
    """k coordinates in [0, size), with replacement: HMAC-SHA256(salt, f"{name}|{j}")[:8] mod size."""
    return tuple(int.from_bytes(hmac.digest(salt, f"{name}|{j}".encode(), "sha256")[:8], "big") % size
                 for j in range(k))


def make_sketch(d: Dump, salt: bytes, *, norms: list[float] | None = None, k: int = SKETCH_K) -> Sketch:
    """Every tensor's exact norm and its values at up to k salted coordinates (module docstring)."""
    if norms is None:
        norms = tensor_norms(d)
    view = memoryview(d.values)
    values = array("f")
    names, sizes, offsets = [], [], [0]
    for name, start, size in d.tensors():
        t = view[start:start + size]
        values.extend(t if size <= k else [t[i] for i in _coordinates(salt, name, size, k)])
        names.append(name)
        sizes.append(size)
        offsets.append(len(values))
    return Sketch(salt_id=hashlib.sha256(salt).hexdigest()[:16], names=names, sizes=sizes, norms=norms,
                  values=values, offsets=offsets, k=k)


def _relative(sq_diffs: Iterable[float], norms_a: list[float], norms_b: list[float], cutoff: float) -> float:
    """sqrt(sum(sq_diffs)) / sqrt(sum_t (na_t^2 + nb_t^2) / 2), or inf once the running sum passes cutoff."""
    den = math.fsum(x * x + y * y for x, y in zip(norms_a, norms_b)) / 2
    if den == 0:  # both models are all zeros
        return 0.0
    limit = cutoff * cutoff * den
    num = 0.0
    for x in sq_diffs:  # lazy: the remaining tensors are never computed after an early exit
        num += x
        if num > limit:
            return math.inf
    return math.sqrt(num / den)


def distance(a: Sketch, b: Sketch, *, cutoff: float = math.inf) -> float:
    """D estimated from two sketches; inf if they differ in salt, k, names or sizes, or once D > cutoff."""
    if a.salt_id != b.salt_id or a.k != b.k or a.sizes != b.sizes or a.names != b.names:
        return math.inf
    va, vb = memoryview(a.values), memoryview(b.values)
    sq = (size / (hi - lo) * math.dist(va[lo:hi], vb[lo:hi]) ** 2
          for size, lo, hi in zip(a.sizes, a.offsets, a.offsets[1:]) if hi > lo)
    return _relative(sq, a.norms, b.norms, cutoff)


def exact_distance(a: Dump, b: Dump, *, norms_a: list[float] | None = None, norms_b: list[float] | None = None,
                   cutoff: float = math.inf) -> float:
    """D over every coordinate; inf if the layouts differ or once D > cutoff. Missing norms are computed."""
    if a.layout != b.layout:
        return math.inf
    if norms_a is None:
        norms_a = tensor_norms(a)
    if norms_b is None:
        norms_b = tensor_norms(b)
    va, vb = memoryview(a.values), memoryview(b.values)
    sq = (math.dist(va[start:start + size], vb[start:start + size]) ** 2 for _, start, size in a.tensors())
    return _relative(sq, norms_a, norms_b, cutoff)


# ----------------------------------------------------------------------------- sketch files
def save_sketch(s: Sketch, path: Path) -> None:
    """Write `s` as a `.sk` file (module docstring): a temp file in the same directory, then os.replace."""
    counts = [hi - lo for lo, hi in zip(s.offsets, s.offsets[1:])]
    head = {"v": SKETCH_VERSION, "salt_id": s.salt_id, "k": s.k,
            "tensors": [list(t) for t in zip(s.names, s.sizes, s.norms, counts)]}
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(json.dumps(head).encode() + b"\n")
        f.write(_le_bytes(s.values))
    os.replace(tmp, path)


def load_sketch(path: Path) -> Sketch:
    """Read a `.sk` file written by `save_sketch`. ValueError on a wrong version, sample counts or length."""
    data = path.read_bytes()
    end = data.index(b"\n")
    head = json.loads(data[:end])
    k, tensors = head["k"], head["tensors"]
    if head["v"] != SKETCH_VERSION or any(n != min(k, size) for _, size, _, n in tensors):
        raise ValueError(f"{path.name} is not a v{SKETCH_VERSION} sketch with k={k}")
    offsets = list(accumulate((n for *_, n in tensors), initial=0))
    body = memoryview(data)[end + 1:]
    if len(body) != 4 * offsets[-1]:
        raise ValueError(f"{path.name} has {len(body)} value bytes, expected {4 * offsets[-1]}")
    values = array("f")
    values.frombytes(body)
    if sys.byteorder == "big":
        values.byteswap()
    return Sketch(salt_id=head["salt_id"], names=[t[0] for t in tensors], sizes=[t[1] for t in tensors],
                  norms=[t[2] for t in tensors], values=values, offsets=offsets, k=k)
