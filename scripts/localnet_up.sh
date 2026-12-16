#!/usr/bin/env bash
# Start the subtensor docker localnet and wait until it produces blocks.
#
#   scripts/localnet_up.sh          fast blocks (0.25 s)
#   scripts/localnet_up.sh False    real 12 s blocks
#   scripts/localnet_up.sh --down   stop it
#
# Env: NIOME_LOCALNET_NAME (default niome_localnet), NIOME_LOCALNET_IMAGE.
set -euo pipefail
NAME="${NIOME_LOCALNET_NAME:-niome_localnet}"
IMAGE="${NIOME_LOCALNET_IMAGE:-ghcr.io/raofoundation/subtensor-localnet:devnet}"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON:-$HERE/.venv/bin/python}"

if [[ "${1:-}" == "--down" ]]; then
  docker stop "$NAME" >/dev/null 2>&1 && echo "stopped $NAME" || echo "$NAME not running"
  exit 0
fi
FAST="${1:-True}"

if docker ps --format '{{.Names}}' | grep -qx "$NAME"; then
  echo "$NAME already running"
else
  docker run -d --rm --name "$NAME" -p 9944:9944 -p 9945:9945 "$IMAGE" "$FAST" >/dev/null
  echo "started $NAME ($IMAGE, fast blocks: $FAST)"
fi

"$PY" - <<'EOF'
import asyncio, sys, time
import bittensor as bt

async def main():
    deadline = time.time() + 180
    while time.time() < deadline:
        try:
            async with bt.Subtensor("local") as c:
                b = await c.block()
                if b >= 3:
                    print(f"localnet ready at block {b}")
                    return 0
        except Exception:
            pass
        await asyncio.sleep(2)
    print("localnet did not come up", file=sys.stderr)
    return 1

sys.exit(asyncio.run(main()))
EOF
