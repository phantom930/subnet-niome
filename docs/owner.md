# Owner guide

The owner is the subnet's referee. It runs the rounds, records payments and commitments, evaluates the
submitted models and publishes the weight vector. There is one owner node per subnet, and it must use the
subnet owner's wallet.

Overview of the system: [../README.md](../README.md).

## The services

`niome owner serve all` runs everything in one process. Each part can also run alone.

| Service | Command | Does |
|---|---|---|
| API | `serve api` | Round contracts, payments, precheck, weight vector, results (default `127.0.0.1:8055`) |
| Watcher | `serve watcher` | Follows finalized blocks and records fee transfers and commitments |
| Worker | `serve worker` | Prepares patients, computes baselines, fetches, validates and runs models. One per database |
| Weight setter | `serve weights` | Signs the weight vector and sets it on chain |
| Auto-advance | part of `serve all` | Moves the current round to its next phase when ready |

The watcher matters most for uptime: the chain keeps only the latest commitment per hotkey and prunes old state
(~256 blocks), so blocks the watcher misses for too long are lost. They are recorded in the `watcher_gaps` table.

## One-time setup

1. **Install** (from `niome-subnet/`):
   ```bash
   .venv/bin/pip install -e '.[owner,dev]' && source .venv/bin/activate
   ```
2. **Reference genome** (~11 GB):
   ```bash
   scripts/get_reference.sh
   ```
   It always downloads to `/data/uc04/grch38`; the `TARGET_DIR` argument in its header comment is ignored.
3. **Docker images:** `google/deepvariant:1.6.1` and the uc04sim image named in `task.images.uc04sim`. The adapter never pulls; both must already be on the host.
4. **Round configs:** `config/short_read.json` and `config/long_read.json`. They point at the uc04sim catalogue
   under `/data/uc04/src-dcfa7d2/`. Both are development rounds with a fixed, non-secret seed. A paid round must
   use a config without `dev_master_seed`.
5. **Config and check:**
   ```bash
   export NIOME_CONFIG=config/subnet.local.yaml
   niome config validate
   niome owner adapter show
   ```
6. **Optional dry test of the real pipeline** (takes hours the first time):
   ```bash
   niome owner adapter test --track short_read --work /data/uc04/adapter-test
   ```

### Settings you will change

| Key | Meaning | Local value |
|---|---|---|
| `fee_tao`, `target` | Submission fee and receiving address | `1.0`, owner coldkey |
| `rounds.commit_blocks` | Length of the commit window | 10000 (~42 min at 0.25 s, ~33 h at 12 s) |
| `rounds.auto_create` | Create the next round after a close | `false` |
| `rounds.max_evaluated` | Cap on evaluated submissions (0 = none) | 0 |
| `weights.tracks`, `weights.mu` | Track shares in the total score, king margin | 0.5/0.5, 0.01 |
| `task.adapter` | `mock` or `uc04_v060` | `uc04_v060` |
| `task.limits` | CPU, memory and timeout per container | 8 CPUs, 32g, 1800 s |
| `owner.api_host` | Set to a public address so remote miners and validators can reach the API | `127.0.0.1` |

## Running a round

### Automatic

Terminal 1:

```bash
niome owner serve all -w owner -v
```

Terminal 2:

```bash
niome owner round create
niome owner round status
```

`serve all` opens the created round and drives it to closed and published. With
`auto_create: false` (the local config) you run `round create` for every round.

### By hand

```bash
niome owner round create            # round key (no seed, no patient data yet)
niome owner round open               # start the commit window
niome owner round verify --wait      # after the deadline: payments, bundles
niome owner eval run --wait          # round seed, prepare patients and baselines, duplicate gates, run models
niome owner score --dry-run          # preview the winners
niome owner score
niome owner round close
niome owner publish                  # results public, round key destroyed (cannot be undone)
niome owner weights preview -w owner
niome owner weights set -w owner
```

Each step is safe to repeat. Exit code 3 means "not ready yet, run it again later".

## Watching and fixing

| Task | Command |
|---|---|
| Round phase and history | `niome owner round status` / `round list` |
| Submissions and rejection reasons | `niome owner submissions list` / `show <hotkey>` |
| Re-check one submission | `niome owner submissions reverify <hotkey>` |
| Payments | `niome owner payments list [--unused]` |
| Jobs and errors | `niome owner eval list --status failed` / `eval show <job>` |
| Retry a failed job | `niome owner eval retry <job>` (after fixing the cause) |
| Re-run failed preparation | `niome owner round prepare` |
| Give miners more time | `niome owner round extend --blocks N --reason "..."` |
| Abandon a round | `niome owner round cancel --reason "..."` (paid fees carry over; cannot be undone) |

`extend` works only while the deadline has not been reached. `cancel` works only before a round is scored.

A round is tied to the adapter version it was created with. Finish or cancel it before changing the adapter.


## Evaluation and rejection

- Each model runs on the same DeepVariant examples as the stock baseline, then uc04sim scores the calls.
- `reward_over_baseline = max(0, final − baseline)`. The baseline is `baseline` for short reads and
  `baseline_sv` for long reads.
- Gate results: `DUPLICATE_STOCK`, `DUPLICATE_EARLIER`, `OVER_CAP`.
- Payment rejections start with `PAYMENT_`, bundle rejections with `BUNDLE_`, invalid weights with
  `VALIDATION_FAILED`.
- A payment belongs to the first commit that names it. A hotkey's latest commit with a new payment counts.

## HTTP API

| Route | Purpose |
|---|---|
| `GET /v1/health` | liveness |
| `GET /v1/rounds`, `/v1/rounds/current`, `/v1/rounds/{id}` | round contracts |
| `GET /v1/submissions/{round}/{hotkey}` | one submission's status |
| `POST /v1/submissions/precheck` | would this commit pass? |
| `GET /v1/payments` | recorded fee payments |
| `GET /v1/weights/latest` | signed weight vector |
| `GET /v1/rounds/{id}/results`, `/v1/leaderboard` | published rounds only |
