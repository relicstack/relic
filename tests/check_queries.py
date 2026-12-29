"""Compare each query's JSON results with the query library's source fixtures."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from unittest import SkipTest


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
    query = QUERIES / f"{name}.dl"
    folder = TESTS / name
    expected = folder / "expected.json"
    for path in (query, expected):
        if not path.is_file():
            raise SkipTest(f"missing {path.name}")
    c_sources = sorted(folder.glob("*.c"))
    cpp_sources = sorted(folder.glob("*.cpp"))
    if not c_sources or not cpp_sources:
        raise SkipTest("missing C or C++ source examples")
    cases = json.loads(expected.read_text())
    if not isinstance(cases, list) or not any(case["rows"] for case in cases):
        raise ValueError("each query needs at least one positive result")
    with tempfile.TemporaryDirectory() as db:
        relic("create-db", *c_sources, *cpp_sources, "--lang", "cpp", "--project-root", folder, "-o", db)
        for case in cases:
            try:
                check_case(query, db, case)
            except (KeyError, ValueError, TypeError) as error:
                raise ValueError(f"{case.get('case', 'unnamed')} — {error}") from error
    return len(cases)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="*", help="query names without .dl (default: all)")
    args = parser.parse_args()
    available = {path.stem for path in QUERIES.glob("*.dl") if path.is_file()}
    if not available:
        parser.error("check the query library checkout")
    fixtures = {p.name for p in TESTS.glob("*") if p.is_dir()}
    if set(args.names) - available - fixtures:
        parser.error("unknown query name")
    # A fixture can arrive before its query when the two repositories change
    # together. Report that case even when there is no .dl file to discover.
    names = args.names or sorted(available | fixtures)
    failures = 0
    skipped = 0
    count = 0
    for name in names:
        try:
            count += check_query(name)
        except SkipTest as error:
            print(f"SKIP {name}: {error}")
            skipped += 1
        except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as error:
            print(f"FAIL {name}: {error}", file=sys.stderr)
            failures += 1
    print(f"{len(names) - failures - skipped}/{len(names)} queries passed ({count} cases, {skipped} skipped)")
    return int(failures > 0)


if __name__ == "__main__":
    sys.exit(main())
