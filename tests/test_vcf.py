"""uc04 call files: accepting container-written VCFs (refusals that matter), header-only VCFs."""

from __future__ import annotations

import gzip
import os

import pytest

from niome_subnet.tasks.uc04_v060 import vcf
from niome_subnet.tasks.uc04_v060.vcf import BGZF_EOF, accept_vcf, write_header_only_vcf

HEADER = ("##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
          "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{samples}\n")
RECORD = "chr1\t10\t.\tA\tG\t30\tPASS\t.\tGT\t0/1\n"


def _vcf(path, samples="P1", *, eof=True, header=HEADER):
    """A gzip VCF like bgzip writes one, as far as the checks go: gzip members, then the BGZF EOF block."""
    data = gzip.compress(header.format(samples=samples).encode()) + gzip.compress(RECORD.encode())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data + (BGZF_EOF if eof else b""))
    return path


def test_accept_ok(tmp_path):
    src = _vcf(tmp_path / "out" / "P1.vcf.gz")
    dst = tmp_path / "calls" / "m" / "P1.vcf.gz"
    accept_vcf(src, dst, "P1")
    assert dst.read_bytes() == src.read_bytes()
    with gzip.open(dst, "rt") as f:
        assert f.read().endswith(RECORD)
    assert sorted(p.name for p in dst.parent.iterdir()) == ["P1.vcf.gz"]  # no temp file left


def _refused(src, dst, why, sample="P1", **kw):
    with pytest.raises(ValueError, match=why):
        accept_vcf(src, dst, sample, **kw)
    assert not dst.exists()


def test_symlink_refused(tmp_path):
    real = _vcf(tmp_path / "real.vcf.gz")
    (tmp_path / "P1.vcf.gz").symlink_to(real)
    _refused(tmp_path / "P1.vcf.gz", tmp_path / "dst.vcf.gz", "cannot open")


def test_hardlink_refused(tmp_path):
    real = _vcf(tmp_path / "real.vcf.gz")
    os.link(real, tmp_path / "P1.vcf.gz")
    _refused(tmp_path / "P1.vcf.gz", tmp_path / "dst.vcf.gz", "one link")


def test_fifo_and_missing_refused_without_blocking(tmp_path):
    os.mkfifo(tmp_path / "P1.vcf.gz")
    _refused(tmp_path / "P1.vcf.gz", tmp_path / "dst.vcf.gz", "regular file")
    _refused(tmp_path / "P2.vcf.gz", tmp_path / "dst.vcf.gz", "cannot open")


def test_missing_bgzf_eof_refused(tmp_path):
    _refused(_vcf(tmp_path / "P1.vcf.gz", eof=False), tmp_path / "dst.vcf.gz", "BGZF EOF")
    (tmp_path / "tiny.vcf.gz").write_bytes(b"x")
    _refused(tmp_path / "tiny.vcf.gz", tmp_path / "dst.vcf.gz", "BGZF EOF")


def test_too_large_refused(tmp_path):
    src = _vcf(tmp_path / "P1.vcf.gz")
    _refused(src, tmp_path / "dst.vcf.gz", "more than", max_bytes=src.stat().st_size - 1)


@pytest.mark.parametrize("samples", ["P2", "P1\tP2", "", "P1x"])
def test_wrong_sample_refused(tmp_path, samples):
    _refused(_vcf(tmp_path / "P1.vcf.gz", samples), tmp_path / "dst.vcf.gz", "exactly one sample")


def test_bad_header_refused(tmp_path, monkeypatch):
    no_chrom = "##fileformat=VCFv4.2\n" + RECORD
    _refused(_vcf(tmp_path / "a.vcf.gz", header=no_chrom), tmp_path / "dst.vcf.gz", "no #CHROM")
    (tmp_path / "b.vcf.gz").write_bytes(b"not gzip at all" + BGZF_EOF)
    _refused(tmp_path / "b.vcf.gz", tmp_path / "dst.vcf.gz", "corrupt gzip")
    header_bytes = len(HEADER.format(samples="P1"))
    monkeypatch.setattr(vcf, "MAX_HEADER_BYTES", header_bytes)
    accept_vcf(_vcf(tmp_path / "c.vcf.gz"), tmp_path / "dst.vcf.gz", "P1")
    monkeypatch.setattr(vcf, "MAX_HEADER_BYTES", header_bytes - 1)  # the #CHROM line's newline is past the budget
    _refused(_vcf(tmp_path / "c.vcf.gz"), tmp_path / "dst2.vcf.gz", "no #CHROM")


def test_header_only_round_trip(tmp_path):
    fai = tmp_path / "ref.fa.fai"
    fai.write_text("chr1\t248956422\t112\t70\t71\nchrM\t16569\t252513167\t70\t71\n")
    dst = tmp_path / "calls" / "m" / "P3.vcf.gz"
    write_header_only_vcf(dst, "P3", fai)
    with gzip.open(dst, "rt") as f:
        lines = f.read().splitlines()
    assert lines == [
        "##fileformat=VCFv4.2",
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
        "##contig=<ID=chr1,length=248956422>",
        "##contig=<ID=chrM,length=16569>",
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tP3",
    ]
    with dst.open("rb") as f:
        assert vcf._chrom_line(f).split(b"\t")[9:] == [b"P3"]
