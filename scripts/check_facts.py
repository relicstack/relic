"""Check the C/C++ extractor's raw facts against the engine schema."""

import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/cpp"


class FactTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sources = sorted(
            source
            for folder in ("extractor", "schema")
            for source in (FIXTURES / folder).iterdir()
            if source.suffix in {".c", ".cpp"}
        )
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp)
            subprocess.run(
                [ROOT / "target/release/relic", "create-db", *sources,
                 "--lang", "cpp", "--project-root", FIXTURES, "-o", db],
                cwd=ROOT, check=True, timeout=60,
            )
            cls.metadata = json.loads((db / "relic-db.json").read_text())
            cls.facts = {
                path.stem: [line.split("\t") for line in path.read_text().splitlines()]
                for path in db.glob("*.facts")
            }

    def test_schema(self):
        self.assertEqual(self.metadata["schema_version"], 1)
        schema = "\n".join(
            (ROOT / "model/schema" / name).read_text() for name in ("core.dl", "cpp.dl")
        )
        arities = {
            name: len(fields.split(","))
            for name, fields in re.findall(r"^\.decl\s+(\w+)\(([^)]*)\)", schema, re.M)
        }
        inputs = set(re.findall(r"^\.input\s+(\w+)", schema, re.M))
        self.assertEqual(inputs, set(self.facts))
        for name, rows in self.facts.items():
            for line, row in enumerate(rows, 1):
                self.assertEqual(len(row), arities[name], f"{name}.facts line {line}")

    def test_folders(self):
        self.assertCountEqual(
            [path for _, path in self.facts["folders"]],
            [str(FIXTURES / "extractor"), str(FIXTURES / "schema")],
        )

    def test_variadic(self):
        flags = {name: flag for _, name, _, flag in self.facts["functions"]}
        self.assertEqual(flags["report"], "1")
        self.assertEqual(flags["classify"], "0")

    def test_branch_edges(self):
        functions = {fid: name for fid, name, _, _ in self.facts["functions"]}
        text = {node: source for node, source, _ in self.facts["expr_text"]}
        self.assertCountEqual(
            [text[succ] for pred, succ, owner in self.facts["cfg_edge"]
             if functions[owner] == "classify" and text.get(pred) == "n"],
            ["0", "1"],
        )

    def test_aggregate_ids(self):
        variables = {var: name for var, name, *_ in self.facts["variables"]}
        roots = {variables[var]: expr for var, expr, _ in self.facts["var_inits"]}
        fields = {fid: name for fid, name, *_ in self.facts["fields"]}
        values = {expr: value for expr, value, _ in self.facts["const_values"]}
        self.assertCountEqual(
            [(fields[fid], values[expr], pos, designated)
             for agg, expr, fid, pos, designated in self.facts["field_inits"]
             if agg == roots["pair"]],
            [("right", "7", "0", "1"), ("left", "8", "1", "1")],
        )
        self.assertCountEqual(
            [(index, values[expr], pos, designated)
             for agg, expr, index, pos, designated in self.facts["element_inits"]
             if agg == roots["values"]],
            [("2", "9", "0", "1"), ("3", "10", "1", "0")],
        )

    def test_assignments(self):
        variables = {var: name for var, name, *_ in self.facts["variables"]}
        targets = {ref: variables[var] for ref, var, _ in self.facts["decl_refs_var"]}
        values = {expr: value for expr, value, _ in self.facts["const_values"]}
        self.assertCountEqual(
            [(targets[lhs], targets.get(rhs), values.get(rhs)) for lhs, rhs, _ in self.facts["assigns"]],
            [("counter", "increment", None), ("ptr", None, "0"),
             ("ptr", "other", None), ("slot", None, "0")],
        )
        self.assertCountEqual(
            [(targets[lhs], op) for lhs, _, op, _ in self.facts["modifies"]],
            [("counter", "inc"), ("counter", "+=")],
        )

    def test_macro_definition(self):
        macros = [(mid, body) for mid, name, _, body in self.facts["macros"] if name == "SUM"]
        self.assertEqual(len(macros), 1)
        macro, body = macros[0]
        self.assertEqual(body, "((a) + (b))")
        self.assertEqual(
            [(start, end) for mid, _, start, _, end, _ in self.facts["locations"] if mid == macro],
            [("3", "5")],
        )

    def test_macro_expressions(self):
        text = {node: source for node, source, _ in self.facts["expr_text"]}
        functions = {fid: name for fid, name, _, _ in self.facts["functions"]}
        self.assertEqual(
            [text[node] for node, func in self.facts["returns"] if functions[func] == "twice"],
            ["(x) * 2"],
        )
        self.assertEqual(
            [text[arg] for _, pos, arg, func in self.facts["call_args"]
             if functions[func] == "update" and pos == "0"],
            ["increment"],
        )


if __name__ == "__main__":
    unittest.main()
