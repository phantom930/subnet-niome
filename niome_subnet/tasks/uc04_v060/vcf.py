"""Accepting call files written by containers, and header-only VCFs (plan R1).

A `<P>.vcf.gz` that a container wrote (postprocess_variants, the long-read merge) is untrusted. The host
does not re-encode it: `accept_vcf` checks what the host relies on, then copies it into `calls/<model>/`:
- it is opened without following a symlink (and without blocking on a FIFO) and must be a regular file
  with one link, so a container cannot make the host read or copy any other file;
- it is at most `max_bytes` and ends in the BGZF EOF block (a complete bgzip file, not a truncated one);
- its header (decompressed up to the `#CHROM` line, at most 16 MiB) names exactly one sample: the patient.
Everything after the header is left to the scorer, which runs in its own sandbox.

A miner's patient that fails twice scores as "no calls": `write_header_only_vcf` writes a VCF 4.2 with a
header and no records. Plain gzip is enough: evaluate reads calls with `gzip.open` and bcftools reads a
gzip file sequentially.
"""

from __future__ import annotations

import gzip
import io
import os
import shutil
import stat
import zlib
from pathlib import Path
from typing import BinaryIO

BGZF_EOF = bytes.fromhex("1f8b08040000000000ff0600424302001b0003000000000000000000")
MAX_HEADER_BYTES = 16 << 20
CHROM_COLUMNS = ["#CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO", "FORMAT"]


def accept_vcf(src: Path, dst: Path, sample: str, *, max_bytes: int = 1 << 30) -> None:
    """Copy `src` to `dst` (atomically) if it passes the checks of the module docstring; ValueError if not."""
    try:
        fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        raise ValueError(f"{src}: cannot open: {e.strerror}") from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError(f"{src}: not a regular file with exactly one link")
        if st.st_size > max_bytes:
            raise ValueError(f"{src}: {st.st_size} bytes, more than {max_bytes}")
        if st.st_size < len(BGZF_EOF) or os.pread(fd, len(BGZF_EOF), st.st_size - len(BGZF_EOF)) != BGZF_EOF:
            raise ValueError(f"{src}: does not end in the BGZF EOF block (truncated or not bgzip)")
        try:
            chrom = _chrom_line(f)
        except (OSError, EOFError, zlib.error) as e:
            raise ValueError(f"{src}: corrupt gzip data: {e}") from None
        if chrom is None:
            raise ValueError(f"{src}: no #CHROM line within the first {MAX_HEADER_BYTES} header bytes")
        if chrom.split(b"\t")[9:] != [sample.encode()]:
            raise ValueError(f"{src}: the header must name exactly one sample, {sample!r}")
        f.seek(0)
        _write(dst, f)


def write_header_only_vcf(dst: Path, sample: str, fai: Path) -> None:
    """Write `dst` (atomically): a gzip VCF 4.2 header, one `##contig` per `.fai` line, and no records."""
    contigs = [line.split("\t")[:2] for line in fai.read_text().splitlines()]
    lines = ["##fileformat=VCFv4.2",
             '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
             *(f"##contig=<ID={name},length={length}>" for name, length in contigs),
             "\t".join([*CHROM_COLUMNS, sample])]
    _write(dst, io.BytesIO(gzip.compress(("\n".join(lines) + "\n").encode(), mtime=0)))


def _chrom_line(f: BinaryIO) -> bytes | None:
    """The `#CHROM` line (without its newline) after the `##` lines, or None if it does not end within
    MAX_HEADER_BYTES of decompressed data."""
    budget = MAX_HEADER_BYTES
    with gzip.GzipFile(fileobj=f) as gz:  # closing it leaves `f` open
        line = gz.readline(budget)
        while line.startswith(b"##"):
            budget -= len(line)
            line = gz.readline(budget)  # b"" once the budget is spent
    if line.startswith(b"#CHROM\t") and line.endswith(b"\n"):
        return line[:-1]
    return None


def _write(dst: Path, src: BinaryIO) -> None:
    """Copy `src` to `dst` through a temp file in the same directory, so `dst` is either complete or absent."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    with open(tmp, "wb") as out:
        shutil.copyfileobj(src, out)
    os.replace(tmp, dst)
