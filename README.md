# NIOME subnet

A Bittensor subnet (netuid 2 on our localnet, SN55 workspace) where miners compete to improve
**rare-disease variant calling**. Miners submit fine-tuned **DeepVariant 1.6.1 model weights**. The subnet
owner runs them on simulated patient genomes, scores them, and turns the scores into on-chain weights.

| Role | What it does | Guide |
|---|---|---|
| Owner | Runs rounds, checks payments, evaluates models, publishes the weight vector | [docs/owner.md](docs/owner.md) |
| Miner | Trains a checkpoint, pays the round fee, commits it on chain | [docs/miner.md](docs/miner.md) |
| Validator | Copies the owner's signed weight vector onto the chain | [docs/validator.md](docs/validator.md) |

The scientific task is described in [docs/task_rd_variant_calling.md](docs/task_rd_variant_calling.md).


### Inside `niome-subnet/`

```
niome_subnet/
├── cli/          `niome` commands: main, miner, validator, owner/*
├── core/         chain access, commitment codec, payments, rounds, weights, bundle, crypto, Hugging Face
├── owner/        round service, chain watcher, job worker, gates, weight setter, HTTP API, SQLite
├── miner/        bundle building and the pay → commit flow
├── validator/    weight copier
├── tasks/        task adapters: `mock` and `uc04_v060` (Docker sandbox)
config/           subnet.local.yaml, mock_scores.yaml, uc04sim round configs (git-ignored)
scripts/          localnet, end-to-end test, reference download
tests/            pytest suite
```

## How it works

```
 Miner                        Chain                          Owner node
   │                            │                                │  create round, prepare patients
   │◄──────────── round contract (owner HTTP API) ───────────────┤  open commit window
   │  encrypt bundle → upload to Hugging Face                    │
   ├── pay fee (TAO transfer) ──►│──── watcher records it ──────►│
   ├── commit hash + repo id ───►│──── watcher records it ──────►│
   │                            │                                │  deadline: verify payments,
   │                            │                                │  fetch, decrypt, validate, gate
   │                            │                                │  run DeepVariant, score
   │                            │◄── set weights (owner) ────────┤  sign weight vector
 Validator ◄────────────── signed weight vector (HTTP) ──────────┤
   └── set weights ────────────►│
```

### Round phases

```
created ──► open ──► verified ──► evaluated ──► scored ──► closed ──► (published)
   └─────────┴──────────┴────────────┴──► cancelled
```

| Phase | Meaning |
|---|---|
| `created` | Contract fixed; test patients and baselines are being prepared |
| `open` | Miners pay and commit until `commit_deadline` (a block number) |
| `verified` | Payments checked; bundles downloaded, decrypted and validated |
| `evaluated` | Duplicate gates applied; accepted models run on the patients |
| `scored` | Winners chosen; weight vector stored |
| `closed` | Round finished; publishing makes the results public |

### Tracks

| Track | Reads | DeepVariant model | Share (local config) |
|---|---|---|---|
| `short_read` | Illumina | `WGS` | 0.5 |
| `long_read` | Oxford Nanopore R10 | `ONT_R104` (+ Sniffles2 deletions) | 0.5 |

Without a config value the shares are 0.2 and 0.8.

### Who gets the weight

One **king** for the whole subnet, chosen on a weighted total over the tracks:
`total = short_read share × short_read final + long_read share × long_read final` (the round's track shares).

1. A model is eligible if it passes the gates on every track, scores no lower than stock DeepVariant on any
   track, and its total beats the stock total.
2. A standing king keeps the crown unless a challenger's total beats the king's by more than `mu`
   (0.01 locally). Among several such challengers the highest total wins; an exact tie goes to the earlier commit.
3. A round with no new king keeps the current king. A king does not expire.
4. The king takes the whole weight. Before there is any king, everything is burned to the owner hotkey.

### Protections

- **Sealed bundles.** Each round has its own encryption key, signed by the owner hotkey.
- **Commit hash.** `sha256(bundle_hash ‖ hotkey ‖ nonce)` is on chain, so a copied repo fails.
- **Copy gates.** Stock weights and near-copies of earlier models are rejected.
- **Sandbox.** Miner weights run in Docker with no network, a non-root user and a read-only root filesystem.


## Configuration

Precedence: **command flag > environment variable > config file > built-in default**.
`niome config show` prints each value and where it came from.

The config file is `--config`, else `NIOME_CONFIG`, else `~/.niome/config.yaml`, else `config/subnet.yaml`.
`config/subnet.local.yaml` is **not** picked up automatically.

| Environment variable | Setting |
|---|---|
| `NIOME_CONFIG` | config file |
| `BT_NETWORK` | `finney`, `test`, `local` or `ws://…` |
| `NIOME_NETUID` | subnet id |
| `BT_WALLET`, `BT_WALLET_HOTKEY`, `BT_WALLET_PATH` | wallet |
| `NIOME_API` | owner API URL |
| `NIOME_HOME` | state folder |
| `HF_TOKEN` | miner's Hugging Face upload token |

`wallet.path` in the local config is `../niome-wallets`, resolved against the **current directory**, not the
config file. Run from `niome-subnet/`.

## CLI conventions

Global options work anywhere on the line: `--json`, `--yes`, `--dry-run`, `-v`, `-q`, `-w`, `-H`, `--netuid`.
Chain writes show a plan and ask for confirmation; without a terminal pass `--yes`.

| Exit code | Meaning |
|---|---|
| 0 | success |
| 1 | unexpected error |
| 2 | usage or configuration error |
| 3 | not ready yet, run again later |
| 4 | rejected |
| 5 | chain failure |
| 6 | declined at the prompt |

