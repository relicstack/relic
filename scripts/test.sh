#!/usr/bin/env bash
# Check engine facts and query results, then smoke-test the CLI and server.
# With explicit sources, run only the smoke test against those sources.
#
# Usage: ./scripts/test.sh [source.c ...] [--keep-db]
#   source.c    one or more sources to use instead of the default test set
#   --keep-db   keep the temp database and print its path instead of deleting it
set -euo pipefail
cd "$(dirname "$0")/.."

# taint.c covers taint + navigation; scanners.c covers the whole-codebase
# bug-pattern queries; callbacks.c covers function-pointer (indirect) call
# resolution; callgraph.c covers transitive caller/callee chains; macros.c covers
# the preprocessor queries. Together they make every query produce output.
DEFAULT_SRCS=(tests/cpp/taint.c tests/cpp/scanners.c tests/cpp/callbacks.c tests/cpp/callgraph.c tests/cpp/controlflow.c tests/cpp/macros.c)
SRCS=()
KEEP_DB=0
for arg in "$@"; do
	case "$arg" in
		--keep-db) KEEP_DB=1 ;;
		*) SRCS+=("$arg") ;;
	esac
done
# The CI image already contains the binaries and runs with a read-only root.
if [ "${RELIC_SKIP_BUILD:-0}" != 1 ]; then
    make -s build
fi

# A missing checkout would make every smoke test skip.
QUERIES=${RELIC_QUERIES:-queries/queries}
if [[ ! -d "$QUERIES" || -z "$(find "$QUERIES" -maxdepth 1 -type f -name '*.dl' -print -quit)" ]]; then
    echo "No query files found in $QUERIES" >&2
    exit 1
fi

