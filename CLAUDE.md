# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

NIOME is a Bittensor subnet where miners submit fine-tuned DeepVariant 1.6.1 weights for rare-disease variant
calling. The subnet owner evaluates them in rounds and signs a weight vector; validators copy that vector on chain.
One package, `niome_subnet`, and one CLI, `niome`, serve all three roles. Role guides are in `docs/`.

## Commands

Scripts hard-code `.venv/` in the repo root, so create the environment there:

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[owner,dev]'

.venv/bin/python -m pytest                                   # all tests (no chain, Docker or GPU needed)
.venv/bin/python -m pytest tests/test_codec.py               # one file
.venv/bin/python -m pytest tests/test_jobs.py -k prepare     # by name

scripts/localnet_up.sh                 # subtensor localnet in Docker (0.25 s blocks); --down stops it
.venv/bin/python scripts/localnet_setup.py --help    # wallets, subnet, registrations; localnet only
scripts/e2e_localnet.sh                # full round on the localnet, commit-reveal off and then on

export NIOME_CONFIG=config/subnet.local.yaml
niome config show                      # every value and where it came from
niome owner serve all -w owner -v      # API, watcher, worker, weight setter, auto-advance
```

No linter or formatter is configured.

### Known gaps in this checkout

- `tests/conftest.py` is missing. It should define `NETUID`, `TAO` and fixtures such as `world` (built on
  `tests/fakechain.py`). Without it 11 test modules fail at import, which stops a plain `pytest` run, and part of
  `test_api_guards.py` errors. Use `--continue-on-collection-errors` to run the rest.
- `test_jobs.py::test_the_tracks_prepare_in_parallel_with_the_default_slots` fails: it expects both tracks to prepare
  in parallel, but `owner.worker.prepare_slots` defaults to 1 in `config.py`.
- `config/` is git-ignored, so the `config/*` files the docs mention are not in a fresh clone.
- `uc04sim-sv-windows.patch` and the README's "SDK notes" and image-build sections are referenced in code but absent.

## Architecture

### Layering

- `core/` is domain logic shared by all roles. `core/chain.py` is the **only** module that imports `bittensor`;
  everything else uses its `Chain` protocol and plain dataclasses, and tests inject `tests/fakechain.py`. Its
  docstring records the SDK quirks to know before changing chain code.
- `core/rounds.py`, `core/payments.py` and `core/weights.py` are pure logic with no I/O (phases, payment checks,
  king selection).
- `tasks/base.py` defines the `TaskAdapter` protocol, the core's only view of the science. `mock` takes scores from a
  YAML file; `uc04_v060` runs the real pipeline. Containers go through `tasks/runner.py` (`DockerRunner`), which tests
  replace with `tests/fakerunner.py`. `uc04_v060/dv_tools.py` runs inside the DeepVariant image (Python 3.8) and must
  not import `niome_subnet`.
- CLI commands are thin wrappers over services: `OwnerService`, `MinerService`, `Copier`.

### Owner node

`owner/service.py` holds the round state machine:
`created → open → verified → evaluated → scored → closed`, then published. The CLI, `serve all` (through `advance`)
and tests call the same step methods.

- Steps are idempotent: a phase already passed returns `changed: false`. A step that cannot finish yet raises
  `NotReady` (exit code 3) and is called again later. Keep this contract when editing steps.
- Long work is queued in the SQLite `jobs` table (`owner/jobs.py`: prepare, baseline, fetch, validate, run). One worker
  per database, enforced with a file lock. `owner.worker.mode: inline` or `--wait` runs due jobs inside the step.
- `Jobs` methods and job DB writes belong on the event loop thread; blocking work goes through `asyncio.to_thread`.
- The database separates what the chain said (`extrinsics`, `payments`, `chain_commitments`, `watcher_state`) from what
  the owner decided (`rounds`, `commitments`, `evaluations`, `champions`, ...).
- Nodes prune state after ~256 blocks and keep only the latest commitment per hotkey, so the watcher's tables are the
  only payment and commitment history. Verification reads them, not the chain.
- A round is tied to the adapter version it was created with, so changing an adapter's `version` affects live rounds.

### Submission path (spans miner, chain and owner)

1. `miner/submit.py` packs a deterministic tar (`core/bundle.py`), encrypts it to the round key (`core/crypto.py`),
   uploads it to a public Hugging Face repo (`core/hf.py`), pays the fee, then commits an `n2|...` payload
   (`core/codec.py`). Progress is saved after each step so that a re-run never pays twice.
2. The watcher records the payment and commitment. After the deadline, `verify_round` checks payments and
   `owner/intake.py` downloads, decrypts and checks the bundle against the on-chain hash and hotkey.
3. `owner/gates.py` rejects copies of stock or earlier models, using sketches salted with an owner secret.
4. The adapter runs and scores the models, `core/weights.py` picks the king, and `owner/weight_setter.py` signs the
   vector. `validator/copier.py` verifies it and sets the same weights.

Without a bundle round (the mock adapter's default), the commit is `n1|...` and only a file hash is submitted.

### Invariants

- The task seed is created only after `verify`, so no evaluation data exists while miners can still commit.
- Chain payloads, bundles, checkpoints and container outputs are untrusted. They go through strict parsers
  (`codec.decode`, `bundle.read_bundle`, `vcf.accept_vcf`, `similarity.read_dump`); do not bypass or loosen them.
- Miner fault and owner fault stay separate: `IntakeError` (`BUNDLE_*`) rejects the submission, while owner-side
  failures such as `OSError` propagate and must not count against the miner.
- A payment reference belongs to the first commit that names it (`select_submissions`).
- Miners take the fee address and maximum fee from their own config, never from the owner API alone.

## Conventions

- Raise `NiomeError` subclasses from `errors.py` with a stable code; the subclass sets the CLI exit code (table in the
  README).
- With `--json`, stdout carries exactly one object with a `schema` field. Logs and prompts go to stderr.
- Config precedence is flag > environment > file > `DEFAULTS` in `config.py`. `config/subnet.local.yaml` is not loaded
  automatically. `wallet.path` resolves against the current directory, so run from the repo root.
- Local config values differ from the defaults (for example track shares 0.5/0.5 against 0.2/0.8, and `mu` 0.01 against
  0.05).
- Module docstrings are the detailed design notes; read them first and update them with the code. References like
  "doc §5" or "plan §G" point to design documents that are not in this repo.
- `docs/miner.md` says an overlapping confidence interval favours the earlier commit. The code does not do this: a
  challenger must beat the king by more than `mu`, and only an exact tie goes to the earlier commit.
