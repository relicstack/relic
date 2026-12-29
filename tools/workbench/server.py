#!/usr/bin/env python3
"""relic workbench server.

A local web UI for exploring relic fact databases and debugging Datalog
queries. Paste a C/C++ snippet, the server runs the relic extractor on it,
and the browser shows the facts as a graph, runs queries against them, and
traces rules join-by-join.

Stdlib-only, no external dependencies. Run:

    python3 tools/workbench/server.py [--port 7311]

then open http://127.0.0.1:7311
"""

import argparse
import atexit
import json
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
RELIC = REPO / "target" / "release" / "relic"
SOUFFLE = REPO / "scripts" / "souffle.sh"
STDLIB = REPO / "queries" / "lib" / "stdlib.dl"
QUERY_DIR = REPO / "queries" / "queries"
POLICY_DIR = REPO / "queries" / "data" / "cpp"
SCHEMA = REPO / "model" / "schema" / "cpp.dl"
CORE = REPO / "model" / "schema" / "core.dl"

MAX_SESSIONS = 8
MAX_TRACE_ROWS = 300
MAX_QUERY_ROWS = 2000
SUBPROC_TIMEOUT = 60

SESSIONS = OrderedDict()  # session_id -> Path of session dir
SESSIONS_LOCK = threading.Lock()


# ---------- schema metadata ----------

DECL_RE = re.compile(r"^\s*\.decl\s+(\w+)\s*\(([^)]*)\)")


def parse_decls(text):
    """Return {relation: [(arg_name, type), ...]} from .decl lines."""
    decls = {}
    for line in text.splitlines():
        m = DECL_RE.match(line)
        if not m:
            continue
        args = []
        for part in m.group(2).split(","):
            part = part.strip()
            if not part:
                continue
            if ":" in part:
                n, t = part.split(":", 1)
                args.append((n.strip(), t.strip()))
            else:
                args.append((part, "symbol"))
        decls[m.group(1)] = args
    return decls


def parse_decls_with_docs(path, kind):
    """Parse .decl lines plus the // comment block directly above each."""
    rels = []
    lines = path.read_text().splitlines()
    doc = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("//"):
            doc.append(stripped[2:].strip())
            continue
        m = DECL_RE.match(line)
        if m:
            args = []
            for part in m.group(2).split(","):
                part = part.strip()
                if not part:
                    continue
                if ":" in part:
                    n, t = part.split(":", 1)
                    args.append([n.strip(), t.strip()])
                else:
                    args.append([part, "symbol"])
            rels.append({
                "name": m.group(1),
                "args": args,
                "doc": "\n".join(doc),
                "kind": kind,
            })
        if stripped and not stripped.startswith("//"):
            doc = []
    return rels


def strip_line_comment(line):
    res, in_str, i = "", False, 0
    while i < len(line):
        c = line[i]
        if in_str:
            res += c
            if c == '"':
                in_str = False
        elif c == '"':
            in_str = True
            res += c
        elif c == "/" and i + 1 < len(line) and line[i + 1] == "/":
            break
        else:
            res += c
        i += 1
    return res


RULE_START_RE = re.compile(r"^\s*([a-z_]\w*)\s*\(")


def scan_rules(text):
    """Find rule source text and line numbers in a query program."""
    rules = []
    name, buf = None, []
    for line_no, line in enumerate(text.splitlines(), 1):
        if name is None:
            m = RULE_START_RE.match(line)
            if not m:
                continue
            name, buf = m.group(1), [line]
            start_line = line_no
        else:
            buf.append(line)
        if strip_line_comment(line).rstrip().endswith("."):
            rules.append({"name": name, "line": start_line, "source": "\n".join(buf)})
            name, buf = None, []
    return rules


def parse_rules(path):
    """{relation: [rule source text, ...]} for every rule in a .dl file."""
    rules = {}
    for rule in scan_rules(path.read_text()):
        rules.setdefault(rule["name"], []).append(rule["source"])
    return rules


def load_meta():
    rels = []
    for path, kind in ((CORE, "base"), (SCHEMA, "base"), (STDLIB, "derived")):
        if path.exists():
            try:
                rels.extend(parse_decls_with_docs(path, kind))
            except OSError:
                pass
    try:
        stdlib_rules = parse_rules(STDLIB) if STDLIB.exists() else {}
    except OSError:
        stdlib_rules = {}
    for rel in rels:
        if rel["kind"] == "derived":
            rel["rules"] = stdlib_rules.get(rel["name"], [])
    return {"relations": rels}


def load_queries():
    """Return the query files that the workbench can load into its editor."""
    if not QUERY_DIR.is_dir():
        return []
    return [{"name": path.stem, "source": path.read_text()}
            for path in sorted(QUERY_DIR.glob("*.dl"))]


