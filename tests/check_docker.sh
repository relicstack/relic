#!/usr/bin/env bash
# Run the documented queries outside the engine checkout. A local library
# must not be necessary to find the image's bundled helpers.
set -euo pipefail

unset CDPATH
root=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d)
tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "$tmp"' EXIT
project="$tmp/project, with spaces"
library="$tmp/library, with spaces"
mkdir -p "$tmp/bin" "$project" "$library/lib" "$library/data/cpp"
cp "$root/scripts/relic" "$tmp/bin/"
export PATH="$tmp/bin:$PATH"

# Check the Docker arguments and path guards without contacting the registry
# or sharing the home directory. The remaining checks use the Docker daemon.
(
    unset RELIC_IMAGE DOCKER_DEFAULT_PLATFORM STUB_FAILURE STUB_MISSING
    mkdir "$tmp/stub"
    cat > "$tmp/stub/docker" <<'STUB'
#!/usr/bin/env bash
if [[ $1 == "${STUB_FAILURE:-}" ]]; then
    echo "docker $1 failed" >&2
    exit 42
fi
if [[ $1 == info ]]; then
    echo '[]'
    exit
fi
if [[ $1 == image && $# == 4 && $2 == inspect && $3 == -- ]]; then
    if [[ $4 == "${STUB_MISSING:-}" ]]; then
        echo 'Image unavailable' >&2
        exit 1
    fi
    echo '[]'
    exit
fi
echo "$1" >> "$HOME/actions"
[[ $1 == run ]] || exit 2
printf '%s\n' "${DOCKER_DEFAULT_PLATFORM:-}" "$@"
STUB
    chmod +x "$tmp/stub/docker"
    export PATH="$tmp/stub:$PATH" HOME="$tmp"
    cd "$HOME"
    # A missing image must stop the launcher before it can run or pull anything.
    check_missing() {
        local image=${RELIC_IMAGE:-ghcr.io/relicstack/relic:main}
        : > "$HOME/actions"
        if STUB_MISSING="$image" relic "$@" > args 2> error; then
            echo "Expected a failure for the missing image $image." >&2
            exit 1
        fi
        test ! -s "$HOME/actions"
        test ! -s args
        grep -Fxq 'Image unavailable' error
        grep -Fq -- "$image" error
        grep -Fq RELIC_IMAGE error
    }
    check_missing --help
    grep -Fq 'docker pull --platform linux/amd64 ghcr.io/relicstack/relic:main' error
    RELIC_IMAGE=ghcr.io/relicstack/relic:0.1.0 check_missing --version
    grep -Fq 'docker pull --platform linux/amd64 ghcr.io/relicstack/relic:0.1.0' error
    printf -v digest 'ghcr.io/relicstack/relic@sha256:%064d' 1
    RELIC_IMAGE="$digest" check_missing --help
    grep -Fq "docker pull --platform linux/amd64 $digest" error
    RELIC_IMAGE=relic:latest check_missing --help
    grep -Fq 'make docker' error
    (
        cd "$tmp/stub"
        RELIC_IMAGE=example.org/team/relic:dev check_missing query example.dl --db db
        grep -Fq 'build it locally' error
        RELIC_IMAGE=relic:latest relic query example.dl --db db > args
        grep -Fxq -- --pull=never args
        grep -Fxq 'relic:latest' args
    )

    # Preserve the exit status and message for errors outside the image check.
    for operation in info run; do
        status=0
        STUB_FAILURE=$operation relic --version > args 2> error || status=$?
        test "$status" = 42
        test "$(cat error)" = "docker $operation failed"
    done

    check_unmounted() {
        relic "$@" > args
        grep -Fxq -- --pull=never args
        grep -Fxq 'linux/amd64' args
        grep -Fxq 'ghcr.io/relicstack/relic:main' args
        for arg in "$@"; do grep -Fxq -- "$arg" args; done
        if grep -Eq '^(-v|--volume|--mount)' args; then
            echo "Unexpected mount for $*" >&2
            exit 1
        fi
    }
    check_unmounted --help
    check_unmounted --version
    for subcommand in query create-db query-server; do
        check_unmounted "$subcommand" -h
        check_unmounted "$subcommand" --help
    done
    if (cd //tmp && relic query query.dl --db db) 2> error; then
        echo "Expected a failure when sharing all of /tmp." >&2
        exit 1
    fi
    grep -Fq 'cannot share' error

    # Keep these checks separate from the live servers. Even if a guard
    # fails, the test must not start a server that removes the file.
    mkdir protected
    cd protected
    echo keep > relic-query-server.sock
    ln -s missing dangling.sock
    reject_socket() {
        if relic query-server --db db "$@" 2> error; then
            echo "Expected the launcher to reject an existing socket path." >&2
            exit 1
        fi
        grep -Fq 'already exists' error
    }
    reject_socket
    reject_socket --uds
    reject_socket --uds dangling.sock
    reject_socket --uds=dangling.sock
    grep -Fxq keep relic-query-server.sock
    test -L dangling.sock
    relic query-server --db db --tcp > args
    grep -Fxq -- --tcp args
    if grep -q '^--uds' args; then
        echo "Unexpected Unix socket for a TCP-only server." >&2
        exit 1
    fi
    # The CLI must report the missing database argument itself.
    relic query-server --db > args
    grep -Fxq -- --db args
)

cd "$project"
echo 'Invalid configuration' > relic.toml
mkdir -p relic-queries/tests/cpp/get_callers relic-queries/queries
cp "$root/queries/tests/cpp/get_callers/example.c" relic-queries/tests/cpp/get_callers/
cp "$root/queries/queries/get_callers.dl" relic-queries/queries/
awk '
    /^## Join the facts$/ { section = 1 }
    section && /^```souffle$/ { code = 1; next }
    code && /^```$/ { exit }
    code { print }
' "$root/docs/writing-a-query.md" > who_calls.dl

relic --help > help.txt
grep -q -- '--query-library' help.txt
relic create-db relic-queries/tests/cpp/get_callers/example.c \
    --lang cpp --project-root . -o example-db
relic query relic-queries/queries/get_callers.dl --db example-db --input target_name=emit \
    --format json > callers.json

# A helper and a policy file that exist only in the selected library must
# both contribute to the result. Test an external path that needs quoting.
cat > "$library/lib/stdlib.dl" <<'DL'
.decl alloc_func(name:symbol)
.input alloc_func
.decl local_allocator(name:symbol)
local_allocator(name) :- alloc_func(name).
DL
echo my_malloc > "$library/data/cpp/alloc_func.facts"
cat > 'local query.dl' <<'DL'
#include "lib/stdlib.dl"
.decl result(name:symbol)
.output result
result(name) :- local_allocator(name).
DL
relic --query-library "$library" query 'local query.dl' --db example-db --format json > local.json
printf 'first\nsecond\n' > 'allocator names.txt'
relic --query-library "$library" query 'local query.dl' --db example-db \
    --input-file 'alloc_func=allocator names.txt' --format json > allocators.json
relic --query-library="../${library##*/}" query 'local query.dl' --db example-db --format json > relative.json

# The next run must use the bundled library again.
relic query who_calls.dl --db example-db --input target_name=emit --format json > who.json
relic query "$PWD/who_calls.dl" --db "$PWD/example-db" --input target_name=emit \
    --input target_name=retry --input 'target_name=two words' --format json > repeated.json

# Test Bear with the launcher's read-only `/tmp`. Extract the same file
# with a compilation database that contains the host's absolute path.
cp relic-queries/tests/cpp/get_callers/example.c example.c
printf 'example.o: example.c\n\tclang-22 -c example.c -o example.o\n' > Makefile
relic create-db --build make --lang cpp --project-root . -o build-db
test -f example.o
# The next container sees a current object. Bear records no new
# command, so Relic must find the saved command for `example.o`.
relic create-db --build make --lang cpp --project-root . -o build-db 2> build-reuse.log
grep -Fxq 'relic: reused 1 command, extracted 0' build-reuse.log
python3 - <<'PY'
import json
from pathlib import Path

command = {"directory": str(Path.cwd()), "file": "example.c",
           "arguments": ["clang-22", "-c", "example.c"]}
Path("compile_commands.json").write_text(json.dumps([command]))
PY
relic create-db --compile-commands compile_commands.json --lang cpp --project-root . -o commands-db
# Each launcher call starts another container. An unchanged build must
# reuse the command even if Docker assigns different file IDs.
relic create-db --compile-commands compile_commands.json --lang cpp --project-root . -o commands-db 2> reuse.log
grep -Fxq 'relic: reused 1 command, extracted 0' reuse.log
for db in build-db commands-db; do
    relic query who_calls.dl --db "$db" --input target_name=emit --format json > "$db.json"
done
printf '\nvoid added(void) { emit(4); }\n' >> example.c
relic create-db --compile-commands compile_commands.json --lang cpp --project-root . -o commands-db 2> changed.log
grep -Fxq 'relic: reused 0 commands, extracted 1' changed.log
relic query who_calls.dl --db commands-db --input target_name=emit --format json > changed.json

python3 - <<'PY'
import json
import os
from pathlib import Path
import socket
import subprocess
import time


def results(name):
    return json.loads(Path(name).read_text())["result"]


def positions(name):
    return sorted((row["caller"], row["line"], row["column"]) for row in results(name))


metadata = Path("example-db/relic-db.json").stat()
assert (metadata.st_uid, metadata.st_gid) == (os.getuid(), os.getgid()), metadata
source = str(Path("relic-queries/tests/cpp/get_callers/example.c").resolve())
expected = [("publish", 10, 5), ("send_pair", 3, 5), ("send_pair", 3, 14)]
callers = results("callers.json")
assert all(r["file"] == source and r["beg_line"] == r["end_line"] for r in callers), callers
assert sorted((r["caller"], r["beg_line"], r["beg_col"]) for r in callers) == expected, callers
assert results("local.json") == results("relative.json") == [{"name": "my_malloc"}]
assert sorted(row["name"] for row in results("allocators.json")) == ["first", "second"]
for name in ("who.json", "build-db.json", "commands-db.json"):
    assert positions(name) == expected, (name, positions(name))
changed = results("changed.json")
assert sorted(row["caller"] for row in changed) == ["added", "publish", "send_pair", "send_pair"], changed
assert positions("repeated.json") == sorted([*expected, ("retry", 6, 12)]), positions("repeated.json")


def check_server(path, *options):
    """Wait for the requested listener, then confirm that shutdown removes the socket."""
    server = subprocess.Popen(["relic", "query-server", "--db", "example-db", *options])
    try:
        deadline = time.monotonic() + 30
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(15)
            while True:
                try:
                    client.connect(path)
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    if server.poll() is not None or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            client.sendall(b'{"jsonrpc":"2.0","id":1,"method":"shutdown"}\n')
            with client.makefile("r") as stream:
                reply = json.loads(stream.readline())
                assert reply == {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}, reply
        assert server.wait(timeout=15) == 0, server.returncode
        assert not os.path.lexists(path), path
    finally:
        if server.poll() is None:
            server.terminate()
            server.wait(timeout=15)


check_server("relic-query-server.sock")
check_server("relic-query-server.sock", "--uds")
check_server("relic-query-server.sock", "--uds", "--concurrency", "1")
check_server("explicit name.sock", "--uds", "explicit name.sock")
check_server("named.sock", "--uds=named.sock")
PY

if relic --query-library . query who_calls.dl --db example-db --input target_name=emit 2> error; then
    echo "Expected a failure for an incomplete query library." >&2
    exit 1
fi
grep -Fq 'must contain lib/stdlib.dl and data/cpp' error
if relic create-db relic-queries/tests/cpp/get_callers/example.c \
    --lang cpp --project-root . -o "$tmp/outside" 2> error; then
    echo "Expected a failure for a database outside the project." >&2
    exit 1
fi
grep -Fq "creating db dir $tmp/outside" error
grep -Fq 'Read-only file system' error
