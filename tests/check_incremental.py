"""Check that repeated extraction gives the same joins as a clean database."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ENGINE = Path(__file__).resolve().parents[1]
RELIC = ENGINE / os.environ.get("RELIC_TEST_BINARY", "target/release/relic")
EXTRACTOR = ENGINE / os.environ.get(
    "RELIC_TEST_EXTRACTOR", "languages/cpp/extractors/clang/build/relic-cpp-extractor"
)


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.db = self.root / "db"
        self.header = self.root / "common.h"
        self.header.write_text("#define VALUE 7\nextern int helper(int);\n")
        self.definition = self.root / "a.c"
        self.definition.write_text('#include "common.h"\nint helper(int n) { return n + VALUE; }\n')
        (self.root / "b.c").write_text('#include "common.h"\nint caller(void) { return helper(VALUE); }\n')
        (self.root / "c.c").write_text("int untouched = 17;\n")
        self.commands = [self.command(name) for name in ("a.c", "b.c", "c.c")]

    def command(self, name, *flags):
        return dict(directory=str(self.root), file=name, arguments=["clang", *flags, "-c", name])

    def extract(self, reused, extracted, *options, config=None, db=None):
        (self.root / "compile_commands.json").write_text(json.dumps(self.commands))
        process = subprocess.run(
            [RELIC, "create-db", "--lang", "cpp", "--project-root", self.root,
             "--compile-commands", self.root, "-o", db or self.db, *options],
            env=dict(os.environ, RELIC_CONFIG=str(config)) if config else None,
            cwd=ENGINE, text=True, capture_output=True, timeout=60, check=True,
        )
        noun = "command" if reused == 1 else "commands"
        self.assertIn(f"relic: reused {reused} {noun}, extracted {extracted}", process.stderr.splitlines())

    def rows(self, relation, db=None):
        path = (db or self.db) / f"{relation}.facts"
        if relation == "const_values":
            return [[str(field) for field in row] for row in json.loads(path.read_text())]
        return [line.split("\t") for line in path.read_text().splitlines()]

    def normalized_facts(self, db):
        """Check joins across all relations with the same replacement for each ID."""
        schema = "\n".join(path.read_text() for path in sorted((ENGINE / "model/schema").glob("*.dl")))
        columns = {name: {i for i, field in enumerate(fields.split(",")) if field.split(":")[1].strip() == "Id"}
                   for name, fields in re.findall(r"^\.decl\s+(\w+)\(([^)]*)\)", schema, re.MULTILINE)}
        inputs = set(re.findall(r"^\.input\s+(\w+)", schema, re.MULTILINE))
        self.assertEqual(inputs, {path.stem for path in db.glob("*.facts")})
        facts = {name: self.rows(name, db) for name in sorted(inputs - {"compilation_node_ranges"})}
        for row in facts["compilation_timings"]:
            del row[2:]  # Keep the compilation and phase. The measured times can change.
        ids = {row[i] for name, rows in facts.items() for row in rows for i in columns[name]} - {"0"}

        # A fresh extraction can split the same nodes into different
        # ranges. Each node in each range must occur in the facts above.
        members = []
        for unit, first, last in self.rows("compilation_node_ranges", db):
            self.assertIn(unit, ids)
            self.assertLessEqual(int(first), int(last))
            for node in range(int(first), int(last) + 1):
                self.assertIn(str(node), ids)
                members.append((unit, str(node)))
        facts["compilation_nodes"] = members

        # Group IDs by the facts that use them. For example, `files`
        # distinguishes file IDs by path. The next pass can use those
        # groups to distinguish nodes at the same position in two files.
        # Keep `0` separate and preserve numeric values outside `Id` columns.
        groups = dict.fromkeys(ids, 1)

        def replace(name, row):
            return tuple(groups.get(value, 0) if i in columns[name] else value
                         for i, value in enumerate(row))

        count = 1
        while count < len(ids):
            uses = {key: [] for key in ids}
            for name, rows in facts.items():
                for row in rows:
                    values = replace(name, row)
                    for i in columns[name]:
                        if row[i] != "0":
                            uses[row[i]].append((name, i, values))
            signatures = {key: (groups[key], tuple(sorted(entries))) for key, entries in uses.items()}
            order = sorted(set(signatures.values()))
            # Each ID needs a unique replacement to check every join.
            self.assertGreater(len(order), count, "The facts cannot distinguish all IDs")
            count = len(order)
            numbers = {signature: i for i, signature in enumerate(order, 1)}
            groups = {key: numbers[signature] for key, signature in signatures.items()}
        return {name: sorted(replace(name, row) for row in rows) for name, rows in facts.items()}

    def check_clean_rebuild(self, count):
        """Compare every fact with a fresh extraction of the same commands."""
        clean = self.root / "clean"
        self.extract(0, count, "--rebuild", db=clean)
        incremental = self.normalized_facts(self.db)
        for name, rows in self.normalized_facts(clean).items():
            self.assertEqual(incremental[name], rows, name)

    def membership(self):
        files = dict(self.rows("files"))
        result = {}
        for command, file, _, _ in self.rows("compilations"):
            nodes = set()
            for owner, first, last in self.rows("compilation_node_ranges"):
                if owner == command:
                    nodes.update(str(i) for i in range(int(first), int(last) + 1))
            result[Path(files[file]).name] = nodes
        return result

    # Compare source positions, call targets and command membership without
    # assuming the clean and incremental databases assign the same IDs.
    def joins(self):
        files = dict(self.rows("files"))
        names = {key: name for key, name, *_ in self.rows("functions")}
        locations = {key: (files[file], *pos) for key, file, *pos in self.rows("locations")}
        nodes = self.membership()

        def uses(key):
            return sorted(source for source, ids in nodes.items() if key in ids)

        return (
            sorted((locations[node], names[caller], names[target], uses(node))
                   for node, caller, target, _ in self.rows("calls")),
            sorted((locations[node], names[function], definition, uses(node))
                   for node, function, definition in self.rows("func_decls")),
            sorted((locations[node], value, uses(node)) for node, value, _ in self.rows("const_values")),
            sorted(files.values()),
        )

    def test_fact_comparison_ignores_row_order_but_checks_call_targets(self):
        self.extract(0, 3)
        expected = self.normalized_facts(self.db)
        for name in ("compilations", "files", "locations", "compilation_node_ranges"):
            path = self.db / f"{name}.facts"
            path.write_bytes(b"".join(reversed(path.read_bytes().splitlines(keepends=True))))
        self.assertEqual(self.normalized_facts(self.db), expected)

        # Reverse the call from `caller` to `helper`. The ID set stays
        # the same, but the join from `calls` to `functions` must change.
        (node, caller, target, kind), = self.rows("calls")
        (self.db / "calls.facts").write_text(f"{node}\t{target}\t{caller}\t{kind}\n")
        self.assertNotEqual(self.normalized_facts(self.db), expected)

    def test_change_declaration_owner(self):
        self.extract(0, 3)
        before = self.joins()
        self.definition.write_text('#include "common.h"\nint helper(int n) { return n - VALUE; }\n')
        self.extract(2, 1)
        self.check_clean_rebuild(3)
        self.assertEqual(self.joins(), before)
        expressions = {text for _, text, _ in self.rows("expr_text")}
        self.assertIn("n - VALUE", expressions)
        self.assertNotIn("n + VALUE", expressions)
        calls, declarations, _, _ = before
        self.assertEqual([row[1:] for row in calls], [("caller", "helper", ["b.c"])])
        self.assertEqual([row[1:] for row in declarations if row[2] == "0"],
                         [("helper", "0", ["a.c", "b.c"])])

        # Removing the first includer makes the next command responsible
        # for the declaration. Its call must still refer to the same name.
        first = self.commands.pop(0)
        self.extract(1, 1)
        calls, declarations, _, files = self.joins()
        self.assertNotIn(str(self.definition), files)
        self.assertEqual([row[1:] for row in calls], [("caller", "helper", ["b.c"])])
        self.assertEqual([row[1:] for row in declarations if row[2] == "0"],
                         [("helper", "0", ["b.c"])])
        self.check_clean_rebuild(2)
        self.commands.insert(0, first)
        self.extract(1, 2)
        self.assertEqual(self.joins(), before)
        self.check_clean_rebuild(3)

    def test_failed_first_includer(self):
        source = self.definition.read_text()
        self.extract(0, 3)
        expected = self.joins()
        self.definition.write_text(source + "#error failed after include\n")
        # A failed visit loses its declaration. The next command must
        # supply the prototype. Retry the failure on every run.
        for reused in (1, 2):
            self.extract(reused, 3 - reused)
            self.assertFalse(self.membership()["a.c"])
            self.assertEqual([row[1:] for row in self.joins()[1] if row[2] == "0"],
                             [("helper", "0", ["b.c"])])
            self.assertTrue(self.rows("diagnostics"))
        self.check_clean_rebuild(3)
        self.definition.write_text(source)
        self.extract(1, 2)
        self.assertEqual(self.joins(), expected)
        self.assertFalse(self.rows("diagnostics"))

    def test_header_and_clean_rebuild(self):
        self.extract(0, 3)
        self.header.write_text("#define VALUE 9\nextern int helper(int);\n")
        self.extract(1, 2)
        incremental = self.joins()
        self.assertCountEqual([row[1] for row in incremental[2]], ["9", "9", "17"])
        self.check_clean_rebuild(3)
        self.extract(0, 3, "--rebuild")
        self.assertEqual(self.joins(), incremental)

    def test_move_extractor_with_builtin_headers(self):
        if os.statvfs(self.root).f_flag & getattr(os, "ST_NOEXEC", 0):
            self.skipTest("The temporary filesystem has `noexec` set. It cannot run the copied extractor.")
        self.definition.write_text("#include <relic_test_resource.h>\nint NAME;\n")
        self.commands = [self.command("a.c")]
        for name in ("left", "right"):
            install = self.root / name
            binary = install / "bin" / EXTRACTOR.name
            binary.parent.mkdir(parents=True)
            shutil.copy(EXTRACTOR, binary)
            # Ask the copied extractor for Clang's resource directory.
            # Its name can change with the version and installation layout.
            probe = subprocess.run(
                [binary, self.root / "c.c", "--", "-v"], cwd=install,
                text=True, capture_output=True, timeout=60, check=True,
            )
            match = re.search(r'"-resource-dir" "([^"]+)"', probe.stderr)
            self.assertIsNotNone(match, probe.stderr)
            include = (Path(match[1]) / "include").resolve()
            self.assertTrue(include.is_relative_to(install), include)
            include.mkdir(parents=True)
            (include / "relic_test_resource.h").write_text(f"#define NAME {name}\n")
            config = install / "relic.toml"
            config.write_text(f'[languages.cpp]\nextractor = "bin/{binary.name}"\n')
            self.extract(0, 1, config=config)
            self.assertEqual([row[1] for row in self.rows("variables")], [name])
            self.extract(1, 0, config=config)

    def test_omitted_environment_values(self):
        def wrapped(value):
            entry = self.command("c.c")
            entry["arguments"][:0] = ["env", f"EXTRA={value}"]
            return entry

        # A saved build command contains `<omitted>` for an unsupported
        # environment setting. Reading the saved command must give the
        # same result as reading the original command from the build.
        self.commands = [wrapped("first")]
        self.extract(0, 1)
        self.commands = [wrapped("<omitted>")]
        self.extract(1, 0)
        # Two distinct commands can have identical recorded arguments.
        # Preserve both command records and reuse each one separately.
        self.commands = [wrapped("second"), wrapped("third")]
        self.extract(1, 1)
        self.commands = [wrapped("fourth"), wrapped("fifth")]
        self.extract(2, 0)
        units = {unit for unit, *_ in self.rows("compilations")}
        self.assertEqual(len(units), 2)
        for relation in ("compilation_args", "compilation_original_args"):
            self.assertCountEqual([(unit, arg) for unit, _, arg in self.rows(relation) if arg.startswith("EXTRA=")],
                                  [(unit, "EXTRA=<omitted>") for unit in units])

    def test_command_variants_and_deletion(self):
        (self.root / "variant.c").write_text("int NAME = INITIAL;\n")

        def variant(name, value):
            return self.command("variant.c", f"-DNAME={name}", f"-DINITIAL={value}")

        left, right = variant("left", 1), variant("right", 2)
        self.commands = [left, right, right]
        self.extract(0, 2)
        self.commands = [variant("left", 3), right]
        self.extract(1, 1)
        self.assertCountEqual([value for _, value, _ in self.rows("const_values")], ["2", "3"])
        self.check_clean_rebuild(2)
        self.commands = [right]
        self.extract(1, 0)
        self.assertEqual([name for _, name, *_ in self.rows("variables")], ["right"])
        self.assertEqual([value for _, value, _ in self.rows("const_values")], ["2"])
        self.check_clean_rebuild(1)
        self.commands.clear()
        self.extract(0, 0)
        for relation in ("files", "variables", "const_values", "compilations", "compilation_node_ranges"):
            self.assertEqual(self.rows(relation), [], relation)

    def test_unchanged_and_damaged_database(self):
        self.extract(0, 3)
        previous = (self.db / "compilations.facts").resolve()
        expected = self.joins()
        self.extract(3, 0)
        self.assertEqual((self.db / "compilations.facts").resolve(), previous)
        # Both a damaged command and a damaged public fact file must
        # prevent the extractor from accepting an unchanged database.
        cache = previous.parent / "cache"
        command = next(path for path in cache.iterdir() if path.name != "index")
        command.write_bytes(b"truncated")
        self.extract(0, 3)
        self.assertEqual(self.joins(), expected)
        (self.db / "functions.facts").write_text("")
        self.extract(0, 3)
        self.assertEqual(self.joins(), expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
