"""Compare each query's JSON results with the query library's source fixtures."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
QUERIES = ROOT / "queries" / "queries"
TESTS = ROOT / "queries" / "tests" / "cpp"


def relic(*args):
    process = subprocess.run(
        [ROOT / "target/release/relic", *args], cwd=ROOT, timeout=60,
        capture_output=True, text=True,
    )
    if process.returncode:
        raise ValueError(process.stderr.strip() or f"relic exited with {process.returncode}")
    return process.stdout


def check_case(query, db, case):
    columns = case["columns"]
    expected = case["rows"]
    if (not isinstance(case["case"], str) or not case["case"].strip()
            or not isinstance(columns, list) or not columns or len(set(columns)) != len(columns)):
        raise ValueError("supply a case name and distinct columns")
    if not isinstance(expected, list) or any(
        not isinstance(row, list) or len(row) != len(columns) for row in expected
    ):
        raise ValueError("each expected row must have one value per column")
    args = []
    for key, value in case.get("input", {}).items():
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", key) or not isinstance(value, str):
            raise ValueError("expected an input relation name and a string value")
        args.extend(["--input", f"{key}={value}"])
    output = json.loads(relic("query", query, "--db", db, "--format", "json", *args))
    if len(output) != 1:
        raise ValueError(f"expected a single output relation, got {list(output)}")
    actual = Counter()
    for row in next(iter(output.values())):
        values = tuple(
            Path(row[col]).name if col in {"file", "includer_file"} else row[col]
            for col in columns
        )
        actual[values] += 1
    wanted = Counter(map(tuple, expected))
    if actual != wanted:
        raise ValueError(
            f"{columns}\n  missing {list((wanted - actual).elements())}"
            f"\n  unexpected {list((actual - wanted).elements())}"
        )


def check_query(name):
    folder = TESTS / name
    cases = json.loads((folder / "expected.json").read_text())
    c_sources = sorted(folder.glob("*.c"))
    cpp_sources = sorted(folder.glob("*.cpp"))
    if not c_sources or not cpp_sources:
        raise ValueError("include both C and C++ source examples")
    if not isinstance(cases, list) or not any(case["rows"] for case in cases):
        raise ValueError("each query needs at least one positive result")
    with tempfile.TemporaryDirectory() as db:
        relic("create-db", *c_sources, *cpp_sources, "--lang", "cpp", "--project-root", folder, "-o", db)
        for case in cases:
            try:
                check_case(QUERIES / f"{name}.dl", db, case)
            except (KeyError, ValueError, TypeError) as error:
                raise ValueError(f"{case.get('case', 'unnamed')} — {error}") from error
    return len(cases)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="*", help="query names without .dl (default: all)")
    args = parser.parse_args()
    available = {path.stem for path in QUERIES.glob("*.dl")}
    if not TESTS.is_dir() or not available or set(args.names) - available:
        parser.error("check the query checkout and query names")
    if not args.names:
        stale = {p.name for p in TESTS.iterdir() if p.is_dir()} - available
        if stale:
            parser.error(f"directories without queries: {sorted(stale)}")
    names = args.names or sorted(available)
    failures = 0
    count = 0
    for name in names:
        try:
            count += check_query(name)
        except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as error:
            print(f"FAIL {name}: {error}", file=sys.stderr)
            failures += 1
    print(f"{len(names) - failures}/{len(names)} queries passed ({count} cases)")
    return int(failures > 0)


if __name__ == "__main__":
    sys.exit(main())
