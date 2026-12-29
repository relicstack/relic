"""Check both compilation queries against several builds of the same source."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest


ENGINE = Path(__file__).resolve().parents[1]
LIBRARY = ENGINE / "queries"
SOURCE = ENGINE / "tests/cpp/extractor/flag_variants"


def relic(*args):
    process = subprocess.run(
        [ENGINE / "target/release/relic", *args], cwd=ENGINE,
        capture_output=True, text=True, timeout=60,
    )
    if process.returncode:
        raise RuntimeError(process.stderr.strip() or f"relic exited with {process.returncode}")
    return process.stdout


def command(*flags):
    return dict(directory=str(SOURCE), file="unit.c",
                arguments=["clang", *flags, "-c", "unit.c"])


class CompilationQueries(unittest.TestCase):
    def test_command_and_declaration_ids(self):
        commands_query = LIBRARY / "queries/get_compilations.dl"
        globals_query = LIBRARY / "queries/get_compilation_globals.dl"
        for path in (commands_query, globals_query, SOURCE / "unit.c"):
            if not path.is_file():
                self.skipTest(f"missing {path.relative_to(ENGINE)}")

        enabled = command("-DFLAG=1", "-I", ".", "-I", "include")
        disabled = command("-DFLAG=0")
        # A missing forced include fails the build. Give first a unique
        # name so we can identify its partial facts.
        failed = command("-DFLAG=1", "-include", "missing.h", "-Dfirst=partial_first")
        with tempfile.TemporaryDirectory() as work:
            db = Path(work) / "db"
            commands = [enabled, disabled, enabled, failed]
            (Path(work) / "compile_commands.json").write_text(json.dumps(commands))
            relic("create-db", "--compile-commands", work, "--lang", "cpp",
                  "--project-root", SOURCE, "-o", db, "--allow-partial")
            variables = (db / "variables.facts").read_text().splitlines()
            self.assertIn("partial_first", [row.split("\t")[1] for row in variables])

            def query(path, *args):
                result = relic("query", path, "--db", db, "--format", "json", *args)
                return json.loads(result)["result"]

            # Reconstruct each argument list by position. The duplicate command
            # should disappear, but both occurrences of -I must remain.
            rows = query(commands_query)
            units = {row["compilation_id"] for row in rows}
            self.assertEqual(len(units), 3)
            self.assertEqual({row["directory"] for row in rows}, {str(SOURCE)})
            self.assertEqual({row["file"] for row in rows}, {str(SOURCE / "unit.c")})
            builds = {}
            for unit in units:
                args = sorted((row for row in rows if row["compilation_id"] == unit),
                              key=lambda row: row["arg_index"])
                self.assertEqual([row["arg_index"] for row in args], list(range(len(args))))
                status, = {row["succeeded"] for row in args}
                builds[unit] = ([row["argument"] for row in args], status)
            self.assertCountEqual(
                builds.values(),
                [(enabled["arguments"], 1), (disabled["arguments"], 1), (failed["arguments"], 0)],
            )

            # Match the two queries by ID instead of assuming a particular ID order.
            declarations = query(globals_query, "--input", "target_name=first",
                                 "--input", "target_name=second", "--input", "target_name=partial_first")
            self.assertEqual({row["main_file"] for row in declarations}, {str(SOURCE / "unit.c")})
            self.assertCountEqual(
                [(builds[row["compilation_id"]], row["name"]) for row in declarations],
                [((enabled["arguments"], 1), "first"), ((disabled["arguments"], 1), "second")],
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
