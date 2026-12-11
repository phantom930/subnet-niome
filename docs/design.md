# Design

## Why fine-tuned DeepVariant

v2 let miners ship any allowlisted architecture behind a validator-owned harness. Since v3 the
architecture is fixed to DeepVariant 1.10.0's WGS InceptionV3. Miners compete only on **weights**. This
buys three things:

- **A credible baseline and genesis king.** Stock DeepVariant is the standard short-read caller,
  and every challenger is measured against it on the same task.
- **No miner code and no miner graph.** Validators rebuild the network from the pinned image's own
  `keras_modeling` and assign tensors. That closes the main code-execution and denial-of-service
  surface. Validation is plain numpy on `.npy` arrays with `allow_pickle=False`.
- **Shared candidates.** `make_examples` runs once per sample of the task, and each extra model costs only
  `call_variants` plus the VCF step (about 30 s on a 24-window `sv` task).

Stock DeepVariant only proposes CIGAR-level indels (roughly up to 300 bp), which put a hard ceiling
on any weights. For the `sv` component, protocol v4 lifts it without touching the model or its image
format. The task builder writes the candidate set itself (every planted SV as an exact allele plus hard
near-miss and phantom decoys, `components/sv/genome/decoys.py`), and `make_examples` imports it. The model
still only genotypes standard pileup images, and it scores by rejecting the decoys
([benchmark.md](benchmark.md) §1.5). The `rd` component (protocol v6, the default) uses DeepVariant's own
candidates (call mode `standard`) on real reads.

## Epochs

- Periodic epochs of 2–3 days are the only format. A long epoch makes the large DeepVariant runs
  affordable and gives miners time to train.
- The v2 FIFO realtime queue was removed. It multiplied validator work, needed a confirmation
  rule to resist noise, and its weights could not be computed from chain data alone. It is still
  in git history.
- Entrants are read at the close block, and the task seed comes from a block after close, so
  submissions are frozen before anyone knows the task.

## Privacy

- Submissions are public only as (hotkey, commit block, model hash). The submissions list is
  published before scoring.
- Weights travel sealed to validator keys and are decrypted to 0600 files in a private
  directory. They are deleted when the epoch ends.
- Only the king's weights are published (`kings/<hash>.npz`, tensors only), and only after it wins.
- Validators necessarily see what they score. Privacy protects models from other miners and the
  public until they are crowned, not from validators.

## Copy control

| attack | defence |
|---|---|
| re-upload stock DeepVariant | `base-copy` (global delta < 1e-4) |
| re-upload a published king under another hotkey | `duplicate`; the defending king always keeps priority, so a thief who commits the hash earlier gets nothing (C3) |
| king re-perturbation (noise, small extra steps from the king) | `near-copy`: per-tensor-normalised delta sketch cosine ≥ 0.99 (`copy_cosine`) vs the defending king and the last 8 kings |
| permute or rescale channels to evade the cosine | the per-tensor relative delta cap (1.0) makes such bundles `invalid` |
| same output, different weights | `copy-output` |
| farming runner-up weight with near-base models | runners-up are paid only above base DeepVariant's score; near-base models are `base-copy` |

## Task source and trust

- **Owner-built, publicly auditable.** Since protocol v6 only the owner's validator builds the task and
  scores; followers copy its on-chain weights. The task is still deterministic from the seed: the epoch
  board publishes the task digest, component, version and params hash, so anyone with the pinned inputs can
  rebuild it and check. Inputs are pinned: resource sha256s (`config.RESOURCE_SHA256`, `rd/component.py::PINS`),
  minimap2 2.28-r1209, and the DeepVariant image digest. Because the seed is public after close, anyone can
  rebuild the truth set, but submissions are already frozen by then.

## Known limitations

- **Headroom:** weight-only fine-tuning cannot call SVs that DeepVariant never generates as
  candidates (most ≥ 300 bp, all INV).
- **Cross-CPU determinism:** validators on different CPU classes can differ in the last bits of
  TF float math. The margin and bootstrap absorb this, but exact VCF identity across
  heterogeneous hardware is not guaranteed.
- **Single evaluator:** miners seal to the owner's key only, and followers trust the owner's weight row.
  Correctness can be audited after the fact (deterministic task and published digests), but not enforced
  by independent re-scoring.
- **Unsigned public output:** leaderboards are not signed. King bundles can be checked against the
  on-chain hash.
- **Untested:** the docker backend (no Docker here), chain writes (`SetChannelCommitment`,
  `SetWeights`, no funded wallet), and bittensor at-block reads (`SyncClient.at`). Head reads
  were exercised against finney in v2.
- **Simulation (`sv`):** idealised reads and windows-only alignment make absolute scores optimistic,
  especially in difficult regions. `rd` uses real 1000 Genomes reads with planted alleles instead.

See also the [docs index](README.md).
