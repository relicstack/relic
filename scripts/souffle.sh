#!/usr/bin/env bash
# Use the local Souffle build when it is available.
# Otherwise, use the installed Souffle program from PATH.
local_souffle="$(cd "$(dirname "$0")/.." && pwd)/souffle/install/bin/souffle"

if [ -x "$local_souffle" ]; then
    exec "$local_souffle" "$@"
fi

if command -v souffle >/dev/null 2>&1; then
    exec souffle "$@"
fi

printf 'relic: Souffle not found at %s or on PATH\n' "$local_souffle" >&2
exit 127