def known_decls():
    """All relation decls visible to a query: schema + stdlib."""
    decls = {}
    for path in (CORE, SCHEMA, STDLIB):
        if path.exists():
            decls.update(parse_decls(path.read_text()))
    return decls


# ---------- sessions ----------

def new_session():
    sid = uuid.uuid4().hex[:12]
    d = Path(tempfile.mkdtemp(prefix="relic-workbench-"))
    with SESSIONS_LOCK:
        SESSIONS[sid] = d
        while len(SESSIONS) > MAX_SESSIONS:
            _, old = SESSIONS.popitem(last=False)
            shutil.rmtree(old, ignore_errors=True)
    return sid, d


def drop_session(sid):
    with SESSIONS_LOCK:
        d = SESSIONS.pop(sid, None)
    if d is not None:
        shutil.rmtree(d, ignore_errors=True)


@atexit.register
def cleanup_sessions():
    with SESSIONS_LOCK:
        for d in SESSIONS.values():
            shutil.rmtree(d, ignore_errors=True)
        SESSIONS.clear()


def get_session(sid):
    with SESSIONS_LOCK:
        d = SESSIONS.get(sid)
        if d is not None:
            SESSIONS.move_to_end(sid)
    return d


# ---------- extraction ----------

def do_extract(code, lang):
    if not RELIC.exists():
        return {"error": f"relic binary not found at {RELIC}. Run `make build` first."}
    sid, sdir = new_session()
    src = sdir / ("sample.cpp" if lang == "cpp" else "sample.c")
    src.write_text(code)
    db = sdir / "db"
    shutil.rmtree(db, ignore_errors=True)
    try:
        proc = subprocess.run(
            [str(RELIC), "create-db", str(src), "-o", str(db), "--lang", "cpp",
             "--project-root", str(sdir)],
            capture_output=True, text=True, timeout=SUBPROC_TIMEOUT, cwd=str(REPO),
        )
    except subprocess.TimeoutExpired:
        drop_session(sid)
        return {"error": "extractor timed out"}
    if proc.returncode != 0:
        drop_session(sid)
        return {"error": "extraction failed", "stderr": proc.stderr[-4000:]}
    facts = {}
    for f in sorted(db.glob("*.facts")):
        if f.stem == "const_values":
            facts[f.stem] = [[str(cell) for cell in row] for row in json.loads(f.read_text())]
        else:
            facts[f.stem] = [line.split("\t") for line in f.read_text().splitlines() if line]
    return {
        "session": sid,
        "facts": facts,
        "warnings": proc.stderr[-4000:],
    }


# ---------- running souffle ----------

def query_header(use_stdlib):
    inc = STDLIB if use_stdlib else SCHEMA
    return f'#include "{inc}"\n'


def run_souffle(program, factdir, outdir, tag="query"):
    """Run one souffle program. Returns (outputs, stderr, ok)."""
    outdir.mkdir(parents=True, exist_ok=True)
    staged_facts = outdir / "facts"
    staged_facts.mkdir()
    for source_dir in (factdir, POLICY_DIR):
        if not source_dir.is_dir():
            continue
        for fact in source_dir.glob("*.facts"):
            dest = staged_facts / fact.name
            if not dest.exists():
                dest.symlink_to(fact)
    dl = outdir / f"{tag}.dl"
    dl.write_text(program)
    souffle = str(SOUFFLE) if SOUFFLE.exists() else "souffle"
    try:
        proc = subprocess.run(
            [souffle, "-F", str(staged_facts), "-D", str(outdir),
             "-I", str(REPO / "model"), "-I", str(REPO / "queries"), str(dl)],
            capture_output=True, text=True, timeout=SUBPROC_TIMEOUT, cwd=str(REPO),
        )
    except subprocess.TimeoutExpired:
        return {}, "souffle timed out", False
    except FileNotFoundError:
        return {}, f"souffle not found (looked for {souffle})", False
    if proc.returncode:
        return {}, proc.stderr, False
    outputs = {}
    for f in sorted(outdir.glob("*.csv")):
        with f.open(newline="\n") as stream:
            outputs[f.stem] = [line.rstrip("\n").split("\t") for line in stream]
    for f in sorted(outdir.glob("*.json")):
        outputs[f.stem] = [
            [cell if isinstance(cell, str) else json.dumps(cell) for cell in row]
            for row in json.loads(f.read_text())
        ]
    return outputs, proc.stderr, True


def fix_error_lines(stderr, offset):
    """Souffle reports lines of the wrapped program; shift them back to the
    line numbers the user sees in the query pane."""
    def shift(m):
        return f"at line {max(1, int(m.group(1)) - offset)}"
    out = re.sub(r"at line (\d+)", shift, stderr)
    return out.replace("in file query.dl ", "in your query ")


