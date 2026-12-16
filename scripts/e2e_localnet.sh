#!/usr/bin/env bash
# One full NIOME round on the docker localnet with assertions, with commit-reveal
# off and then on. Throwaway wallets/state in a temp folder. See e2e_localnet.py.
#   scripts/e2e_localnet.sh [--commit-reveal off|on|both] [--bundle --hf-repo REPO] [--dir DIR] [--keep] [--netuid N]
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
exec "$HERE/.venv/bin/python" "$HERE/scripts/e2e_localnet.py" "$@"
