# Validator guide

A NIOME validator does **not** evaluate models. The owner does the evaluation and signs a weight vector; the
validator verifies it and sets the same weights on chain. It needs no GPU, Docker, reference data or miner
models.

## What happens on each pass

1. Fetch `GET /v1/weights/latest` from the owner API.
2. Check the signature against the configured `owner_hotkey`, which must also be the subnet owner on chain.
3. Reject a wrong netuid or mechid, an older sequence number, or a stale or expired vector.
4. Map hotkeys to UIDs. Unregistered hotkeys go to the burn UID (the owner's).
5. Set weights, at most once per interval and never inside the chain's rate limit.

If the vector cannot be accepted, the validator **re-sets the last good one**. It burns only if it has never
accepted any.

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -e . && source .venv/bin/activate
```

`validator.yaml`:

```yaml
network: local
netuid: 2
owner_hotkey: <owner hotkey>     # get this from a trusted source: it is what you trust
api_url: http://127.0.0.1:8055
wallet: {name: validator, hotkey: default, path: ../niome-wallets}
validator:
  max_staleness_blocks: 600
  poll_seconds: 2.0
```

Register the hotkey and stake enough to be allowed to set weights:

```bash
export NIOME_CONFIG=validator.yaml
btcli subnets register --netuid 2 -n local -w validator -H default --wallet-path ../niome-wallets
btcli tx add-stake --netuid 2 --amount-tao <TAO> -n local -w validator -H default --wallet-path ../niome-wallets
```

On our localnet, `scripts/localnet_setup.py` already does both for the `validator` wallet.

## Running

Check before writing anything:

```bash
niome validator fetch            # verify the current vector
niome validator once --dry-run   # show the weights that would be set
```

Then run the loop:

```bash
niome validator run -v
```

`run` stays in the foreground and stops cleanly on SIGTERM, so it can run under systemd or pm2. For cron, use
`niome validator once --yes`.

## Monitoring

| Command | Shows |
|---|---|
| `niome validator status` | API reachable, last accepted vector, staleness, your last set |
| `niome validator diff` | Your weight row on chain compared with the owner's current vector |

With commit-reveal on, the chain row updates only after the reveal, so `diff` can differ for a while.

## Troubleshooting

| Reason | Meaning and fix |
|---|---|
| `API_UNREACHABLE` | Check `api_url` and that the owner API is running |
| `BAD_SIGNATURE`, `OWNER_MISMATCH` | Check `owner_hotkey`. Do not work around it |
| `WRONG_NETUID` | `netuid` or `mechid` differs from the owner's |
| `STALE`, `EXPIRED` | The owner has stopped re-issuing; its weight setter may be down |
| `SEQ_REGRESSED` | Older than the last accepted vector. If the owner really reset its database (normal on localnet), delete the state file below |
| `NOT_REGISTERED` | Register the hotkey on the subnet |
| `rate_limited`, `not_due` | Normal; it will set on a later pass |

State file: `<home>/validator/<netuid>/<hotkey>.json` (`home` defaults to `~/.niome`).