def do_query(session, query, use_stdlib):
    sdir = get_session(session)
    if sdir is None:
        return {"error": "unknown session, re-extract first"}
    # unique dir per request: concurrent runs must not read each other's csv
    outdir = sdir / f"query-out-{uuid.uuid4().hex[:8]}"
    program = query_header(use_stdlib) + "\n" + query
    header_lines = 2  # the #include line plus the joining blank line
    try:
        outputs, stderr, ok = run_souffle(program, sdir / "db", outdir)
    finally:
        shutil.rmtree(outdir, ignore_errors=True)
    # column names: user decls take priority, then schema/stdlib decls
    decls = known_decls()
    decls.update(parse_decls(query))
    result = {}
    for rel, rows in outputs.items():
        args = decls.get(rel, [])
        truncated = len(rows) > MAX_QUERY_ROWS
        result[rel] = {
            "columns": [n for n, _ in args],
            "types": [t for _, t in args],
            "rows": rows[:MAX_QUERY_ROWS],
            "total": len(rows),
            "truncated": truncated,
        }
    return {"outputs": result, "stderr": fix_error_lines(stderr, header_lines), "ok": ok}


# ---------- rule tracing ----------

def strip_comments(text):
    out = []
    for line in text.splitlines():
        res, in_str, i = "", False, 0
        while i < len(line):
            c = line[i]
            if in_str:
                res += c
                if c == '"':
                    in_str = False
            elif c == '"':
                in_str = True
                res += c
            elif c == "/" and i + 1 < len(line) and line[i + 1] == "/":
                break
            else:
                res += c
            i += 1
        out.append(res)
    return "\n".join(out)


def mask_comments(text):
    """Replace comments with spaces while keeping source offsets unchanged."""
    lines = []
    for line in text.split("\n"):
        code = strip_line_comment(line)
        lines.append(code + " " * (len(line) - len(code)))
    return "\n".join(lines)


def split_top(s, sep=","):
    """Split on sep at paren/brace/bracket depth 0, respecting strings."""
    parts, depth, cur, in_str = [], 0, "", False
    for c in s:
        if in_str:
            cur += c
            if c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
            cur += c
        elif c in "([{":
            depth += 1
            cur += c
        elif c in ")]}":
            depth -= 1
            cur += c
        elif c == sep and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += c
    if cur.strip():
        parts.append(cur)
    return parts


ATOM_RE = re.compile(r"^\s*(!?)\s*([A-Za-z_]\w*)\s*\((.*)\)\s*$", re.S)
VAR_RE = re.compile(r"^[A-Za-z_]\w*$")


def parse_rule(rule, decls):
    """Parse `head :- a, b, c.` into a list of body elements.

    Each element: {text, kind: atom|neg|constraint, rel, args}."""
    clean = mask_comments(rule)
    if ";" in re.sub(r'"[^"]*"', '""', clean):  # ';' inside a string is fine
        raise ValueError("trace supports a single conjunctive rule (no `;`)")
    if ":-" not in clean:
        raise ValueError("not a rule: missing `:-`")
    body_start = clean.index(":-") + 2
    body = clean[body_start:]
    if body.rstrip().endswith("."):
        body = body[:body.rfind(".")]
    elements = []
    cursor = 0
    for part in split_top(body):
        pos = body.find(part, cursor)
        cursor = pos + len(part) + 1
        start = body_start + pos + len(part) - len(part.lstrip())
        end = body_start + pos + len(part.rstrip())
        atom = part.strip()
        if not atom:
            continue
        m = ATOM_RE.match(atom)
        if m and m.group(2) in decls:
            elements.append({
                "text": atom,
                "kind": "neg" if m.group(1) == "!" else "atom",
                "rel": m.group(2),
                "args": [a.strip() for a in split_top(m.group(3))],
                "start": start,
                "end": end,
            })
        else:
            elements.append({"text": atom, "kind": "constraint", "start": start, "end": end})
    if not elements:
        raise ValueError("empty rule body")
    return elements


def trace_step_program(header, context, elements, i, decls):
    """Program computing the join of elements[0..i], outputting bound vars."""
    # variables bound by positive atoms so far, with their schema types
    var_types = OrderedDict()
    for el in elements[: i + 1]:
        if el["kind"] != "atom":
            continue
        sig = decls.get(el["rel"], [])
        for pos, arg in enumerate(el["args"]):
            if arg == "_" or not VAR_RE.match(arg):
                continue
            if arg not in var_types:
                t = sig[pos][1] if pos < len(sig) else "symbol"
                var_types[arg] = t
    body = ",\n    ".join(el["text"] for el in elements[: i + 1])
    rel = f"__step{i}"
    if var_types:
        decl_args = ", ".join(f"{v}:{t}" for v, t in var_types.items())
        head_args = ", ".join(var_types.keys())
        prog = (
            f"{header}\n{context}\n"
            f".decl {rel}({decl_args})\n.output {rel}(IO=jsonfile)\n"
            f"{rel}({head_args}) :-\n    {body}.\n"
        )
    else:
        prog = (
            f"{header}\n{context}\n"
            f".decl {rel}(one:number)\n.output {rel}(IO=jsonfile)\n"
            f"{rel}(1) :-\n    {body}.\n"
        )
    return prog, rel, list(var_types.keys()), list(var_types.values())