if [ ${#SRCS[@]} -eq 0 ]; then
    # Run the test drivers shipped with this engine revision.
    for driver in tests/check_*.py; do
        python3 "$driver"
    done
    SRCS=("${DEFAULT_SRCS[@]}")
fi

RELIC=./target/release/relic
DB=$(mktemp -d)
if [ "$KEEP_DB" -eq 0 ]; then
	trap 'rm -rf "$DB"' EXIT
fi

"$RELIC" create-db "${SRCS[@]}" -o "$DB" --lang cpp --project-root tests/cpp

# Reuse the smoke tests that need no inputs for the query server.
SERVER_QUERIES=()

# run_q <query> [extra relic args...]
run_q() {
	local q=$1
	shift
	if [[ ! -f "$QUERIES/$q.dl" ]]; then
		echo "SKIP $q (missing $QUERIES/$q.dl)"
		return 0
	fi
	echo
	echo "=== ${q} $* ==="
	"$RELIC" query "${QUERIES}/${q}.dl" --db "$DB" "$@"
	if (( $# == 0 )); then
		SERVER_QUERIES+=("$q")
	fi
}

# The comments describe expected results. See docs/limitations.md for
# known differences and queries/tests/cpp/ for the checked examples.

# Taint (from taint.c). Reported: init_flow, assign_flow, chained_flow, run,
# return_flow, expr_flow, direct_source, ternary_flow, field_flow, outparam_flow,
# resanitize_flow, popen_flow (p only, not "r"), macro_body_sink. Not reported:
# sanitized_flow, reassign_kill, context_flow, tainted_mode, sizeof_operand.
run_q find_taint
# Every system() call with the variable it passes: the taint.c calls plus
# indirect_system in callbacks.c. direct_source, literal_system and
# macro_body_sink pass no variable but are still system() calls; ternary_flow
# passes p (not flag); sizeof_operand passes buf (not p).
run_q find_system

# find_function (from taint.c / callgraph.c / controlflow.c).
run_q find_function --input target_name=run            # -> run, 1 param
run_q find_function --input target_name=declared_only  # -> nothing (prototype only)
run_q find_function --input target_name=variadic       # -> variadic, 1 param
run_q find_function --input target_name=no_params      # -> no_params, 0 params
run_q find_function --input target_name=kr             # -> kr, 0 params (old-style)
run_q find_function --input target_name=multi_line     # -> multi_line, span from `static int` to `}`
run_q find_function --input target_name=helper2        # -> helper2 x2 (callgraph.c and controlflow.c)

# Inspect declarations, references, headers, and arguments.
run_q get_includes
run_q get_includers --input target_name=macros.h
run_q get_fields --input target_name=Buf
run_q get_signature --input target_name=variadic
run_q get_signature --input target_name=no_params
run_q get_signature --input target_name=declared_only
run_q get_call_arguments --input target_name=leaf
run_q get_locals --input target_name=mixed_decl
run_q get_xrefs --input target_name=leaf
run_q get_format_string_calls

# get_callers / get_callees, direct calls.
run_q get_callers --input target_name=system           # -> every function in taint.c that calls system(), + indirect_system
run_q get_callees --input target_name=return_flow      # -> get_input, system
run_q get_callees --input target_name=recursive        # -> recursive
run_q get_callers --input target_name=recursive        # -> recursive
run_q get_callees --input target_name=twice_same_line  # -> leaf x3 (two calls share a line)
run_q get_callers --input target_name=leaf             # -> mid, twice_same_line x3, nested_args
run_q get_callees --input target_name=nested_args      # -> leaf, ret1

# get_returns (from taint.c / controlflow.c).
run_q get_returns --input target_name=get_input        # -> p
run_q get_returns --input target_name=multi_return     # -> x + 1, 0
run_q get_returns --input target_name=void_return      # -> nothing (bare return)
run_q get_returns --input target_name=macro_return     # -> (x) * 2 (return written through a macro)

# Whole-codebase bug-pattern scanners (from scanners.c).
# get_alloc_sites: alloc_ops, freed_not_nulled_ops, dup_* and alloc_corners
# (realloc, alloc_fp -> malloc, cast-wrapped malloc, ALLOC macro); not `unused`.
run_q get_alloc_sites
# get_free_sites: alloc_ops, freed_not_nulled_ops, free_corners (NULL, b->data,
# RELEASE macro) and the get_freed_not_nulled cases.
run_q get_free_sites
# get_memcpy_like_calls: mem_ops, memcpy_corners (bzero, memmove, __builtin_memcpy).
run_q get_memcpy_like_calls
# get_unsafe_string_ops: unsafe_ops, mem_ops' memcpy, memmove, unsafe_corners
# (strncpy, snprintf, strcpy through cp); not my_strcpy.
run_q get_unsafe_string_ops
# get_weak_crypto_calls: crypto_ops (rand, MD5, SHA1), crypto_corners (MD5_Init,
# DES_ecb_encrypt, rand_r, mbedtls_md5); not DESTROY_buffer.
run_q get_weak_crypto_calls
# get_string_comparisons: cmp_ops, cmp_corners (memcmp, strcasecmp, and the strcmp
# inside STREQ with arguments a and b).
run_q get_string_comparisons
# get_strlen_allocs: dup_missing_nul, dup_via_var, dup_calloc. Not dup_with_nul
# (has the +1) or dup_reassigned (overwritten before the allocation).
run_q get_strlen_allocs
# get_freed_not_nulled: freed_not_nulled_ops p, alloc_ops a and b, free_corners
# p, nulled_on_one_path p, nulled_on_one_path_zero p, member_not_nulled
# b->data, braceless_if p. Not: freed_not_nulled_ops q, nulled_with_null,
# nulled_later, nested_block_nulled.
run_q get_freed_not_nulled
# get_uninit_locals: uninit_use n, mixed_decl a. Not: assigned_before_read,
# init_by_pointer, static_local, declared_unused, mixed_decl b, and the locals
# written before they are read (assign_flow q, field_flow r, outparam_flow buf,
# dot_dispatch t).
run_q get_uninit_locals

# Control-flow scanners (from controlflow.c).
# get_loops: loop_ops (for, while, do), walk, nested_loops x2, forever,
# cond_calls (while, for), range_walk, countdown, guarded_walk; not goto_loop.
run_q get_loops
# get_calls_in_loops: loop_ops sink x3, nested_loops sink, cond_calls body_call x2.
# Include next() with role cond and step() with role inc.
run_q get_calls_in_loops
# get_switch_no_default: no_default, nested_switch (inner only),
# inner_default_only (outer only), empty_switch. Not with_default, enum_switch
# (covers every enumerator), braced_default.
run_q get_switch_no_default
# get_unbounded_traversals: walk, forever, cond_calls' while(next()). Not the
# bounded loops, range_walk (p != end), countdown (while (n--)), guarded_walk.
run_q get_unbounded_traversals
# get_global_reads: read_counter g_counter, the rhs g_other in global_corners,
# alloc_fp, tbl[i], g_fp, stdin (in outparam_flow), SELF (macros.c). Not the
# subscript/member/parenthesized writes (g_arr, g_pt, g_static, tbl[0], tbl[1]),
# not &g_other, not shadow_global's local. The parenthesized assignment RHSs
# in global_corners read g_other.
run_q get_global_reads
# get_global_writes: bump_counter g_counter x3, the lhs g_other, g_arr, g_pt,
# g_static x3 (increment, assignment, compound assignment), tbl[0], tbl[1], g_fp.
run_q get_global_writes

# Function-pointer resolution: these go through indirect calls, so the callees
# below (handler, other) are resolved from the pointer, not named directly.
run_q get_callees --input target_name=dispatch       # -> handler, other
run_q get_callees --input target_name=copy_dispatch  # -> handler (copied pointer)
run_q get_callers --input target_name=handler        # -> dispatch, copy_dispatch, field_dispatch, shared_dispatch, array_dispatch, call_global_fp, init_list_dispatch
run_q get_callees --input target_name=apply          # -> handler2 (pointer passed as a parameter)
run_q get_callees --input target_name=returned_fp    # -> pick, handler2 (pointer returned by a call)
run_q get_callees --input target_name=returned_fp2   # -> pick2, handler2 (pointer returned through a variable)
run_q get_callees --input target_name=call_global_fp # -> handler (global pointer set elsewhere)

# Struct-field function pointers: the callee is a member access (s->cb, t.fn),
# bridged by member_refs into the same resolution machinery.
run_q get_callees --input target_name=field_dispatch      # -> handler
run_q get_callees --input target_name=dot_dispatch        # -> other
run_q get_callees --input target_name=shared_dispatch     # -> handler, other (one bucket per field decl)
run_q get_callees --input target_name=designated_dispatch # -> other (set by a designated initializer)

# Array-of-function-pointers: the callee is an array subscript (tbl[i]),
# bridged by subscript_refs; index-insensitive, so both slots resolve.
run_q get_callees --input target_name=array_dispatch      # -> handler, other
run_q get_callees --input target_name=init_list_dispatch  # -> handler, other (set by an initializer list)

# Transitive call graph over the chain top -> mid -> leaf (mid->leaf is indirect,
# so these also prove the transitive relations follow resolved indirect calls).
run_q get_callees_transitive --input target_name=top     # -> mid, leaf
run_q get_callers_transitive --input target_name=leaf    # -> mid, top, twice_same_line, nested_args
run_q get_callees_transitive --input target_name=cycle_a # -> cycle_b, cycle_a (cycle terminates)
run_q get_callers_transitive --input target_name=cycle_a # -> cycle_b, cycle_a
run_q get_callees_transitive --input target_name=d0      # -> d1, d2, d3, dx
run_q get_callers_transitive --input target_name=d3      # -> d1, d2, d0
run_q get_callees_transitive --input target_name=island  # -> nothing

# Call path between two functions: every call edge on a route from src to dst.
# top -> mid -> leaf, so the edges are top->mid and mid->leaf (mid->leaf indirect).
run_q get_call_path --input target_src=top --input target_dst=leaf         # -> top->mid, mid->leaf
run_q get_call_path --input target_src=d0 --input target_dst=d3            # -> d0->d1, d0->d2, d1->d3, d2->d3; not d1->dx
run_q get_call_path --input target_src=cycle_a --input target_dst=cycle_a  # -> cycle_a->cycle_b, cycle_b->cycle_a
run_q get_call_path --input target_src=d0 --input target_dst=d0            # -> nothing (no route back to d0)
run_q get_call_path --input target_src=d3 --input target_dst=d0            # -> nothing (edges only go d0 -> d3)
run_q get_call_path --input target_src=island --input target_dst=d3        # -> nothing (disconnected)

# Preprocessor (from macros.c / macros.h).
run_q find_macro --input target_name=MAX               # -> MAX x3: 99 (macros.h), 10, 20
run_q find_macro --input target_name=SQ                # -> SQ, kind function
run_q find_macro --input target_name=FLAG              # -> FLAG, empty body
run_q find_macro --input target_name=NOARGS            # -> NOARGS, function, body 7
run_q find_macro --input target_name=VARIADIC          # -> VARIADIC, function, body "fmt, __VA_ARGS__"
run_q find_macro --input target_name=MULTI             # -> MULTI, body "((a) + (b))", spanning 3 lines
run_q find_macro --input target_name=SAME              # -> SAME x2 (identical redefinition)
run_q find_macro --input target_name=max               # -> max only, not MAX
run_q find_macro --input target_name=SELF              # -> SELF, body SELF
run_q find_macro --input target_name=HDR_LIMIT         # -> HDR_LIMIT, in macros.h
run_q find_macro --input target_name=DEAD              # -> nothing (only inside #if 0)
run_q get_macro_uses --input target_name=MAX           # -> reference (defined), expansion (#if MAX > 5), 2 expansions on the return line
run_q get_macro_uses --input target_name=SQ            # -> 3 expansions on the return line (2 direct, 1 via TWICE); not `int SQ`
run_q get_macro_uses --input target_name=FLAG          # -> reference (#ifdef)
run_q get_macro_uses --input target_name=NOARGS        # -> reference (defined NOARGS), expansion
run_q get_macro_uses --input target_name=NEVER_DEFINED # -> reference (#ifndef), no definition exists
run_q get_macro_uses --input target_name=SELF          # -> expansion x2 (global decl, return line)
run_q get_macro_uses --input target_name=MULTI         # -> expansion spanning 2 lines
run_q get_macro_uses --input target_name=HDR_LIMIT     # -> expansion (defined in macros.h)
run_q get_macro_uses --input target_name=VARIADIC      # -> nothing (defined, never used)

# Exercise the query-server: run several queries concurrently over the JSON-RPC
# Unix socket, then shut it down - proves the parallel socket path works end to end.
echo
echo "=== query-server (JSON-RPC over a Unix socket) ==="
QS_SOCK="$DB/query-server.sock"
"$RELIC" query-server --db "$DB" --uds "$QS_SOCK" >/dev/null 2>&1 &
QS_PID=$!
QS_STATUS=0
# Limit the batch to four concurrent requests, even on large runners.
python3 - "$QS_SOCK" "$QUERIES" "${SERVER_QUERIES[@]:0:4}" <<'PY' || QS_STATUS=$?
import socket, json, sys, time

sock = sys.argv[1]
qdir = sys.argv[2]
s = None
for _ in range(200):
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(sock)
        break
    except OSError:
        s = None
        time.sleep(0.05)
if s is None:
    sys.exit("query-server: connect timed out")

f = s.makefile("r")
queries = sys.argv[3:]
if not queries:
    print("SKIP concurrent queries (no smoke queries without inputs)")
# Fire them all at once, then read every response - they may finish out of order.
for q in queries:
    req = {"jsonrpc": "2.0", "id": q, "method": "query",
           "params": {"query": "%s/%s.dl" % (qdir, q)}}
    s.sendall((json.dumps(req) + "\n").encode())
seen = {}
for _ in queries:
    r = json.loads(f.readline())
    seen[r["id"]] = r
for q in queries:
    r = seen[q]
    if "result" not in r:
        print("  %-24s ERROR %s" % (q, r["error"]["message"]))
        sys.exit(1)
    rows = sum(len(v) for v in r["result"].values())
    print("  %-24s %d rows" % (q, rows))
s.sendall((json.dumps({"jsonrpc": "2.0", "id": "bye", "method": "shutdown"}) + "\n").encode())
json.loads(f.readline())
PY
kill "$QS_PID" 2>/dev/null || true
wait "$QS_PID" 2>/dev/null || true
rm -f "$QS_SOCK"
[ "$QS_STATUS" -eq 0 ] || { echo "query-server exercise failed"; exit 1; }

if [ "$KEEP_DB" -eq 1 ]; then
	echo
	echo "database kept at: $DB"
fi
