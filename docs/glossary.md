# NIOME Subnet Glossary

As of 2026-11-30.

This glossary defines the terms, abbreviations and status codes used in the NIOME subnet (protocol v3, netuid 55 on finney), grouped by area. Numbers are the protocol defaults in `niome/config.py`. The other files in this folder stay authoritative: start at [README.md](README.md), with every flag in [tools.md](tools.md) and every parameter in [validation.md](validation.md).

- [Protocol and epochs](#protocol-and-epochs)
- [Submissions and privacy](#submissions-and-privacy)
- [Submission status codes](#submission-status-codes)
- [Genomics and structural variants](#genomics-and-structural-variants)
- [DeepVariant](#deepvariant)
- [Scoring](#scoring)
- [Bittensor and chain](#bittensor-and-chain)
- [Tools, config and environment variables](#tools-config-and-environment-variables)

## Protocol and epochs

An epoch is a fixed 2-day contest: miners commit models until the close block, then every validator builds the same hidden task and decides whether a challenger takes the crown.

| Term | Meaning |
| --- | --- |
| Epoch | A fixed run of 14,400 blocks (about 2 days at 12 s per block). Epoch *e* starts at `genesis_block + e × 14,400`. |
| Genesis block | Block 9,608,000, where epoch 0 starts. |
| Close (close block) | `start + 10,800` blocks. Commitments at or after the close roll into the next epoch, so submissions end 12 h before the epoch ends. |
| Submission window | The blocks whose commitments count for epoch *e*: from close(*e* − 1) up to, but not including, close(*e*). |
| Seed block | `close + 10` blocks. Its block hash seeds the hidden task, so nobody can know the task before submissions are frozen. |
| Task seed | `sha256(seed-block hash, "niome-task", epoch, protocol version)`. Every window, SV and read in the task is drawn from it. |
| Task (hidden task) | One epoch's test: 24 genome windows with planted SVs, simulated 30x reads (`reads.bam`) and a private truth VCF. Identical on every honest validator. |
| Read as of close − 1 | Commitments and neurons are read at block `close − 1`, never at the chain head, so all validators see the same entrants. |
| King | The reigning model. It receives the weights each epoch until it is dethroned. |
| King of the hill | The contest format: one king at a time, and only the best challenger is tested against it. |
| Genesis king (base) | Stock DeepVariant 1.10.0 WGS (`base:deepvariant-1.10.0-wgs`). While base is king, all weight is burned to the owner. |
| Defending king | The current king, re-run every epoch from its published `.dvw` on the new task. |
| Challenger | Any valid miner submission that is neither the king nor base. |
| Dethrone | A challenger takes the crown. It needs `composite(challenger) − composite(king) ≥ margin` **and** a bootstrap CI low above 0. |
| Margin | 0.05 composite points: the minimum lead over the king needed to dethrone it. |
| Paired window bootstrap | 1,000 resamples of the task's windows, scoring king and challenger on the same draw each time, to test whether the lead is real. Seeded from the task seed. |
| CI low (`ci_lo`) | The 2.5% quantile of the bootstrap difference. It must be above 0 to dethrone. |
| Composite | The single score models are ranked by. Its formula is in the [Scoring](#scoring) section. |
| First-seen block | The block where a validator first saw a hotkey's commitment. It breaks ties and decides who keeps a duplicated model. |
| Recent kings | The last 8 kings, kept for near-copy checks. |
| Submissions list | The public list of (hotkey, uid, commit block, model hash, status), published before scoring. |
| Leaderboard | The public per-epoch ranking a validator publishes after scoring. |
| v2 / v3 | Protocol generations. v2 let miners ship their own architecture and had a realtime queue; v3 (current) accepts only fine-tuned DeepVariant weights in periodic epochs. |

## Submissions and privacy

A miner submits weights, never code: a `.dvw` bundle is encrypted into an envelope only validators can open, hosted at a URL, and announced by a short on-chain commitment.

| Term | Meaning |
| --- | --- |
| `.dvw` | DeepVariant weights bundle: a deterministic zip holding `manifest.json` and `weights.npz` with all 378 tensors of the base network. At most 128 MB. |
| `dvw/1` | The bundle format string in `manifest.json`. |
| `.npz` / `.npy` | NumPy archive / NumPy array file. Each tensor is one `.npy`, read with `allow_pickle=False`. |
| Model hash (canonical digest) | `sha256` over the sorted tensors' (name, shape, little-endian float32 bytes). Unchanged by re-zipping or float16 storage. It is the on-chain identity and a published king's filename. |
| Base tensor digest | `b43a1fac…816cea`: the model hash of stock DeepVariant 1.10.0 WGS. |
| Delta (relative delta) | Per tensor, ‖w − base‖ / ‖base‖. Each tensor's delta must be ≤ 1.0. `global_rel` is the whole-model figure used for the base-copy check. |
| Delta sketch | A fixed, seeded 1-million-coordinate sample of (w − base), normalised per tensor. Two models' sketches are compared by cosine to detect near-copies. |
| Commitment | The on-chain string `svs3\|<epoch>\|<model hash>\|<envelope sha256>\|<envelope url>`, at most 512 bytes. A later commitment from the same hotkey replaces the earlier one. |
| `svs3` | The commitment prefix for protocol v3. |
| Channel 0 (`CHANNEL_PERIODIC`) | The channel-commitment slot miners use for epoch submissions. |
| Envelope (`.env`) | The encrypted `.dvw` file (binary format v2, magic bytes `SVE2`) that the miner hosts at a public http(s) URL with no redirects. |
| Seal | Encrypt a `.dvw` into an envelope for every permitted validator's key (`niome-miner seal`). Redo it each epoch and whenever validator keys change. |
| Recipient | A validator whose key the envelope was sealed to. A validator that is not a recipient scores the entry `no-key`. |
| Key source | A URL serving a validator's `validator_key.json` (or a combined list). Passed with `--key-source` or `NIOME_KEY_SOURCES`. Only keys of hotkeys holding a validator permit are used. |
| `validator_key.json` | `{"hotkey", "key": "svsk1\|x25519\|<hex>"}`, published in a validator's `--public` directory. |
| `svsk1` | The prefix of a validator's public envelope-key advert. |
| X25519 | Elliptic-curve key agreement. Each recipient's copy of the content key is wrapped with an ephemeral X25519 exchange. |
| HKDF-SHA256 | Key-derivation function that turns the X25519 shared secret into a wrapping key. |
| ChaCha20-Poly1305 | The authenticated cipher used for both the model chunks and the wrapped keys. |
| AEAD | Authenticated encryption with associated data: tampering makes decryption fail instead of yielding altered bytes. |
| AAD | Associated data. It binds each envelope to (hotkey, epoch, model hash), so it cannot be replayed under another hotkey or epoch. |
| STREAM | Chunked AEAD construction (1 MiB chunks, nonce = prefix \|\| counter, last-chunk flag). It catches truncated, reordered or extended files. |
| Content key | The random key that encrypts the model. It is wrapped once per recipient. |
| Pinned fetch | How validators download envelopes: DNS resolved once, non-public IPs rejected, connection pinned to the vetted IP, no redirects, size caps and deadlines. |
| Private directory (`0600`) | Where a validator decrypts weights, readable only by its own user. Deleted at the end of every epoch. |
| `--workdir` / `--public` | A validator's private working directory and its public output directory. They must not overlap. |

## Submission status codes

Every entry ends the epoch with exactly one public status; only `ok` entries are ranked. Listed in the order a submission meets them.

| Status | Stage | Meaning |
| --- | --- | --- |
| (ignored) | Commitment decode | The commitment string is malformed (bad prefix, field count, digits or hex, over 512 bytes), so it is skipped and gets no status. |
| `fetch` | Download | The envelope URL could not be downloaded: unreachable, non-public IP, redirect, too large or too slow. |
| `hash` | Download / bundle | The envelope's sha256 differs from the commitment, or the decrypted model's hash differs from the committed model hash. |
| `no-key` | Decrypt | This validator is not a recipient: the miner did not seal to its key. |
| `decrypt` | Decrypt | Decryption failed: tampered, truncated or reordered chunks, or the hotkey/epoch/model binding does not match. |
| `invalid` | Bundle validation | The `.dvw` breaks a rule (zip layout, tensor names or shapes, non-finite values, a tensor delta above 1.0) or intake hit an unexpected error. |
| `base-copy` | Copy checks | The whole-model delta from stock DeepVariant is below 1e-4: an unmodified or near-unmodified base. |
| `near-copy` | Copy checks | Delta-sketch cosine ≥ 0.97 against the defending king or one of the last 8 kings from another hotkey. |
| `duplicate` | Dedupe | Identical model hash to a higher-priority entry (defending king, then base, then earliest first-seen). |
| `run` | Evaluation | DeepVariant failed on this model, or its VCF could not be read. |
| `empty` | Evaluation | The model made no calls in the scored regions. |
| `copy-output` | Evaluation | Its scored VCF is identical to that of a higher-priority model. |
| `ok` | — | Valid and scored. |
| `pending` | — | Internal starting state before intake runs; never final. |

## Genomics and structural variants

The subnet scores calling of structural variants (SVs) of at least 50 bp in a synthetic human genome. Note that TRX here means a tandem-repeat expansion, not a translocation.

| Term | Meaning |
| --- | --- |
| SV | Structural variant: a DNA change of at least 50 bp (`sizemin`). Truth SVs run from 50 bp to 20 kb. |
| DEL | Deletion: bases removed from the genome. 40% of novel SVs. |
| INS | Insertion: new sequence added. 30% of novel SVs; 30% of those are *dispersed* copies of nearby window sequence. |
| DUP | Tandem duplication: a segment copied right after itself. Written as an insertion with `SVTYPE=DUP` and scored as INS (`dup-to-ins`). 15%. |
| INV | Inversion: a segment reverse-complemented in place, at least 300 bp. Written as symbolic `<INV>`. 10%. DeepVariant cannot call these. |
| TRX | Tandem-repeat expansion: a short motif next to the site repeated more times, up to 3 kb. Written as INS with `ORIGIN=trx`. 5%. |
| SNV / indel | Single-nucleotide variant / small insertion or deletion (1–10 bp). Added as background variation, never scored. |
| bp / kb | Base pairs / thousands of base pairs. |
| WGS | Whole-genome sequencing. DeepVariant's WGS model is the base every miner fine-tunes. |
| GRCh38 | The human reference genome build used for coordinates (the "no-alt analysis set" variant). |
| REF / ALT | The reference allele and the alternate (variant) allele of a VCF record. |
| SVTYPE / SVLEN / END | VCF fields giving an SV's type, signed length and end position. |
| GT (genotype) | How many copies carry the variant: `0/1` heterozygous (het, one haplotype, 60% of truth SVs) or `1/1` homozygous alternate (both). |
| Haplotype | One of the two copies of each chromosome. Reads are simulated from both. |
| Window | One 180 kb stretch of the genome where SVs are planted. Each task has 24 windows, with 5–8 SVs per window. |
| Window pad | 2 kb at each window edge where no SV is planted; half of it is trimmed from the scored region. |
| Anchor | What a window is centred on: a ClinVar SV site (40%), a Mendelian gene (40%) or a random spot (20%). |
| Planted SV | An SV written into the synthetic genome. Planted SVs are the truth set, exact by construction. |
| ClinVar | NCBI's database of clinically reported variants. Its pathogenic SVs seed about 70% of window plantings; unplanted records act as decoys. |
| P/LP | Pathogenic / likely pathogenic, the ClinVar classes used. |
| Mendelian genes | 4,817 genes linked to single-gene (Mendelian) disease via HPO. |
| HPO | Human Phenotype Ontology, the source of the Mendelian gene list. |
| GIAB | Genome in a Bottle (NIST). Its v3.5 all-difficult regions BED defines the `difficult` stratum. |
| HG002 / Q100 | A GIAB reference sample and its high-quality Q100 truth set, used only to cross-check the scorer against truvari. |
| Truth set (`truth.vcf.gz`) | The task's planted SVs. Private to validators. |
| Confident regions (`confident.bed`) | The scored regions: each window minus half its pad on each side. Calls outside are ignored. |
| Coverage (30x) | Average number of reads covering each base: 15x per haplotype. |
| Paired-end 2×150 | Each DNA fragment is read from both ends, 150 bases each. |
| Insert size | Fragment length between the read pair, drawn from N(400, 50). |
| Phred quality | A per-base error-probability score; simulated error rises from 0.1% to 1% along each read. |
| N bases | Unknown reference bases. Windows with over 1% N are rejected. |
| BAM / BAI | Binary read-alignment file and its index. Each task's public input is `reads.bam`. |
| VCF / `.vcf.gz` / `.tbi` | Variant Call Format file, its compressed form and its tabix index. Models output VCFs; the truth is a VCF. |
| BED | Tab-separated list of genome intervals, e.g. `regions.bed` (windows) and `confident.bed`. |
| FAI / GZI | Index files of the compressed reference FASTA. |
| minimap2 | The read aligner, pinned to 2.28-r1209 and run with `-ax sr` against the padded windows only. |
| Read group (`SM` / `PL`) | BAM header tags for sample name and platform (`SAMPLE`, `ILLUMINA`). |
| CIGAR | The per-read alignment string. DeepVariant only sees SVs that appear as CIGAR indels, roughly under 300 bp. |
| `SA` tag | Supplementary-alignment tag for reads split across a breakpoint. |
| Paralog | A similar sequence elsewhere in the genome; reads cannot mismap there because only windows are aligned, so scores are optimistic. |

## DeepVariant

Every model is DeepVariant 1.10.0's WGS InceptionV3 network with different numbers in it; validators run the pinned DeepVariant image's own three-step pipeline on each one.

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
| `make_examples` | Step 1: finds candidate variant sites in the BAM and renders a pileup image (an *example*) for each. Run once per task and shared by all models. |
| Candidate | A site `make_examples` thinks may vary. SVs that never become candidates (most ≥ 300 bp, all INV) cannot be called by any weights. |
| SV-sized filter | Validators keep only candidates with an ALT whose length differs from REF by ≥ 30 bp (`DVSpec.min_len` = `MatchParams.sizefilt`). |
| `call_variants` | Step 2: runs the network on every example to get genotype probabilities. This is the per-model step (about 30 s per task, batch 32). |
| `postprocess_variants` | Step 3: turns the probabilities into the final VCF. |
| Calling mode / training mode | `make_examples` without truth labels (what validators run) versus with labels from the truth VCF (what fine-tuning uses). |
| `dvtools` / `npz2ckpt` | The repo's helper that runs inside the image and rebuilds DeepVariant's InceptionV3 from a weights `.npz` into a TensorFlow checkpoint (`ckpt`). It only assigns tensors. |
| `export-base` / `base.npz` | `niome-miner export-base` writes stock weights to `base.npz`, the starting point for training and the reference for delta checks. |
| Fine-tune | Continued training of the base weights on SV examples. |
| `train_from` (`mixed9`) | The InceptionV3 block from which the reference recipe starts training; earlier layers stay frozen ("frozen backbone"). |
| Rootfs (`/opt/dv-root`) | The unpacked DeepVariant Docker image (about 2.1 GB) used without Docker. Set with `NIOME_DV_ROOT` or `--dv-root`. |
| `chroot` backend | The default way the repo runs DeepVariant: `chroot` into the rootfs. Needs root. |
| `docker` backend | Alternative backend using the pinned image. Untested. |
| Exchange directory (`/svs`) | The only folder files pass through between host and image; it is `<root>/svs` on the host. |
| `DVRuntime` | The single class through which the repo invokes DeepVariant. |
| oneDNN | Intel CPU math library; disabled (`TF_ENABLE_ONEDNN_OPTS=0`) so outputs are reproducible across validators. |
| Batch size | Examples per `call_variants` step. Pinned to 32; the default 1,024 is killed for running out of memory (OOM) in a 1 GB limit. |

## Scoring

Calls are matched to the truth the way `truvari bench` does, counted per window and stratum, and rolled into one composite score between 0 and 1:

```
composite = 0.40 × macro-F1(type × size) + 0.30 × F1(rare) + 0.15 × F1(difficult) + 0.15 × F1(gt)
```

| Term | Meaning |
| --- | --- |
| truvari / `truvari bench` | The standard SV benchmarking tool. NIOME reimplements `truvari bench --pctseq 0 --pick single --dup-to-ins` (truvari 5.x behaviour) with no dependency on it. |
| Match | A one-to-one pairing of a call with a truth SV that passes every matching rule below. |
| TP | True positive: a matched pair. Counted as TP-base (truth side, for recall) and TP-comp (call side, for precision). |
| FP | False positive: an unmatched call of at least 50 bp. Unmatched calls under 50 bp are not counted. |
| FN | False negative: a truth SV with no matching call. |
| Precision | TP-comp / (TP-comp + FP): the share of calls that are real. |
| Recall | TP-base / (TP-base + FN): the share of truth SVs found. |
| F1 | The harmonic mean of precision and recall. |
| Macro-F1 (type × size) | The mean F1 over the 12 bins of {DEL, INS, INV} × {50–300 bp, 300 bp–1 kb, 1–5 kb, ≥ 5 kb}. A bin counts once it holds any truth or calls. 40% of the composite. |
| F1-rare | F1 on SVs within 500 bp of a Mendelian gene or a ClinVar P/LP breakpoint. 30%. |
| F1-difficult | F1 on SVs within 100 bp of GIAB difficult regions. 15%. |
| F1-gt | Genotype-aware F1: a TP counts only if its genotype is right; otherwise it becomes both an FN and an FP. 15%. |
| GT concordance | The share of TPs with the correct genotype (reported, not in the composite). |
| Strata | The labelled groups scores are split into: the 12 type × size bins, `rare`, `difficult`, and `all`. Truth is labelled for recall, calls for precision. |
| `counts[window, stratum, 6]` | The stored counts: TP-base, FN, TP-comp, FP, and the genotype-correct TP-base and TP-comp, per window and stratum. The window is the unit the bootstrap resamples. |
| `sizemin` (50) | Minimum truth SV size, and minimum size for an unmatched call to count as FP. |
| `sizefilt` (30) | Minimum call size considered for matching. Equals `DVSpec.min_len`. |
| `refdist` (500) | Maximum distance in bp between a call and a truth SV. |
| `pctsize` (0.7) | Minimum size similarity: the smaller size divided by the larger. |
| `pctovl` (0) | Minimum reciprocal overlap; 0 means overlap is scored but not required. |
| `pctseq` (0) | Sequence-similarity check; 0 means it is off, so matching uses position and size only. |
| `--pick single` | Each call and each truth SV can be matched at most once. |
| `dup-to-ins` | DUP calls and truth are treated as INS. |
| `typeignore` (false) | When false, a call must have the same SV type as the truth it matches. |
| `pass_only` | Only calls with FILTER `PASS` or `.` are scored. |
| Size similarity / reciprocal overlap | The two quantities combined into the pair score `(sizesim + overlap) / 3 × 100` that ranks candidate pairs. |
| `ScoreWeights` | The composite weights above (0.40 / 0.30 / 0.15 / 0.15). |
| `MatchParams` | The matching settings above. |
| `vs_king_pct` | Leaderboard column: a model's composite as a percentage of the king's composite on the same task. |
| `vs_base_pct` | Leaderboard column: a model's composite as a percentage of stock DeepVariant's composite on the same task (188% = 1.88× base). |

## Bittensor and chain

NIOME runs as subnet 55 on Bittensor's finney network; the chain carries miners' commitments and validators' weights, and everything else stays off-chain.

| Term | Meaning |
| --- | --- |
| Bittensor | The blockchain network that hosts subnets and pays emissions to miners and validators. |
| Subnet | One independent incentive market on Bittensor; NIOME is one. |
| netuid | A subnet's number on the chain. NIOME is 55. |
| finney | Bittensor's main network (the default `--network`); `test` is the testnet. |
| Subtensor | The Bittensor chain node software that the CLIs connect to. |
| Block | One chain step, about 12 s. Epochs, closes and seeds are counted in blocks. |
| Block hash | A block's unique identifier, unknowable before the block exists. The seed block's hash seeds the task. |
| Wallet | A Bittensor key pair set, chosen with `--wallet.name` (coldkey) and `--wallet.hotkey`. |
| Coldkey | The owner key that holds funds and controls hotkeys. Not used by NIOME commands day to day. |
| Hotkey | The key a miner or validator signs with. Commitments, envelopes and weights are all keyed by hotkey. |
| ss58 | The address format hotkeys are written in. |
| UID | A registration slot number in a subnet. Weights are set on UIDs, but NIOME maps from hotkeys only at set time, so a recycled UID earns nothing. |
| Registration / deregistration | Taking a UID slot / losing it. A king whose hotkey deregisters becomes invalid and loses the crown. |
| Neuron | A registered miner or validator (one UID). |
| Metagraph | The subnet's current list of neurons with their hotkeys, stake and permits. |
| Validator permit | The chain flag that lets a neuron set weights. Only permitted validators' envelope keys are sealed to. |
| Stake | Tokens bonded to a hotkey; it decides validator permits and influence. |
| Channel commitment (`SetChannelCommitment`) | A short string a hotkey stores on chain per channel. Miners use channel 0 for `svs3` commitments. |
| Weights (`SetWeights`) | Each validator's vector of scores over UIDs. It decides how emissions are split. Re-asserted every 360 blocks (about 72 min). |
| Emission / incentive | The tokens a miner earns from validators' weights. |
| Yuma consensus | Bittensor's rule for combining validators' weights; validators that disagree with the majority are down-weighted. |
| Owner UID / owner hotkey | UID 119, the subnet owner. It owns the genesis king and receives burned weight. |
| Burn | Weight sent to the owner instead of a miner: all of it while base is king, plus any share no runner-up qualifies for. |
| `king_share` | The king's share of weight. Default 1.0, i.e. winner-take-all. |
| Runner-up | A non-king model above stock DeepVariant's score. Paid only if `max_runners_up` > 0 (default 0). |
| `runner_up_decay` | Each next runner-up gets this fraction (0.5) of the previous one's share. |
| `mechid` | Mechanism id within a subnet (default 0); part of where channel commitments are stored. |
| At-block read | Reading chain state as of a past block (`close − 1`) rather than the head, so all validators agree. |
| MockChain | A JSON-file stand-in for the chain, used with `--mock` and by `run_local_epoch.py`. |

## Tools, config and environment variables

The repo ships four CLIs, a handful of scripts, and five spec classes whose values define the protocol; [tools.md](tools.md) lists every flag.

| Term | Kind | Meaning |
| --- | --- | --- |
| `niome-miner` | CLI | Miner commands: `export-base`, `pack`, `validate`, `eval`, `seal`, `submit`, `status`. |
| `niome-validator` | CLI | The long-running validator loop: polls the chain, runs epochs, sets weights. |
| `niome-task` | CLI | Builds one task directory from a seed string. |
| `niome-score` | CLI | Scores a calls VCF against a task's private truth. |
| `scripts/finetune_dv.py` | Script | The reference training recipe: `examples`, `train`, `pack`. |
| `scripts/benchmark.py` | Script | Offline multi-task paired bootstrap of models against stock DeepVariant; reports `would_dethrone`. |
| `scripts/run_local_epoch.py` | Script | Two full epochs on MockChain with real DeepVariant; prints `LOCAL_EPOCH_OK`. |
| `scripts/build_resources.py` | Script | Downloads and builds `resources/` (with `--with-reference`, the 0.9 GB GRCh38). |
| `scripts/deepvariant/pull_image.py` | Script | Pulls the DeepVariant image into a rootfs without Docker. |
| `train-<i>` / `bench-<i>` | Seed names | Seed prefixes for training and benchmark tasks, kept apart from validators' block-hash seeds. |
| `work/` | Directory | Git-ignored scratch output: tasks, benchmarks, training runs. |
| `PROTOCOL_VERSION` | Constant | Currently 3. Must be bumped by any change to the specs, resource pins, minimap2 or the DeepVariant image. |
| `RESOURCE_SHA256` | Constant | Pinned hashes of the reference, its indexes, the GIAB difficult BED, the Mendelian gene BED and the ClinVar SV table. Checked at validator start-up. |
| `MINIMAP2_VERSION` | Constant | `2.28-r1209`; any other build is refused. |
| `Config` | Spec | The bundle of all specs below plus file paths; overridable with `--config cfg.json` (all validators must match). |
| `EpochSpec` | Spec | Epoch timing, margin, bootstrap, weights and copy-check settings (`epoch_blocks`, `margin`, `king_share`, `copy_cosine`, …). |
| `TaskSpec` | Spec | How tasks are generated: windows, SV mix, sizes, reads, error rates. |
| `MatchParams` | Spec | truvari-style matching settings (`refdist`, `pctsize`, `sizemin`, …). |
| `ScoreWeights` | Spec | Composite weights (0.40 / 0.30 / 0.15 / 0.15). |
| `DVSpec` | Spec | DeepVariant runtime: backend, rootfs, image digest, batch size, `min_len`, timeout. |
| `--mock` | Flag | Use MockChain instead of the real chain; also allows `file://` envelope URLs. |
| `--config` | Flag | JSON overrides for the specs. |
| `NIOME_DV_ROOT` | Env var | DeepVariant rootfs path. Defaults differ between files (`/opt/dv-root` vs `/agent/dv-root`), so set it explicitly. |
| `NIOME_KEY_SOURCES` | Env var | Comma-separated validator key-source URLs, used by `seal` and validators. |
| `NIOME_MINIMAP2` | Env var | Path to the minimap2 binary (default `tools/minimap2-2.28_x64-linux/minimap2`). |
| `NIOME_RESOURCES` | Env var | Resources directory (default `<repo>/resources`). |
| `NIOME_REF` | Env var | Reference path for `run_bench.sh`. |
| `NIOME_SLOW` | Env var | Set to 1 to also run the real-DeepVariant tests. |
