#!/usr/bin/env bash
# Run from a Relic checkout after "make docker". See docs/example.md.
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
local_source=0
repo=${TPM_REPO:-https://github.com/microsoft/ms-tpm-20-ref.git}
ref=${TPM_REF:-ee21db0a941decd3cac67925ea3310873af60ab3}
source_args=()
if [[ -n ${TPM_SRC:-} ]]; then
    if [[ ! -x $TPM_SRC/TPMCmd/bootstrap ]]; then
        echo "Expected an executable TPMCmd/bootstrap under $TPM_SRC" >&2
        exit 1
    fi
    local_source=1
    source_args=(-v "$(cd "$TPM_SRC" && pwd):/src:ro")
    echo "Using local TPM checkout at $TPM_SRC"
else
    echo "Using $repo at $ref"
fi

if [[ -n ${TPM_DB:-} ]]; then
    mkdir -- "$TPM_DB" || { echo "Choose a new directory for TPM_DB" >&2; exit 1; }
    db=$(cd "$TPM_DB" && pwd)
else
    mkdir -p "$root/tests/oracle"
    db=$(mktemp -d "$root/tests/oracle/tpm-relic-db.XXXXXXXX")
fi
echo "Database directory is $db"

image=$(docker build -q --build-arg RELIC_IMAGE="${RELIC_IMAGE:-relic:latest}" \
    --build-arg LOCAL="$local_source" --build-arg REPO="$repo" --build-arg REF="$ref" - <<'DOCKERFILE'
ARG RELIC_IMAGE=relic:latest
FROM ${RELIC_IMAGE}
RUN apt-get update && apt-get install -y --no-install-recommends \
    automake autoconf autoconf-archive libtool pkg-config libssl-dev \
    && rm -rf /var/lib/apt/lists/*
ARG LOCAL
ARG REPO
ARG REF
RUN if [ "$LOCAL" = 0 ]; then \
        git init -q /src && git -C /src fetch --depth=1 -- "$REPO" "$REF" && \
        git -C /src checkout --detach FETCH_HEAD; \
    fi
DOCKERFILE
)

# Keep generated files in the container. Run the build without network access.
docker run --rm -i --network none --user "$(id -u):$(id -g)" \
    --cap-drop ALL --security-opt no-new-privileges \
    -e RELIC_CONFIG=/relic/relic.toml -e EXTRA_CONFIGURE="${EXTRA_CONFIGURE:-}" \
    "${source_args[@]}" -v "$db:/db" --entrypoint bash "$image" -seu <<'BUILD'
mkdir /tmp/tpm-work
cp -R /src/. /tmp/tpm-work/
# The project's Autotools build starts in TPMCmd.
cd /tmp/tpm-work/TPMCmd
# Keep successful runs short and print diagnostics if a step fails.
run_step() {
    echo "Running $1"
    "$@" >/tmp/build.log 2>&1 || { cat /tmp/build.log >&2; exit 1; }
}
read -r -a flags <<< "$EXTRA_CONFIGURE"
run_step ./bootstrap
run_step ./configure --quiet "${flags[@]}"
# Record the simulator and both libraries. Stop if the build fails.
run_step bear -- make -B -s -j4
run_step relic create-db --lang cpp --project-root /tmp/tpm-work \
    --compile-commands compile_commands.json -o /db

cd /relic
relic query queries/queries/find_function.dl --db /db --input target_name=TPM_Manufacture \
    --format json > /tmp/definition.json
relic query queries/queries/get_callers.dl --db /db --input target_name=TPM_Manufacture \
    --format json > /tmp/callers.json
python3 - <<'PY'
import json
from pathlib import Path

db = Path("/db")
units = json.loads((db / "relic-db.json").read_text())["sources"]
functions = (db / "functions.facts").read_text().splitlines()
definitions = json.loads(Path("/tmp/definition.json").read_text())["result"]
if not definitions:
    raise SystemExit("Missing the TPM_Manufacture definition")
rows = json.loads(Path("/tmp/callers.json").read_text())["result"]
print(f"{len(units)} source files, {len(functions)} function records")
for row in definitions:
    print(f'TPM_Manufacture defined at {row["file"]}:{row["beg_line"]}')
for row in sorted(rows, key=lambda r: (r["file"], r["beg_line"])):
    print(f'{row["caller"]} calls TPM_Manufacture at {row["file"]}:{row["beg_line"]}')
if not any(r["caller"] == "main" and r["file"].endswith("/TPMCmds.c") for r in rows):
    raise SystemExit("Missing the call from the simulator entry point")
PY
BUILD

echo "Reuse the database at $db"