def do_trace(session, rule, context, use_stdlib):
    sdir = get_session(session)
    if sdir is None:
        return {"error": "unknown session, re-extract first"}
    decls = known_decls()
    # user-declared relations in the query pane are joinable too
    decls.update(parse_decls(context))
    try:
        elements = parse_rule(rule, decls)
    except ValueError as e:
        return {"error": str(e)}
    header = query_header(use_stdlib)
    # keep the user's decls/rules available, but don't re-emit their outputs
    ctx = "\n".join(
        ln for ln in context.splitlines() if not ln.strip().startswith(".output")
    )

    run_id = uuid.uuid4().hex[:8]

    def run_step(i):
        prog, rel, vars_, types = trace_step_program(header, ctx, elements, i, decls)
        outdir = sdir / f"trace-{run_id}-{i}"
        try:
            outputs, stderr, ok = run_souffle(prog, sdir / "db", outdir, tag=f"step{i}")
        finally:
            shutil.rmtree(outdir, ignore_errors=True)
        rows = outputs.get(rel, [])
        step = {
            "text": elements[i]["text"],
            "kind": elements[i]["kind"],
            "start": elements[i]["start"],
            "end": elements[i]["end"],
            "vars": vars_,
            "types": types,
            "count": len(rows),
            "rows": rows[:MAX_TRACE_ROWS],
        }
        if not ok:
            if elements[i]["kind"] != "atom" and "Ungrounded" in stderr:
                # a constraint/negation whose variables are bound only by a
                # LATER atom; the prefix ending here cannot be evaluated
                step["error"] = ("cannot evaluate yet: this condition uses a "
                                 "variable that is bound by a later atom")
            else:
                step["error"] = stderr[-2000:]
        return step

    with ThreadPoolExecutor(max_workers=4) as pool:
        steps = list(pool.map(run_step, range(len(elements))))
    return {"steps": steps}


# ---------- http ----------

class Handler(BaseHTTPRequestHandler):
    timeout = 60  # a stalled client must not park a handler thread forever

    def log_message(self, format, *args):
        pass  # keep the terminal quiet

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # client hung up, nothing to answer

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            page = (HERE / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
        elif self.path == "/api/meta":
            self.send_json(load_meta())
        elif self.path == "/api/queries":
            self.send_json(load_queries())
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, json.JSONDecodeError, TimeoutError, OSError):
            self.send_json({"error": "bad json"}, 400)
            return
        if not isinstance(req, dict):
            self.send_json({"error": "body must be a json object"}, 400)
            return
        try:
            if self.path == "/api/extract":
                resp = do_extract(req.get("code", ""), req.get("lang", "c"))
            elif self.path == "/api/query":
                resp = do_query(req.get("session", ""), req.get("query", ""),
                                bool(req.get("use_stdlib", True)))
            elif self.path == "/api/trace":
                resp = do_trace(req.get("session", ""), req.get("rule", ""),
                                req.get("context", ""),
                                bool(req.get("use_stdlib", True)))
            elif self.path == "/api/rules":
                query = req.get("query", "")
                decls = known_decls()
                decls.update(parse_decls(query))
                resp = []
                for rule in scan_rules(query):
                    if ":-" not in rule["source"]:
                        continue
                    try:
                        elements = parse_rule(rule["source"], decls)
                    except ValueError:
                        elements = []
                    resp.append({**rule, "elements": [
                        {key: item[key] for key in ("text", "start", "end")}
                        for item in elements
                    ]})
            else:
                resp, code = {"error": "not found"}, 404
                self.send_json(resp, code)
                return
        except Exception as e:  # surface the failure in the UI, don't die
            self.send_json({"error": f"server error: {e}"}, 500)
            return
        self.send_json(resp)


def main():
    ap = argparse.ArgumentParser(description="relic workbench")
    ap.add_argument("--port", type=int, default=7311)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"relic workbench: http://{args.host}:{args.port}")
    if not RELIC.exists():
        print(f"warning: {RELIC} missing, run `make build`")
    if not (SOUFFLE.exists() or shutil.which("souffle")):
        print("warning: souffle not found (no scripts/souffle.sh and not on PATH)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
