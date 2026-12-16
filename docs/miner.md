# Miner guide

You compete by submitting **better DeepVariant 1.6.1 weights** than the baseline. You do not write a pipeline:
candidate finding, read processing and output are fixed and the same for everyone. You do not run a server
either. You train, upload, pay and commit.

Read the task first: [task_rd_variant_calling.md](task_rd_variant_calling.md).

## What you need

- A wallet whose hotkey is registered on the subnet, with free (unstaked) TAO in the coldkey for the fee
- A Hugging Face account and a token with write access (`HF_TOKEN` or `hf auth login`)
- Docker with `google/deepvariant:1.6.1`, if you start from the stock checkpoint
- A way to train DeepVariant checkpoints (this repo contains no training code)

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -e . && source .venv/bin/activate
```

`miner.yaml` (get `target`, `owner_hotkey`, `netuid` and the API URL from the subnet owner):

```yaml
network: local
netuid: 2
fee_tao: "1.0"              # the most you will pay; a round asking more is refused
target: <fee address>
owner_hotkey: <owner hotkey>
api_url: http://127.0.0.1:8055
wallet: {name: minerA, hotkey: default, path: ../niome-wallets}
```

```bash
export NIOME_CONFIG=miner.yaml
btcli subnets register --netuid 2 -n local -w minerA -H default --wallet-path ../niome-wallets   # once
niome round show                      # phase, deadline, fee, tracks
```

On our localnet, `scripts/localnet_setup.py` already funds and registers `minerA`, `minerB` and `minerC`.

On **live SN55 (finney, netuid 55)** use these instead, and set the API URL to the owner's public endpoint:

```yaml
network: finney
netuid: 55
api_url: https://niome-leaderboard.genomes.io/api
```

The same value can be given on the command line (`--api https://niome-leaderboard.genomes.io/api`) or in the environment (`NIOME_API=https://niome-leaderboard.genomes.io/api`). The client appends `/v1/...` to it, so the path on the wire is `/api/v1/...`.

## Submitting

### 1. Start a bundle

```bash
niome miner bundle init my-model --stock              # both tracks
niome miner bundle init my-model --track short_read   # or one track
```

This creates:

```
my-model/
├── manifest.json                              your hotkey and a random nonce
├── short_read/model.ckpt.data-00000-of-00001
├── short_read/model.ckpt.index
├── long_read/model.ckpt.data-00000-of-00001
└── long_read/model.ckpt.index
```

Leaving a track out means you do not compete for its share.

### 2. Train

Replace the checkpoint files with your own. They must have exactly the shape of that track's DeepVariant network.

**Unchanged stock weights are rejected** (`DUPLICATE_STOCK`), and so are near-copies of earlier models
(`DUPLICATE_EARLIER`).

### 3. Check

```bash
niome miner bundle check my-model
```

The bundle limit is 512 MiB.

### 4. Submit

```bash
niome miner submit my-model --repo <user>/<repo> --dry-run   # preview
niome miner submit my-model --repo <user>/<repo>
```

`submit` packs the bundle, encrypts it to the round's key, uploads it to your public repo, checks that the owner
can read it, pays the fee and commits on chain. It asks before paying and committing.

It can be re-run after any failure. It records its progress and never pays twice.

The repo must be **public**. The file is encrypted, so only the owner can read it. Keep it there until the round
is verified.

### 5. Follow up

```bash
niome miner status       # your commitment, payment check, evaluation
niome miner results      # the latest closed, published round
```

## Separate steps

```bash
niome miner bundle pack my-model -o b.tar
niome miner bundle upload b.tar --repo <user>/<repo>
niome miner pay
niome miner commit b.tar
```

## Rules to know

- **One payment, one submission.** A payment is bound to the first commit that names it. To submit a different
  model in the same round, pay again: `niome miner commit b.tar --pay-ref <block>-<xt> --repo <user>/<repo>`.
- **Moving the file is free.** The same bundle and payment with a new `--repo` is allowed until the deadline plus
  100 blocks of grace.
- **Commit early.** A commit is refused when fewer than 4 blocks remain, and one that lands after the deadline
  does not count. Earlier commits also win ties: if your confidence interval overlaps a later model's, you win.
- **Pay from the coldkey that owns the hotkey**, from free balance, inside the round's window.
- If a round is cancelled, your fee carries over to the next one.

## How you are scored

A test patient is a public 1000 Genomes individual with disease variants written into the reads. A variant
counts only if **position, alleles and copy number** are all right, and a patient is solved only if all its
disease variants are.

Hard areas worth training for: low coverage, genes with a near-identical copy, telling one copy from two
(including opposite a deletion), and staying silent where there is nothing.

Your score is the weighted total over both tracks (`total = share × final`, summed). To become king you must
not score below stock DeepVariant on any track, beat the stock total, and beat the current king's total by more
than `mu` (0.01 locally). The king takes the whole weight and keeps it until someone beats it.

## Troubleshooting

| Message | What to do |
|---|---|
| `INSUFFICIENT_BALANCE` | Unstake; the fee is paid from free TAO only |
| `PAYMENT_IN_FLIGHT` | Wait for the block it names, then re-run. Do not pay by hand |
| `TARGET_MISMATCH` | Your `target` differs from the round's. Verify the address with the owner |
| `FEE_ABOVE_CONFIG` | Raise `fee_tao` if the new fee is correct |
| `ROUND_KEY_NOT_SIGNED` / `OWNER_MISMATCH` | Check `api_url`, `owner_hotkey`, `netuid` |
| `BUNDLE_HOTKEY_MISMATCH` | The manifest names another wallet; init again with this one |
| `BUNDLE_NOT_READABLE` | Make the repo public |
| `NOT_REGISTERED` | Register your hotkey on the subnet |
| `LIMIT_EXCEEDED` | Commitment quota used up; re-run next tempo |

Progress is kept in `<home>/miner/<netuid>/<round>/<hotkey>.json` (`home` defaults to `~/.niome`). Do not delete
it in the middle of a submission.
