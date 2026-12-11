# NIOME Subnet Glossary

As of 2026-12-11.

This glossary defines the terms, abbreviations and status codes used in the NIOME subnet (protocol v6, netuid 55 on finney), grouped by area. Numbers are the protocol defaults in `niome/config.py` and in each task component's params. The other files in this folder stay authoritative: start at [README.md](README.md), with every flag in [tools.md](tools.md), every parameter in [validation.md](validation.md), and both task components in [benchmark.md](benchmark.md).

- [Protocol and epochs](#protocol-and-epochs)
- [Validator roles](#validator-roles)
- [Submissions, fees and privacy](#submissions-fees-and-privacy)
- [Submission status codes](#submission-status-codes)
- [Task components](#task-components)
- [The rd task (rare disease)](#the-rd-task-rare-disease)
- [The sv task (structural variants)](#the-sv-task-structural-variants)
- [General genomics](#general-genomics)
- [DeepVariant](#deepvariant)
- [Scoring](#scoring)
- [Bittensor and chain](#bittensor-and-chain)
- [Tools, config and environment variables](#tools-config-and-environment-variables)

## Protocol and epochs

An epoch is a 2–3 day contest. Miners commit models until the close block. The owner's validator then builds a hidden task and decides whether a challenger takes the crown, and every other validator copies its weights.

| Term | Meaning |
| --- | --- |
| Epoch | A run of 14,400 blocks (about 2 days at 12 s per block). Epoch *e* starts at `genesis_block + e × 14,400`, plus any earlier extensions. |
| Epoch extension | Extra submission and/or evaluation blocks for one epoch (`EpochSpec.extensions`, `[epoch, extra_submission, extra_eval]`). Earlier epochs never move. Locked in `state.json` once used. |
| Genesis block | Block 9,608,000, where epoch 0 starts. |
| Close (close block) | `start + 10,800` blocks (plus any extra submission blocks). Commitments at or after the close roll into the next epoch. |
| Submission window | The blocks whose commitments count for epoch *e*: from close(*e* − 1) up to, but not including, close(*e*). |
| Re-commit cutoff | Block 9,637,000 (`recommit_until_block`). Up to it, the latest commitment in the window is used. After it, the first one is used and later writes cannot replace it. |
| Seed block | `close + 10` blocks. Its block hash seeds the hidden task, so nobody can know the task before submissions are frozen. |
| Task seed | `sha256(seed-block hash, "niome-task", epoch, protocol version, salt)`. Everything random in the task is drawn from it. The salt is empty unless `NIOME_TASK_SALT` is set. |
| Task (hidden task) | One epoch's test, built by the configured task component: by default `rd` patients, otherwise `sv` windows. Deterministic from the seed, component version and params. |
| Task digest | sha256 of the deterministic tar of the files in the task's `files.json`. Published with the leaderboard, with the component, version and params hash, so anyone can rebuild and check the task. |
| Read as of close − 1 | Commitments and neurons are read at block `close − 1`, never at the chain head. |
| King | The reigning model. It receives the weights each epoch until it is dethroned. |
| King of the hill | The contest format: one king at a time, and only the best challenger is tested against it. |
| Genesis king (base) | Stock DeepVariant 1.10.0 WGS (`base:deepvariant-1.10.0-wgs`). While base is king, all weight is burned to the owner. |
| Defending king | The current king, re-run every epoch from its published `kings/<hash>.npz` on the new task. |
| Challenger | Any valid miner submission that is neither the king nor base. |
| Dethrone | A challenger takes the crown. It needs `composite(challenger) − composite(king) ≥ margin` **and** a bootstrap CI low above 0. |
| Margin | 0.05 composite points: the minimum lead over the king needed to dethrone it. |
| Paired unit bootstrap | 1,000 resamples of the task's units (axis 0 of the counts: patients for `rd`, windows for `sv`), scoring king and challenger on the same draw each time, to test whether the lead is real. Seeded from the task seed. |
| CI low (`ci_lo`) | The 2.5% quantile of the bootstrap difference. It must be above 0 to dethrone. |
| Composite | The single score in [0, 1] that models are ranked by. Each component defines its own; see [Scoring](#scoring). |
| First-seen block | The block where a hotkey's selected commitment was written. It breaks ties and decides who keeps a duplicated model. |
| Recent kings | The last 8 kings, kept for near-copy checks. |
| Submissions list | The public list of (hotkey, uid, commit block, model hash, status), published before scoring. |
| Leaderboard (epoch board) | The public per-epoch ranking published after scoring (`periodic/epoch_<e>.json`). |
| Protocol versions | v2 let miners ship their own architecture and had a realtime queue. v3 accepted only fine-tuned DeepVariant weights in periodic epochs. v4 changed the `sv` task (decoy candidates, genotype-strict error scoring). v6 (current) adds task components, the `rd` task as the default, and owner/follower validator roles. |

## Validator roles

Only the subnet owner's validator evaluates. Every other validator copies its weights.

| Term | Meaning |
| --- | --- |
| Owner validator (`--role owner`) | The validator on the hotkey of `owner_uid` (119). It advertises the envelope key, builds the task, scores every entry, publishes results and sets weights. Miners seal only to its key. |
| Follower (`--role follower`, default) | Any other validator. It reads the owner's on-chain weight row, maps it by hotkey onto the current metagraph and sets the same weights. Needs no DeepVariant, resources, key or public directory. |
| Owner's weight row | The owner's last `SetWeights` vector (`Chain.weights_of`), resolved to hotkeys with the metagraph at the block it was set (`last_weights_block`). An empty row burns to the owner uid. |
| `followed_block` | The state field recording which owner row a follower last copied. It re-copies when the row changes and re-asserts at least every 360 blocks. |

## Submissions, fees and privacy

A miner submits weights, never code: a `.dvw` bundle is encrypted into an envelope only the owner's validator can open, hosted at a URL, paid for with a small fee, and announced by a short on-chain commitment.

| Term | Meaning |
| --- | --- |
| `.dvw` | DeepVariant weights bundle: a deterministic zip holding `manifest.json` and `weights.npz` with all 378 tensors of the base network. At most 128 MB. |
| `dvw/1` | The bundle format string in `manifest.json`. |
| `.npz` / `.npy` | NumPy archive / NumPy array file. Each tensor is one `.npy`, read with `allow_pickle=False`. |
| Model hash | The sha256 of the `.dvw` file, committed on chain and used as a published king's filename (`kings/<model hash>.npz`). Re-packing changes it. |
| Tensor digest (canonical digest) | `sha256` over the sorted tensors' (name, shape, little-endian float32 bytes). Unchanged by re-zipping or float16 storage. Used for dedupe and to check a published king on load. |
| Delta (relative delta) | Per tensor, ‖w − base‖ / ‖base‖. Each tensor's delta must be ≤ 1.0. `global_rel` is the whole-model figure used for the base-copy check. |
| Delta sketch | A fixed, seeded sample of (w − base), normalised per tensor. Two models' sketches are compared by cosine to detect near-copies. |
| Commitment | The on-chain string `svs6\|<epoch>\|<model hash>\|<envelope sha256>\|<envelope url>[\|<payment block>-<extrinsic index>]`, at most 512 bytes. |
| `svs6` | The commitment prefix (`COMMIT_PREFIX`) for protocol v6. It changes with every protocol version. |
| Channel 0 (`CHANNEL_PERIODIC`) | The channel-commitment slot miners use for epoch submissions. |
| Submission fee (`FeeSpec`) | 0.2 TAO (`amount_rao` 200,000,000) to the fee wallet, from the hotkey's owner coldkey (or the hotkey itself), made before the commitment. Enforced from epoch 1. |
| Payment reference | `<block>-<extrinsic index>` of the fee transfer, the optional sixth commitment field. Printed by `niome-miner pay`; `niome-miner submit --pay` pays and commits in one step. |
| Spent payment | A payment that backed an entry at an epoch's close. It cannot back another epoch (`state.spent_payments`, published as `payments.json`). A payment that backed nothing stays valid. |
| Envelope (`.env`) | The encrypted `.dvw` file (binary format v2, magic bytes `SVE2`) that the miner hosts at a public http(s) URL with no redirects. |
| Seal | Encrypt a `.dvw` into an envelope for the validator key(s) from the key sources (`niome-miner seal`). Redo it each epoch and whenever the key changes. |
| Recipient | A validator whose key the envelope was sealed to. A validator that is not a recipient scores the entry `no-key`. |
| Key source | A URL serving a validator's `validator_key.json` (or a combined list). Passed with `--key-source` or `NIOME_KEY_SOURCES`. Only keys of hotkeys holding a validator permit are used. |
| `validator_key.json` | `{"hotkey", "key": "svsk1\|x25519\|<hex>"}`, published in the owner validator's `--public` directory. |
| `svsk1` | The prefix of a validator's public envelope-key advert. |
| Schedule source | A validator's `<public>/schedule.json` with the current and next epoch windows and locked extensions. Passed to miner commands with `--schedule-source` or `NIOME_SCHEDULE_SOURCE`. |
| X25519 | Elliptic-curve key agreement. Each recipient's copy of the content key is wrapped with an ephemeral X25519 exchange. |
| HKDF-SHA256 | Key-derivation function that turns the X25519 shared secret into a wrapping key. |
| ChaCha20-Poly1305 | The authenticated cipher used for both the model chunks and the wrapped keys. |
| AEAD | Authenticated encryption with associated data: tampering makes decryption fail instead of yielding altered bytes. |
| AAD | Associated data. It binds each envelope to (hotkey, epoch, model hash), so it cannot be replayed under another hotkey or epoch. |
| STREAM | Chunked AEAD construction (1 MiB chunks, nonce = prefix \|\| counter, last-chunk flag). It catches truncated, reordered or extended files. |
| Content key | The random key that encrypts the model. It is wrapped once per recipient. |
| Pinned fetch | How the validator downloads envelopes: DNS resolved once, non-public IPs rejected, connection pinned to the vetted IP, no redirects, size caps and deadlines, 3 retries on transient errors. |
| Private directory (`0600`) | Where the validator decrypts weights, readable only by its own user. Deleted at the end of every epoch. |
| `--workdir` / `--public` | A validator's private working directory and its public output directory. They must not overlap. |

## Submission status codes

Every entry ends the epoch with exactly one public status; only `ok` entries are ranked. Listed roughly in the order a submission meets them.

| Status | Stage | Meaning |
| --- | --- | --- |
| (ignored) | Commitment decode | The commitment string is malformed (bad prefix, field count, digits or hex, over 512 bytes), so it is skipped and gets no status. |
| `unpaid` | Fee | No payment reference, a payment made after the commitment, or less than 0.2 TAO from the hotkey's coldkey to the fee wallet. Never fetched. |
| `fee-reused` | Fee | The payment was used up in an earlier epoch, or already backs an earlier-committed entrant of this epoch. |
| `fetch` | Download | The envelope URL could not be downloaded: unreachable, non-public IP, redirect, too large or too slow. |
| `hash` | Download / bundle | The envelope's sha256 differs from the commitment, or the decrypted `.dvw`'s sha256 differs from the committed model hash. |
| `no-key` | Decrypt | This validator is not a recipient: the miner did not seal to its key. |
| `decrypt` | Decrypt | Decryption failed: tampered, truncated or reordered chunks, or the hotkey/epoch/model binding does not match. |
| `invalid` | Bundle validation | The `.dvw` breaks a rule (zip layout, tensor names or shapes, non-finite values, a tensor delta above 1.0) or intake hit an unexpected error. |
| `base-copy` | Copy checks | The whole-model delta from stock DeepVariant is below 1e-4 (`min_delta`). |
| `near-copy` | Copy checks | Delta-sketch cosine ≥ 0.99 (`copy_cosine`) against the defending king or one of the last 8 kings from another hotkey. |
| `duplicate` | Dedupe | Identical tensor digest to a higher-priority entry (defending king, then base, then earliest first-seen). |
| `run` | Evaluation | DeepVariant failed on this model, or its VCF could not be read. |
| `empty` | Evaluation | The model made no calls in the scored regions. |
| `copy-output` | Evaluation | Its scored output is identical to that of a higher-priority model. |
| `missing` | Defending king | The published king bundle is missing or corrupt, so the king cannot defend. |
| `deregistered` | Defending king | The king's hotkey is no longer registered, so it loses the crown. |
| `ok` | — | Valid and scored. |
| `pending` | — | Internal starting state before intake runs; never final. |

## Task components

A task component owns one kind of task: it builds it from a seed and scores call sets against its private truth. The subnet only runs DeepVariant and reads the counts.

| Term | Meaning |
| --- | --- |
| Task component | A folder under `niome/components/` implementing `base.TaskComponent`: `build`, `evaluate`, `score`, `score_batch`, a version and default params. Selected by `ComponentSpec` (`name`, `params`). |
| `rd` | The rare-disease component, the default since v6: patients built from real 1000 Genomes reads with planted pathogenic alleles and stress sites. |
| `sv` | The structural-variant component (the v4 task): simulated genome windows with planted SVs and decoy candidates. |
| Component params | The component's settings as nested dicts (`rd`: `design`, `controls`, `stress`, `qc`, `scoring`; `sv`: `task`, `match`, `weights`). Overrides are merged recursively and unknown keys are refused. Any change is a protocol change. |
| Params hash (`params_sha256`) | sha256 of the resolved params. A built task is reused only if it matches, with the seed, component and version. |
| Task directory | `task.json` (component, version, protocol, params hash, call mode, samples), `files.json`, `public/` (what the model sees) and `private/` (truth; never shown to a model). |
| `task.json` samples | The list of BAMs to call, each with an id, regions and (for `rd`) sex. `sv` has one sample (`SAMPLE`); `rd` has one per patient (`P001`, …). |
| Call mode | How DeepVariant runs on the task, set by the task: `anchored` (`sv`) or `standard` (`rd`). See [DeepVariant](#deepvariant). |
| Unit | Axis 0 of a component's counts and the thing the bootstrap resamples: a patient for `rd`, a window for `sv`. |
| Conformance check | `python3 -m niome.components.conformance`: builds a task three times and checks determinism, layout, empty and corrupt call sets, `score == score_batch` and that the truth scores ≥ 0.99. |
| Pins (`PINS`) | sha256 of a component's own pinned inputs (`rd/component.py::PINS`), checked with `config.RESOURCE_SHA256` before every build. |

## The rd task (rare disease)

Each `rd` task is a cohort of patients: real high-coverage reads of a 1000 Genomes person over an inherited-anaemia and paralog-gene panel, with alleles planted into the reads. Details: [benchmark.md](benchmark.md) §4.

| Term | Meaning |
| --- | --- |
| Patient | One sample of an `rd` task (`P<nnn>.bam`): a base person's reads with planted alleles, at a depth drawn from `depth_band` (8–30x). The unit of the bootstrap. |
| Base person | The 1000 Genomes individual whose real reads a patient is built from. Chosen not to carry the planted alleles and ancestry-plausible for them. Unique within a round. |
| 1000 Genomes | The public human-genome cohort whose high-coverage CRAMs (S3 mirror) supply the reads. 2,489 eligible bases (children of trios excluded). |
| CRAM | A compressed read-alignment format, decoded against the pinned reference. |
| Panel | The genes the task covers (HBB, HBA1/2, G6PD, PKLR, SLC4A1, KLF1, GBA1, CYP21A2, VWF, CFH, …), with their homolog regions (`rd/data/panel.json`). |
| Catalogue | The named pathogenic alleles that can be planted: 58 verified alleles in 55 units (`rd/data/catalogue.tsv`). |
| Patient type | Affected, carrier, null or decoy (`design.type_mix`: .55 / .15 / .15 / .15). Recomputed from the final genotype. |
| Novel allele | A rule-generated frameshift in a coding exon, planted instead of a catalogue allele (`novel_share` 0.3). |
| Hom / compound het / hemizygous | Two copies of one allele / two different alleles on opposite chromosome copies (in trans) / one copy on a single X in a male. |
| Natural allele | A catalogue allele the base already carries. Recorded in the truth but reported, not scored. |
| Control region / control SNV | An "easy" stretch of DNA (from GIAB's not-in-all-difficult regions, 2–10 kb, ≥ 1 Mb from the panel) where 2 SNVs per patient check plain calling. 4 regions per round. |
| Stress window | A 2 kb window drawn each round around a hard-context tract from GIAB stratifications. 6 per context; 8 stress units per patient. |
| Stress contexts | `homopolymer` (one base repeated 7–20 times), `str` (a perfect 2–4 base unit repeated, ≤ 40 bp), `segdup` (segmental duplication) and `low_mappability` (250-mer non-unique). |
| Stress mutation | What is planted in a stress window: a one-unit indel in a homopolymer or STR (direction from 1000 Genomes frequencies), or an SNV in a segdup or low-mappability tract. Written left-aligned. |
| Linked variants | A real carrier's neighbouring variants (within 50 bp, certainly on the same copy) planted with a repeat indel as part of the same stress unit. |
| Clean stress window | A stress window with no planted variant and none in the base's own reads. Any call there is a false call. |
| Probe site / sham site | A catalogue position where the patient is reference / an extra such site for decoy patients. A call there is a false alarm. |
| Haplotype planter | The render step that assigns each read pair to a chromosome copy (read-backed phasing on the base's het SNPs) and writes the planned alleles into that copy's reads. |
| QC (E1–E6) | Checks on each rendered patient against an unedited control BAM: E1 allele support, E2 no stray differences, E3 read-statistics drift, E5 stress sites near control variants unscored, E6 base alleles that would change the diagnosis. Failing patients are redesigned up to 3 times, then dropped. |
| `private/eval.json` | QC's output for scoring: per patient the unscorable sites, excluded probes and clean stress windows. |
| Solved patient | A patient whose causal units are all called with the exact genotype and who has no false alarm. |
| False alarm | A catalogue-allele call at a probe or sham site. Each one lowers the composite. |
| `niome.components.rd.prepare` | Builds the pinned rd bundle in `resources/rd/` (about 9 GB): sample lists, natural genotypes, GIAB BEDs and the 8.7 GB minimap2 short-read index. |

## The sv task (structural variants)

The `sv` task scores calling of structural variants (SVs) of at least 50 bp in a synthetic human genome. Note that TRX here means a tandem-repeat expansion, not a translocation. Details: [benchmark.md](benchmark.md) §1–2.

| Term | Meaning |
| --- | --- |
| SV | Structural variant: a DNA change of at least 50 bp (`sizemin`). Truth SVs run from 50 bp to 20 kb. |
| DEL | Deletion: bases removed from the genome. 35% of novel SVs. |
| INS | Insertion: new sequence added. 30% of novel SVs; 30% of those are *dispersed* copies of nearby window sequence. |
| DUP | Tandem duplication: a segment copied right after itself. Written as an insertion with `SVTYPE=DUP` and scored as INS (`dup-to-ins`). 15%. |
| INV | Inversion: a segment reverse-complemented in place, at least 300 bp. Written as symbolic `<INV>`. 10%. |
| TRX | Tandem-repeat expansion: a short motif next to the site repeated more times, up to 3 kb. Written as INS with `ORIGIN=trx`. 10%. |
| Window | One 180 kb stretch of the genome where SVs are planted. Each task has 24 windows, with 6–10 SVs per window, at least 800 bp apart. The unit of the bootstrap. |
| Window pad | 2 kb at each window edge where no SV is planted; half of it is trimmed from the scored region. |
| Anchor | What a window is centred on: a ClinVar SV site (40%), a Mendelian gene (40%) or a random spot (20%). |
| Planted SV | An SV written into the synthetic genome. Planted SVs are the truth set, exact by construction. 75% are heterozygous. |
| Candidates (`candidates.vcf.gz`) | The private list of sites `make_examples` runs on: every planted SV plus hard decoys. |
| Near-miss decoy | A candidate of the same type a few bp from a real SV, with a size outside `pctsize`. 3 per real SV. |
| Phantom decoy | A candidate drawn like a real SV but never applied to the reads, at least 1 kb from any real SV. 3 per real SV. |
| Coverage (10x) | Average number of simulated reads covering each base: 5x per haplotype. |
| Insert size | Fragment length between the read pair, drawn from N(400, 80). |
| Mendelian genes | 4,817 genes linked to single-gene (Mendelian) disease via HPO. |
| HPO | Human Phenotype Ontology, the source of the Mendelian gene list. |
| Truth set (`truth.vcf.gz`) | The task's planted SVs. Private to the validator. |
| Confident regions (`confident.bed`) | The scored regions: each window minus half its pad on each side. Calls outside are ignored. |
| Windows-only alignment | minimap2 aligns reads to the padded windows only, so reads cannot mismap to paralogs and difficult-region scores are optimistic. |

## General genomics

| Term | Meaning |
| --- | --- |
| SNV / indel | Single-nucleotide variant / small insertion or deletion. |
| bp / kb / Mb | Base pairs / thousands / millions of base pairs. |
| WGS | Whole-genome sequencing. DeepVariant's WGS model is the base every miner fine-tunes. |
| GRCh38 | The human reference genome build used for coordinates (the "no-alt analysis set" variant). |
| PAR | Pseudo-autosomal regions of X and Y, diploid in males. Passed to DeepVariant for male `rd` patients. |
| REF / ALT | The reference allele and the alternate (variant) allele of a VCF record. |
| SVTYPE / SVLEN / END | VCF fields giving an SV's type, signed length and end position. |
| GT (genotype) | How many copies carry the variant: `0/1` heterozygous (het), `1/1` homozygous alternate (hom), `1` hemizygous. |
| Haplotype | One of the two copies of each chromosome. |
| Left-aligned | An indel in a repeat written at its leftmost possible position, the way callers report it, so truth and calls compare exactly. |
| ClinVar | NCBI's database of clinically reported variants. |
| P/LP | Pathogenic / likely pathogenic, the ClinVar classes used. |
| GIAB | Genome in a Bottle (NIST). Its stratification BEDs define the `sv` difficult stratum and the `rd` stress and control pools. |
| HG002 / Q100 | A GIAB reference sample and its high-quality Q100 truth set, used only to cross-check the `sv` scorer against truvari. |
| Paired-end 2×150 | Each DNA fragment is read from both ends, 150 bases each. |
| Phred quality | A per-base error-probability score. |
| N bases | Unknown reference bases. |
| BAM / BAI | Binary read-alignment file and its index. Each task's public input is one BAM per sample. |
| VCF / `.vcf.gz` / `.tbi` | Variant Call Format file, its compressed form and its tabix index. Models output VCFs; the truth is a VCF. |
| BED | Tab-separated list of genome intervals, e.g. `regions.bed` (the regions given to the caller). |
| FAI / GZI | Index files of the compressed reference FASTA. |
| minimap2 | The read aligner, pinned to 2.28-r1209 and run with `-ax sr`. |
| Read group (`SM` / `PL`) | BAM header tags for sample name and platform. |
| CIGAR | The per-read alignment string. DeepVariant only sees SVs that appear as CIGAR indels, roughly under 300 bp, unless candidates are imported. |
| `SA` tag | Supplementary-alignment tag for reads split across a breakpoint. |
| Paralog | A similar sequence elsewhere in the genome, where short reads can mismap. The `rd` panel includes paralog genes on purpose. |

## DeepVariant

Every model is DeepVariant 1.10.0's WGS InceptionV3 network with different numbers in it; the validator runs the pinned DeepVariant image's own pipeline on each one.

| Term | Meaning |
| --- | --- |
| DV | DeepVariant, Google's deep-learning variant caller. Version 1.10.0 is pinned by image digest. |
| Base (stock DeepVariant) | The unmodified `deepvariant-1.10.0-wgs` weights. It is the genesis king and is re-scored every epoch as a reference row. |
| InceptionV3 | The image-classification network DeepVariant uses: 378 tensors, 21,810,083 parameters, input `[100, 221, 7]`. |
| Pileup image | DeepVariant's input: a 100 × 221 picture of the reads around a candidate, with 7 channels. |
| Channels | The 7 pileup layers: `read_base`, `base_quality`, `mapping_quality`, `strand`, `read_supports_variant`, `base_differs_from_ref`, `insert_size`. |
| Genotype classes | The network's 3 outputs: hom-ref (0/0), het (0/1) and hom-alt (1/1). |
| Tensor | One named weight array, e.g. `conv2d_89/kernel` or `batch_normalization_12/moving_variance` (Keras naming). |
| Keras / TF | TensorFlow and its Keras API, which run the network inside the DeepVariant image. |
| `make_examples` | Step 1: finds candidate sites in a BAM and renders a pileup image (an *example*) for each. Run once per sample and shared by all models. |
| Candidate | A site `make_examples` renders. Weights can only genotype candidates; they cannot create new ones. |
| `anchored` call mode (`sv`) | `make_examples` on the task's own candidates (`vcf_candidate_importer`), filtered to SV-sized sites, then `dvtools cvo2vcf` writes each candidate's most likely genotype (argmax). |
| `standard` call mode (`rd`) | DeepVariant's own candidate discovery (`--mode calling`, WGS flags), then `postprocess_variants`. Male samples get haploid X/Y and PAR flags. |
| SV-sized filter | In `anchored` mode only: keep candidates whose ALT changes the length by ≥ 30 bp (`call_options.min_len` = `MatchParams.sizefilt`), or explicit inversions. |
| `call_variants` | Step 2: runs the network on every example to get genotype probabilities. The per-model step. |
| `postprocess_variants` | Step 3 in `standard` mode: turns the probabilities into the final VCF. |
| Calling mode / training mode | `make_examples` without truth labels (what validators run) versus with labels (what fine-tuning uses). |
| `dvtools` / `npz2ckpt` | The repo's helper that runs inside the image. `npz2ckpt` rebuilds DeepVariant's InceptionV3 from a weights `.npz` into a TensorFlow checkpoint (`ckpt`); it only assigns tensors. Also `export-base`, `finetune`, `bnrecal`, `cvo2vcf`. |
| `export-base` / `base.npz` | `niome-miner export-base` writes stock weights to `base.npz`, the starting point for training and the reference for delta checks. |
| Fine-tune | Continued training of the base weights on labelled examples. |
| `train_from` (`mixed9`) | The InceptionV3 block from which the reference recipe starts training; earlier layers stay frozen ("frozen backbone"). |
| BN recalibration (`recal`) | `finetune_dv.py recal` / `dvtools bnrecal`: recompute a model's BatchNorm moving statistics on tasks without changing weights. |
| Rootfs (`/opt/dv-root`) | The unpacked DeepVariant Docker image (about 2.1 GB) used without Docker. Set with `NIOME_DV_ROOT` or `--dv-root`. |
| GPU rootfs (`/opt/dv-root-gpu`) | The DeepVariant `-gpu` image prepared by `gpu_rootfs_prep.sh`, for miner fine-tuning only (`finetune_dv.py train --gpu`). Scoring never uses it. |
| `noprocname` shim | An `LD_PRELOAD` library that lets libcuda start in a chroot whose `/proc` is a static snapshot. |
| `chroot` backend | The default way the repo runs DeepVariant: `chroot` into the rootfs. Needs root. |
| `docker` backend | Alternative backend using the pinned image. Untested. |
| Exchange directory (`/svs`) | The only folder files pass through between host and image; it is `<root>/svs` on the host. |
| `DVRuntime` | The single class through which the repo invokes DeepVariant. `train_env` adds environment for `finetune` only. |
| oneDNN | Intel CPU math library; disabled (`TF_ENABLE_ONEDNN_OPTS=0`) so outputs are reproducible. |
| Batch size | Examples per `call_variants` step. Pinned to 32; the default 1,024 is killed for running out of memory (OOM) in a 1 GB limit. |

## Scoring

Each component turns per-sample VCFs into integer counts per unit and maps their sum to a composite between 0 and 1.

**`rd`** (`rd/evaluate.py`; [benchmark.md](benchmark.md) §4.2):

```
recall(s) = correct / total            (stress strata: correct / (total + false calls))
disease   = geomean over disease strata of (eps + recall) / (1 + eps)       eps = 0.05
allele    = 0.7 · disease + 0.3 · stress (same formula over stress strata)
composite = (0.5 · allele + 0.5 · solved rate) / (1 + 1.0 · false alarms per patient)
```

**`sv`** (`sv/scoring/`; [scoring.md](scoring.md)), genotype-strict since v4:

```
E(s)      = max(0, 1 − (FN + FP) / truth)
composite = 0.55 · macro E(type × size) + 0.30 · E(rare) + 0.15 · E(difficult)
```

| Term | Meaning |
| --- | --- |
| Counts | The integer array a component's `evaluate` returns, shape `(units, …)`. `rd`: `(patients, strata, 4)` with columns `correct, total, solved, false_alarms`. `sv`: `(windows, strata, 6)` with `TP_base, FN, TP_comp, FP, TP_base_GT_ok, TP_comp_GT_ok`. |
| Exact genotype | `rd`: a unit is correct only if every member is called with the exact genotype (het 0/1, hom 1/1, hemizygous 1 or 1/1). Phase is not required. |
| `rd` strata | `known_snv`, `known_indel`, `novel`, `structural`, `control`, `hom_or_hemi`, `natural` (not scored), `stress_<context>` and `patient`. |
| Disease / stress score | The geometric means of `(eps + recall) / (1 + eps)` over the present disease strata and stress strata. `stress_weight` 0.3 blends them into the allele score. |
| Solved rate | The share of patients that are solved. |
| `false_alarm_lambda` | 1.0: how hard false alarms per patient divide the composite. |
| truvari / `truvari bench` | The standard SV benchmarking tool. The `sv` scorer reimplements `truvari bench --pctseq 0 --pick single --dup-to-ins` (truvari 5.x behaviour) with no dependency on it. |
| Match | A one-to-one pairing of a call with a truth SV that passes every matching rule below. |
| TP / FP / FN | True positive (a matched pair; TP-base on the truth side, TP-comp on the call side) / an unmatched call of at least 50 bp / a truth SV with no matching call. |
| Genotype-strict | A TP whose genotype is wrong counts as both an FN and an FP. |
| E (error score) | `max(0, 1 − (FN + FP) / truth)` per stratum: every error costs 1/truth. Replaced F1 in v4. |
| Macro E (type × size) | The mean E over the 12 bins of {DEL, INS, INV} × {50–300 bp, 300 bp–1 kb, 1–5 kb, ≥ 5 kb} that hold any truth or calls. 55% of the `sv` composite. |
| `rare` / `difficult` strata | SVs within 500 bp of a Mendelian gene or a ClinVar P/LP breakpoint (30%) / within 100 bp of GIAB difficult regions (15%). |
| F1 / GT concordance | Reported for `sv`, not weighted. |
| `sizemin` (50) | Minimum truth SV size, and minimum size for an unmatched call to count as FP. |
| `sizefilt` (30) | Minimum call size considered for matching. Also the `anchored` SV-size filter. |
| `refdist` (500) | Maximum distance in bp between a call and a truth SV. |
| `pctsize` (0.9) | Minimum size similarity: the smaller size divided by the larger (0.7 before v4). |
| `pctovl` (0) | Minimum reciprocal overlap; 0 means overlap is scored but not required. |
| `pctseq` (0) | Sequence-similarity check; 0 means it is off. |
| `--pick single` | Each call and each truth SV can be matched at most once. |
| `dup-to-ins` | DUP calls and truth are treated as INS. |
| `pass_only` | Only calls with FILTER `PASS` or `.` are scored. |
| `vs_king_pct` | Leaderboard column: a model's composite as a percentage of the king's composite on the same task. |
| `vs_base_pct` | Leaderboard column: a model's composite as a percentage of stock DeepVariant's composite on the same task. |

## Bittensor and chain

NIOME runs as subnet 55 on Bittensor's finney network; the chain carries miners' commitments, fee payments and validators' weights, and everything else stays off-chain.

| Term | Meaning |
| --- | --- |
| Bittensor | The blockchain network that hosts subnets and pays emissions to miners and validators. |
| Subnet | One independent incentive market on Bittensor; NIOME is one. |
| netuid | A subnet's number on the chain. NIOME is 55. |
| finney | Bittensor's main network (the default `--network`); `test` is the testnet. |
| Subtensor | The Bittensor chain node software that the CLIs connect to. |
| Archive node | An RPC endpoint that keeps historical state and events. Needed to locate first commitments and read at past blocks. |
| Block | One chain step, about 12 s. Epochs, closes and seeds are counted in blocks. |
| Block hash | A block's unique identifier, unknowable before the block exists. The seed block's hash seeds the task. |
| Wallet | A Bittensor key pair set, chosen with `--wallet.name` (coldkey) and `--wallet.hotkey`. |
| Coldkey | The owner key that holds funds and controls hotkeys. Pays the submission fee. |
| Hotkey | The key a miner or validator signs with. Commitments, envelopes and weights are all keyed by hotkey. |
| ss58 | The address format keys are written in. |
| TAO / rao | Bittensor's token / its smallest unit (1 TAO = 10⁹ rao). |
| UID | A registration slot number in a subnet. Weights are set on UIDs, but NIOME maps from hotkeys only at set time, so a recycled UID earns nothing. |
| Registration / deregistration | Taking a UID slot / losing it. A king whose hotkey deregisters loses the crown (`deregistered`). |
| Neuron | A registered miner or validator (one UID). |
| Metagraph | The subnet's list of neurons with their hotkeys, stake and permits, at a given block. |
| Validator permit | The chain flag that lets a neuron set weights. |
| Stake | Tokens bonded to a hotkey; it decides validator permits and influence. |
| Channel commitment (`SetChannelCommitment`) | A short string a hotkey stores on chain per channel. Miners use channel 0 for `svs6` commitments. |
| `Balances.Transfer` | The chain event the validator reads to check a fee payment. |
| Weights (`SetWeights`) | A validator's vector of scores over UIDs. It decides how emissions are split. Re-asserted every 360 blocks (about 72 min). Followers copy the owner's. |
| Emission / incentive | The tokens a miner earns from validators' weights. |
| Yuma consensus | Bittensor's rule for combining validators' weights. |
| Owner UID / owner hotkey | UID 119, the subnet owner. It runs the owner validator, owns the genesis king and receives burned weight. |
| Burn | Weight sent to the owner instead of a miner: all of it while base is king, plus any share no runner-up qualifies for. |
| `king_share` | The king's share of weight. Default 1.0, i.e. winner-take-all. |
| Runner-up | A non-king model above stock DeepVariant's score. Paid only if `max_runners_up` > 0 (default 0). |
| `runner_up_decay` | Each next runner-up gets this fraction (0.5) of the previous one's share. |
| `mechid` | Mechanism id within a subnet (default 0); part of where channel commitments are stored. |
| At-block read | Reading chain state as of a past block (`close − 1`, or the block the owner set its weights) rather than the head. |
| MockChain | A JSON-file stand-in for the chain, used with `--mock` and by `run_local_epoch.py`. |

## Tools, config and environment variables

The repo ships four CLIs, a handful of scripts, and the spec classes whose values define the protocol; [tools.md](tools.md) lists every flag.

| Term | Kind | Meaning |
| --- | --- | --- |
| `niome-miner` | CLI | Miner commands: `export-base`, `pack`, `validate`, `eval`, `seal`, `pay`, `submit`, `status`. |
| `niome-validator` | CLI | The long-running validator loop. `--role owner` runs epochs; the default `follower` copies the owner's weights. |
| `niome-task` | CLI | Builds one task directory from a seed (`--component rd\|sv`, `--patients`, `--windows`, `--params`). |
| `niome-score` | CLI | Scores call VCFs (`--calls SAMPLE_ID=VCF`, repeatable) against a task's private truth. |
| `scripts/finetune_dv.py` | Script | The reference training recipe (`sv` tasks): `examples`, `train` (optionally `--gpu`), `pack`, `recal`. |
| `scripts/benchmark.py` | Script | Offline multi-task paired bootstrap of models against stock DeepVariant, with either component; reports `would_dethrone` and saves per-unit counts (`<report>_counts.npz`). |
| `scripts/run_local_epoch.py` | Script | Two full epochs on MockChain with real DeepVariant (`--component sv\|rd`); prints `LOCAL_EPOCH_OK`. |
| `scripts/build_resources.py` | Script | Downloads and builds `resources/` (with `--with-reference`, the 0.9 GB GRCh38). |
| `scripts/deepvariant/pull_image.py` | Script | Pulls the DeepVariant image into a rootfs without Docker. |
| `scripts/deepvariant/gpu_rootfs_prep.sh` | Script | Prepares a `-gpu` rootfs for miner GPU training in an unprivileged container. |
| `train-<i>` / `bench-<i>` | Seed names | Seed prefixes for training and benchmark tasks, kept apart from validators' block-hash seeds. |
| `work/` | Directory | Git-ignored scratch output: tasks, benchmarks, training runs. |
| `PROTOCOL_VERSION` | Constant | Currently 6. Must be bumped by any change to a component, its version or params, resource pins, minimap2 or the DeepVariant image. |
| `COMMIT_PREFIX` | Constant | `svs6`, the commitment prefix for the current protocol. |
| `RESOURCE_SHA256` | Constant | Pinned hashes of the shared reference and its indexes and the `sv` resources (GIAB difficult BED, Mendelian gene BED, ClinVar SV table). |
| `MINIMAP2_VERSION` | Constant | `2.28-r1209`; any other build is refused. |
| `Config` | Spec | The bundle of all specs below plus file paths; overridable with `--config cfg.json`. |
| `ComponentSpec` | Spec | Which component builds the task (`name`, default `rd`) and its `params` overrides. |
| `EpochSpec` | Spec | Epoch timing, extensions, margin, bootstrap, weights, owner uid and copy-check settings. |
| `FeeSpec` | Spec | Submission fee: `address`, `amount_rao`, `from_epoch`. |
| `DVSpec` | Spec | DeepVariant runtime: backend, rootfs, image digest, batch size, threads, timeout. |
| `TaskSpec` / `MatchParams` / `ScoreWeights` | `sv` spec | The `sv` component's generator, matching and composite settings (`components/sv/spec.py`), set through its params. |
| `--mock` | Flag | Use MockChain instead of the real chain; also allows `file://` envelope URLs. |
| `--config` | Flag | JSON overrides for the specs. |
| `NIOME_DV_ROOT` | Env var | DeepVariant rootfs path. Defaults differ between files (`/opt/dv-root` vs `/agent/dv-root`), so set it explicitly. |
| `NIOME_KEY_SOURCES` | Env var | Comma-separated validator key-source URLs, used by `seal`. |
| `NIOME_SCHEDULE_SOURCE` | Env var | URL of a validator's `schedule.json`, used by miner commands. |
| `NIOME_TASK_SALT` | Env var | Optional salt mixed into the task seed. Changes the task. |
| `NIOME_MINIMAP2` | Env var | Path to the minimap2 binary (default `tools/minimap2-2.28_x64-linux/minimap2`). |
| `NIOME_RESOURCES` | Env var | Resources directory (default `<repo>/resources`). |
| `NIOME_RD_WORKERS` / `NIOME_RD_THREADS` / `NIOME_RD_MM2_SLOTS` | Env var | `rd` build parallelism. Do not change the task. |
| `NIOME_REF` | Env var | Reference path for `run_bench.sh`. |
