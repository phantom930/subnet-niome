# Task: Rare-Disease Variant Calling

## The problem

Rare genetic diseases are often caused by one or two changes in a single gene. Finding them means reading a
patient's whole genome and reporting, in a short list of disease genes, **which variants the patient carries and in
how many copies**. Standard callers do this well in easy sequence and badly in a few hard places: low coverage,
genes with a near-identical copy elsewhere in the genome, and large deletions.

Your job is to improve on the standard caller (DeepVariant 1.6.1) for these patients. You do not write a new
pipeline. You submit improved **model weights** for DeepVariant's own network; everything around it (read
processing, candidate finding, output) is fixed and the same for everyone.

## Two tracks

| Track | Reads | Reference | Model you improve |
|---|---|---|---|
| Short read | Illumina whole genome | GRCh38 analysis set | DeepVariant `WGS` |
| Long read | Oxford Nanopore R10 whole genome | GRCh38 without ALT contigs | DeepVariant `ONT_R104` |

Each track is judged separately. In the long-read track, deletions of 50 bp or more are called by a fixed
structural-variant caller (Sniffles2) and merged with your model's small-variant calls, so your weights are judged
on SNVs and small indels and the merged result on deletions too.

## Target diseases

The current panel centres on **inherited blood disorders**, mostly anaemias, and adds a few other rare diseases
whose genes are unusually hard to read. It can change between rounds.

| Disease | Gene(s) | Inheritance | What makes it hard |
|---|---|---|---|
| β-thalassaemia, sickle cell disease, HbC, HbE | `HBB` | Recessive | Similar neighbouring gene (`HBD`); two different variants in one patient; some lie deep in introns or the promoter |
| α-thalassaemia | `HBA1`, `HBA2` | Recessive, by number of gene copies lost | Two nearly identical genes in GC-rich sequence; many cases are deletions |
| G6PD deficiency | `G6PD` | X-linked | Males have one copy; one common form needs two variants on the same chromosome |
| Pyruvate kinase deficiency | `PKLR` | Recessive | Often two different variants |
| Red cell membrane disorders, such as South-East Asian ovalocytosis | `SLC4A1` | Dominant | A 27 bp in-frame deletion |
| Congenital dyserythropoietic anaemia type IVa | `KLF1` | Dominant | Very rare variant |
| Gaucher disease | `GBA1` | Recessive | Near-identical pseudogene `GBAP1`; gene–pseudogene fusions |
| Congenital adrenal hyperplasia | `CYP21A2` | Recessive | Near-identical pseudogene `CYP21A1P`; gene–pseudogene fusions |
| Von Willebrand disease type 2 | `VWF` (exon 28) | Dominant | Exon 28 is about 97% identical to the pseudogene `VWFP1` |
| Atypical haemolytic uraemic syndrome | `CFH` | Dominant, not every carrier is affected | Shares sequence with `CFHR1`; hybrid genes |
| Incontinentia pigmenti | `IKBKG` | X-linked dominant, lethal in males | An exon deletion inside a duplicated region |

Large deletions, including the gene fusions and hybrids above, appear only in the long-read track. So
incontinentia pigmenti, which is planted as a deletion, is a long-read case only.

## What a test patient is

No real patient data is used. A test patient is built from **a real, publicly consented 1000 Genomes individual**
whose sequencing reads are re-used, with disease variants written into those reads. The result is a genome that
behaves like a sequenced patient: real read errors, real coverage unevenness, real ancestry, and a truth we know
exactly.

A patient is built in these steps.

1. **Pick a healthy base individual** who has not been used in an earlier round. Their own natural variants stay
   in the reads.
2. **Decide the patient's biology.** A patient is one of:
   * *affected*: carries disease variants in the number of copies the disease needs (both copies of a recessive
     gene, either a homozygous variant or two different variants, one on each chromosome; one copy of a dominant
     gene; the only X chromosome of a male);
   * *carrier*: one copy of a recessive disease variant, healthy;
   * *no causal variant*: nothing to find;
   * *decoy*: carries variants that look suspicious but are not causal.
3. **Choose the variants** from known, documented disease variants and from new variants in disease-gene regions
   that have never been published. Variants are small (single bases, short insertions and deletions) or, in the
   long-read track, large deletions of gene segments, such as those that remove whole globin genes. A patient's
   two variants are put on separate chromosomes or together on one, as the disease requires; a deletion on one
   chromosome leaves a variant on the other chromosome as the only copy.
4. **Write the variants into the reads.** On the chromosome that carries a variant, the reads that cover it get
   the changed bases (or lose the deleted bases); reads that sit inside a deleted segment are removed. Reads keep
   their natural length, quality and error pattern, so nothing marks the edited reads.
5. **Set the coverage.** The patient is thinned to a depth chosen within a range, so some patients have only a
   few reads on each variant.
6. **Align again** the way real data is aligned, then remove everything that would reveal how the file was made.
7. **Check the result.** The planted variants must be supported by enough reads; away from them the edited genome
   must give the same calls as the unedited base; read statistics must match the unedited base. Patients that fail
   are rebuilt.

Some patients also carry ordinary variants in sequence that is hard for any caller (repeats, long runs of one
base, duplicated or poorly mappable regions), unrelated to the disease.

## What you must do

For each patient, the fixed pipeline turns the aligned reads into candidate sites and feeds them to your model.
The model decides at every candidate whether the patient carries a variant and with which genotype
(0/1, 1/1, or a single copy). The calls are compared with the truth: a disease variant is found only if its
position, its alleles and its **number of copies** are right, and a patient is solved only if all of its disease
variants are.

So the model has to learn to:

* recognise real variants among nanopore or Illumina errors, including at low depth;
* tell one copy from two, including a variant sitting opposite a deletion;
* keep reads from a gene and its near-identical copy apart;
* stay silent in patients and sites that have no variant.

## Submission

One model checkpoint per track, in the exact shape of the DeepVariant network of that track. The weights are loaded
into the same network that produced the baseline, so a checkpoint that is not a valid DeepVariant checkpoint, or is
a copy of the stock one, is rejected.

## What is not given

The test patients, their truth, which variants were chosen, and how many patients are of each type are never given
before a round closes. After a round closes its reads and truth are published and can be used for training. The gene
regions of the panel are published with each round.
