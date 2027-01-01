"""Check the C/C++ extractor's raw facts against the engine schema."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/cpp"
# When `RELIC_CONFIG` selects another build, set `RELIC_TEST_EXTRACTOR` to
# the same executable for direct tests. Relative paths start at `ROOT`.
EXTRACTOR = ROOT / os.environ.get(
    "RELIC_TEST_EXTRACTOR", "languages/cpp/extractors/clang/build/relic-cpp-extractor"
)


def read_facts(path):
    if path.stem == "const_values":
        return [[str(cell) for cell in row] for row in json.loads(path.read_text())]
    return [line.split("\t") for line in path.read_text().splitlines()]


class FactTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Compile the top-level examples together. CompilationTests runs the
        # subdirectories separately because some cases must fail to compile.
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
                path.stem: read_facts(path)
                for path in db.glob("*.facts")
            }

    def test_schema(self):
        self.assertEqual(self.metadata["schema_version"], 31)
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
        # A system header contributes its own directory, which varies by toolchain.
        expected = {FIXTURES, FIXTURES / "extractor", FIXTURES / "schema"}
        expected.update(Path(path).parent for _, _, _, path, _ in self.facts["includes"] if path)
        self.assertCountEqual([Path(path) for _, path in self.facts["folders"]], expected)

    def test_variadic(self):
        flags = {name: flag for _, name, _, flag in self.facts["functions"]}
        self.assertEqual(flags["report"], "1")
        self.assertEqual(flags["classify"], "0")

    def test_function_declaration_types(self):
        declarations = {d for d, _, _ in self.facts["func_decls"]}
        links = self.facts["func_decl_types"]
        self.assertCountEqual([d for d, _ in links], declarations)
        signatures = {t for _, t in links}
        self.assertNotIn("0", signatures)
        self.assertTrue(signatures.issubset(t for t, _ in self.facts["types"]))
        self.assertTrue(signatures.issubset(t for t, _ in self.facts["func_ret_types"]))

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
            [("5", "7")],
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


class CompilationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.db = self.root / "db"
        self.source = self.root / "unit.c"

    def load_fixture(self, name):
        # Preserve relative include paths. Copy only files so a read-only
        # checkout still leaves the temporary project writable.
        folder = FIXTURES / "extractor" / name
        if not (folder / self.source.name).is_file():
            self.skipTest(f"missing {name}/{self.source.name}")
        for source in folder.rglob("*"):
            if source.is_file():
                target = self.root / source.relative_to(folder)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)

    def relic(self, *args):
        return subprocess.run(
            [ROOT / "target/release/relic", *args], cwd=ROOT, timeout=60,
            check=True, text=True, capture_output=True,
        ).stdout

    def extract(self, *commands, allow_partial=False):
        if commands:
            (self.root / "compile_commands.json").write_text(json.dumps(commands))
            inputs = ["--compile-commands", self.root]
        else:
            inputs = [self.source, self.source]
        if allow_partial:
            inputs.append("--allow-partial")
        self.relic("create-db", *inputs, "--lang", "cpp", "--project-root", self.root,
                   "-o", self.db)

    def command(self, *flags, directory=None):
        return dict(directory=str(directory or self.root), file=str(self.source),
                    arguments=["clang", *flags, "-c", str(self.source)])

    def rows(self, name):
        return read_facts(self.db / f"{name}.facts")

    def membership(self):
        for unit, first, last in self.rows("compilation_node_ranges"):
            self.assertLessEqual(int(first), int(last))
            for node in range(int(first), int(last) + 1):
                yield unit, str(node)

    def conditional_rows(self):
        # Use source lines to show which #if each directive belongs to.
        # An opening line of 0 means there is no opening fact to join.
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        lines["0"] = 0
        return [(lines[node], kind, lines[opener], int(taken))
                for node, kind, _, opener, taken in self.rows("preproc_conds")]

    def initializer_paths(self):
        names = {vid: name for vid, name, *_ in self.rows("variables")}
        fields = {fid: name for fid, name, *_ in self.rows("fields")}
        text = {expr: value for expr, value, _ in self.rows("expr_text")}
        kinds = {expr: kind for expr, kind, _ in self.rows("exprs")}
        locations = {node for node, *_ in self.rows("locations")}
        children = {}
        for parent, child, field, *_ in self.rows("field_inits"):
            part = "." + fields[field] if fields[field] else ""
            children.setdefault(parent, []).append((part, child))
        for parent, child, index, *_ in self.rows("element_inits"):
            children.setdefault(parent, []).append((f"[{index}]", child))

        def walk(expr, path):
            self.assertIn(expr, locations)
            if expr in children:
                self.assertEqual(kinds[expr], "InitListExpr")
                for part, child in children[expr]:
                    yield from walk(child, path + part)
            else:
                yield path, text[expr]

        return [leaf for var, root, _ in self.rows("var_inits") for leaf in walk(root, names[var])]

    def test_range_evaluates_once(self):
        self.load_fixture("array_ranges")
        self.extract(self.command("-std=gnu11"))
        call, = [expr for expr, *_ in self.rows("calls")]
        text = {expr: value for expr, value, _ in self.rows("expr_text")}
        self.assertEqual(text[call], "next()")
        # All three destinations use the same call. The next written
        # initializer has position 1 and starts after the range.
        self.assertCountEqual([(index, pos, flag) for _, value, index, pos, flag in self.rows("element_inits")
                               if value == call], [(i, "0", "1") for i in "123"])
        self.assertCountEqual([(index, pos, flag, text[value]) for _, value, index, pos, flag in self.rows("element_inits")
                               if pos == "1"], [("4", "1", "0", "8"), ("4", "1", "0", "9")])

    def test_inclusive_source_spans(self):
        self.load_fixture("source_spans")
        self.extract()
        spans = {node: tuple(map(int, coords)) for node, _, *coords in self.rows("locations")}
        self.assertCountEqual([spans[node] for node, kind, _ in self.rows("exprs")
                               if kind in {"IntegerLiteral", "StringLiteral"}], [
            (6, 9, 6, 11), (7, 9, 7, 14), (8, 9, 8, 15), (9, 14, 10, 2), (11, 11, 11, 16),
        ])
        self.assertCountEqual([spans[node] for node, *_ in self.rows("comments")],
                              [(1, 1, 1, 79), (2, 1, 2, 85),
                               (6, 14, 6, 18), (7, 17, 7, 22), (12, 1, 13, 11)])
        self.assertCountEqual([spans[node] for node, *_ in self.rows("macros")],
                              [(3, 1, 3, 18), (4, 1, 4, 17), (5, 1, 5, 13)])

    def test_line_directive_spans(self):
        for name, end in [("unit.c", (3, 1)), ("other.c", (1, 1))]:
            with self.subTest(name=name):
                self.source.write_text('int f(void) {\n#line 2 "' + name + '"\n  return 1;\n}\n')
                self.extract(self.command())
                func, = [node for node, *_ in self.rows("functions")]
                self.assertEqual([tuple(map(int, coords)) for node, _, *coords in self.rows("locations")
                                  if node == func], [(1, 1, *end)])

    def test_typeof_operands(self):
        self.load_fixture("typeof_operands")
        self.extract()
        uses = {node: func for node, _, func in self.rows("type_uses")}
        text = {node: value for node, value, _ in self.rows("expr_text")}
        types = dict(self.rows("types"))
        self.assertCountEqual([(text[expr], uses[use] == "0", flag)
                               for use, expr, flag in self.rows("typeof_exprs")], [
            ("word", True, "0"), ("other", True, "0"),
            ("word + 1", False, "0"), ("(int)other", False, "0"),
        ])
        self.assertEqual([(types[t], uses[use], flag) for use, t, flag in self.rows("typeof_types")],
                         [("long", "0", "0")])

    def test_typeof_unqual(self):
        self.source.write_text("const int n = 0; typeof_unqual((n)) a; typeof_unqual(const int) b;")
        self.extract(self.command("-std=c23"))
        types = dict(self.rows("types"))
        uses = {use: types[t] for use, t, _ in self.rows("type_uses")}
        refs = {ref: var for ref, var, _ in self.rows("decl_refs_var")}
        names = {var: name for var, name, *_ in self.rows("variables")}
        self.assertEqual([(uses[u], names[refs[e]], flag) for u, e, flag in self.rows("typeof_exprs")],
                         [("int", "n", "1")])
        self.assertEqual([(uses[u], types[t], flag) for u, t, flag in self.rows("typeof_types")],
                         [("int", "const int", "1")])

    def test_typeof_command_changes(self):
        self.source.write_text("int word; OP(word) x; OP(int) y;")
        self.extract(self.command("-std=c23", "-DOP=typeof"),
                     self.command("-std=c23", "-DOP=typeof_unqual"))
        members = set(self.membership())
        for relation in ("typeof_exprs", "typeof_types"):
            self.assertCountEqual([(flag, arg) for use, _, flag in self.rows(relation)
                                   for unit, _, arg in self.rows("compilation_args")
                                   if arg.startswith("-DOP=") and (unit, use) in members],
                                  [("0", "-DOP=typeof"), ("1", "-DOP=typeof_unqual")])

    def test_typeof_selection(self):
        self.source.write_text("""\
int a; double b;
__typeof__(_Generic(0, int: a, default: b)) x;
__typeof__(__builtin_choose_expr(1, a, b)) y;
""")
        self.extract()
        kinds = {node: kind for node, kind, _ in self.rows("exprs")}
        self.assertCountEqual([kinds[expr] for _, expr, _ in self.rows("typeof_exprs")],
                              ["GenericSelectionExpr", "ChooseExpr"])

    def test_vector_layout(self):
        self.load_fixture("vector_layout")
        with self.source.open("a") as source:
            source.write("""\
typedef float Triple __attribute__((ext_vector_type(3)));
const Triple padded;
typedef _Bool Mask __attribute__((ext_vector_type(8)));
Mask packed;
int array[4];
""")
        self.extract(self.command("-target", "x86_64-linux-gnu"))
        elements = {t: element for t, kind, element in self.rows("derived_types") if kind == "Vector"}
        names = dict(self.rows("types"))
        layout = {t: tuple(map(int, sizes)) for t, *sizes in self.rows("vector_sizes")}
        self.assertCountEqual([(name, names[elements[t]], layout[t]) for _, name, _, t, _ in self.rows("variables")
                               if t in layout], [
            ("lanes", "int", (4, 16, 16)), ("samples", "float", (4, 16, 16)),
            ("bytes", "unsigned char", (8, 8, 8)), ("plain", "int", (4, 16, 16)),
            ("qualified", "int", (4, 16, 16)), ("padded", "float", (3, 16, 16)),
            ("packed", "_Bool", (8, 1, 1)),
        ])
        self.assertTrue(set(layout).isdisjoint(t for t, *_ in self.rows("array_sizes")))

    def test_complex_target_alignment(self):
        self.source.write_text("""\
typedef _Complex double Number __attribute__((aligned(64)));
Number aligned;
_Complex double plain;
_Complex long double wide;
""")
        self.extract(self.command("-target", "i386-linux-gnu"))
        variables = {name: t for _, name, _, t, _ in self.rows("variables")}
        self.assertEqual(variables["aligned"], variables["plain"])
        self.assertCountEqual(self.rows("complex_sizes"), [
            [variables["plain"], "16", "4"], [variables["wide"], "24", "4"],
        ])

    def test_complex_layout(self):
        self.load_fixture("complex_layout")
        with self.source.open("a") as source:
            source.write("_Complex int integer; _Complex double data[2]; double real;")
        self.extract(self.command("-target", "x86_64-linux-gnu"))
        variables = {name: t for _, name, _, t, _ in self.rows("variables")}
        types = dict(self.rows("types"))
        parts = {t: base for t, kind, base in self.rows("derived_types") if kind == "Complex"}
        layout = {t: (types[parts[t]], int(size), int(align)) for t, size, align in self.rows("complex_sizes")}
        self.assertEqual(layout[variables["single"]], ("float", 8, 4))
        self.assertEqual(layout[variables["pair"]], ("double", 16, 8))
        self.assertEqual(layout[variables["wide"]], ("long double", 32, 16))
        self.assertEqual(layout[variables["qualified"]], ("double", 16, 8))
        self.assertEqual(layout[variables["integer"]], ("int", 8, 4))
        self.assertIn([variables["data"], "Array", variables["pair"]], self.rows("derived_types"))
        self.assertNotIn(variables["real"], layout)

    def test_builtin_returns(self):
        self.load_fixture("builtin_returns")
        self.extract()
        builtins = {fid for fid, name, *_ in self.rows("functions") if name.startswith("__builtin_")}
        self.assertTrue(builtins.issubset(fid for fid, in self.rows("builtin_functions")))
        names = {fid: name for fid, name, *_ in self.rows("functions")}
        types = dict(self.rows("types"))
        self.assertCountEqual([(names[fid], types[t]) for fid, t in self.rows("func_ret") if fid in builtins], [
            ("__builtin_abs", "int"), ("__builtin_labs", "long"),
            ("__builtin_sqrtf", "float"), ("__builtin_trap", "void"),
        ])
        self.assertTrue(builtins.isdisjoint(node for node, *_ in self.rows("locations")))
        self.assertTrue(builtins.isdisjoint(fid for _, fid, _ in self.rows("func_decls")))

    def test_external_function_returns(self):
        with tempfile.TemporaryDirectory() as external:
            (Path(external) / "api.h").write_text("long fetch(void); int *lookup(int);")
            self.source.write_text('#include "api.h"\nlong (*fp)(void) = fetch; int *run(void) { return lookup(1); }')
            self.extract(self.command("-I", external))
        names = {fid: name for fid, name, *_ in self.rows("functions")}
        types = dict(self.rows("types"))
        self.assertCountEqual([(names[fid], types[t]) for fid, t in self.rows("func_ret")],
                              [("fetch", "long"), ("lookup", "int *"), ("run", "int *")])
        self.assertEqual([names[fid] for _, fid, _ in self.rows("func_decls")], ["run"])

    def test_generic_builtin_result(self):
        self.source.write_text("""\
int f(int n) { return __builtin_elementwise_abs(n); }
long g(long n) { return __builtin_elementwise_abs(n); }
int h(int *n) { return __builtin_add_overflow(*n, 1, n); }
int *a(int *p) { return __builtin_launder(p); }
long *b(long *p) { return __builtin_launder(p); }
int *c(int *p) { return __builtin_addressof(*p); }
""")
        self.extract()
        types = dict(self.rows("types"))
        names = {fid: name for fid, name, *_ in self.rows("functions")}
        calls = {call: names[callee] for call, _, callee, _ in self.rows("calls")}
        self.assertCountEqual([(calls[e], types[t]) for e, t, *_ in self.rows("expr_types") if e in calls], [
            ("__builtin_elementwise_abs", "int"), ("__builtin_elementwise_abs", "long"),
            ("__builtin_add_overflow", "_Bool"), ("__builtin_launder", "int *"),
            ("__builtin_launder", "long *"), ("__builtin_addressof", "int *"),
        ])
        self.assertEqual([(names[fid], types[t]) for fid, t in self.rows("func_ret")
                          if names[fid].startswith("__builtin")], [])

    def test_function_prototypes(self):
        self.load_fixture("prototypes")
        self.extract(self.command("-std=c17"))
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        sites = {decl: func for decl, func, _ in self.rows("func_decls")}
        self.assertCountEqual([(lines[d], kind) for d, kind in self.rows("func_prototypes")], [
            (3, "none"), (4, "written"), (5, "written"), (6, "written"),
            (7, "none"), (8, "written"), (9, "inherited"), (10, "none"),
            (11, "written"), (13, "written"),
        ])
        self.assertEqual(len({sites[d] for d in sites if lines[d] in (7, 8, 9)}), 1)
        signatures = {lines[d]: t for d, t in self.rows("func_decl_types")}
        types = dict(self.rows("types"))
        self.assertEqual([types[signatures[line]] for line in (3, 4, 5, 6)],
                         ["int ()", "int (void)", "int (int)", "int (int, ...)"])
        self.assertEqual(len({signatures[line] for line in (3, 4, 5, 6)}), 4)
        self.assertEqual(signatures[13], signatures[5])

    def test_function_types_at_redeclarations(self):
        self.source.write_text("""\
int f();
int f(int n);
int f();
int f(int x) { return x; }
int (*callback)(int) = f;
""")
        self.extract(self.command("-std=c17"))
        sites = self.rows("func_decls")
        self.assertEqual(len({f for _, f, _ in sites}), 1)
        links = self.rows("func_decl_types")
        self.assertCountEqual([d for d, _ in links], [d for d, _, _ in sites])
        lines = {d: int(line) for d, _, line, *_ in self.rows("decl_names")}
        signatures = {lines[d]: t for d, t in links}
        first, prototype = signatures[1], signatures[2]
        self.assertNotEqual(first, prototype)
        self.assertEqual(signatures, {1: first, 2: prototype, 3: prototype, 4: prototype})
        types = dict(self.rows("types"))
        self.assertCountEqual([(t, types[r]) for t, r in self.rows("func_ret_types")],
                              [(first, "int"), (prototype, "int")])
        self.assertEqual([(t, i, types[p]) for t, i, p in self.rows("func_param_types")],
                         [(prototype, "0", "int")])
        pointer, = [t for _, name, _, t, _ in self.rows("variables") if name == "callback"]
        self.assertIn([pointer, "Pointer", prototype], self.rows("derived_types"))

    def test_function_types_with_unnamed_records_in_a_macro(self):
        (self.root / "shared.h").write_text("""\
#define DECL(name, T) int name(struct { T n; } *);
#define ALL DECL(first, int) DECL(second, long) DECL(third, int)
ALL
_Static_assert(!__builtin_types_compatible_p(__typeof__(first), __typeof__(third)), "distinct");
""")
        self.source.write_text('#include "shared.h"\n__typeof__(first) *callback = first;\n')
        flags = ("-std=c17", "--target=x86_64-linux-gnu")
        first = self.command(*flags)
        self.source = self.root / "other.c"
        self.source.write_text('#include "shared.h"\n')
        self.extract(first, self.command(*flags))
        names = {f: name for f, name, *_ in self.rows("functions")}
        links = dict(self.rows("func_decl_types"))
        signatures = {names[f]: links[d] for d, f, _ in self.rows("func_decls")}
        self.assertCountEqual(signatures, ["first", "second", "third"])
        self.assertEqual(len(set(signatures.values())), 3)
        self.assertCountEqual(links.values(), signatures.values())
        pointers = {p: t for p, kind, t in self.rows("derived_types") if kind == "Pointer"}
        callback, = [t for _, name, _, t, _ in self.rows("variables") if name == "callback"]
        self.assertEqual(pointers[callback], signatures["first"])
        params = {sig: pointers[p] for sig, _, p in self.rows("func_param_types")}
        self.assertEqual(len(set(params.values())), 3)
        self.assertCountEqual([(name, size) for name, sig in signatures.items()
                               for t, size, _ in self.rows("user_type_sizes") if t == params[sig]],
                              [("first", "4"), ("second", "8"), ("third", "4")])

    def test_function_types_with_callback_tags(self):
        self.source.write_text("""\
#define DECL(T) typedef int (*T)(struct S { struct I { int n; } x; } *);
#define BOTH DECL(A) DECL(B)
BOTH
int a(A);
int b(B);
int again(A);
struct Shared;
int c(int (*)(struct Shared *));
int d(int (*)(struct Shared *));
""")
        self.extract(self.command("-std=c17"))
        names = {f: name for f, name, *_ in self.rows("functions")}
        links = dict(self.rows("func_decl_types"))
        signatures = {names[f]: links[d] for d, f, _ in self.rows("func_decls")}
        self.assertNotEqual(signatures["a"], signatures["b"])
        self.assertEqual(signatures["a"], signatures["again"])
        self.assertEqual(signatures["c"], signatures["d"])
        for name in ("S", "I"):
            tags = [t for _, t, n, _ in self.rows("tag_decls") if n == name]
            self.assertEqual(len(tags), 2)
            self.assertNotEqual(*tags)

    def test_external_callback_tag_scopes(self):
        self.source.write_text('#include "api.h"\nint x(A); int y(B);\n')
        declarations = [
            "typedef int (*A)(struct S *); typedef int (*B)(struct S *);",
            "typedef __typeof__((int (*)(struct S *))0) A; typedef __typeof__((int (*)(struct S *))0) B;",
        ]
        with tempfile.TemporaryDirectory() as external:
            for callbacks in declarations:
                for shared in (False, True):
                    with self.subTest(callbacks=callbacks, shared=shared):
                        prefix = "struct S;\n" if shared else ""
                        (Path(external) / "api.h").write_text(prefix + callbacks + "\nint external_api(void);\n")
                        self.extract(self.command("-std=c17", "-I", external))
                        signatures = dict(self.rows("func_decl_types"))
                        self.assertEqual(len(signatures), 2)
                        self.assertEqual(len(set(signatures.values())), 1 if shared else 2)
                        self.assertCountEqual([name for _, _, name, _ in self.rows("linker_symbols")], ["x", "y"])
                        self.assertEqual(self.rows("tag_decls"), [])
                        self.assertEqual(self.rows("typedef_decls"), [])
                        files = dict(self.rows("files"))
                        self.assertEqual({files[f] for _, f, *_ in self.rows("locations")}, {str(self.source)})

    def test_unnamed_external_types_in_c_and_cpp(self):
        self.source.write_text("""\
#include "api.h"
void use(P);
void other(Q);
void object_type(__typeof__(object) *);
void field_type(__typeof__(((struct Holder *)0)->field) *);
""")
        with tempfile.TemporaryDirectory() as external:
            (Path(external) / "alias.h").write_text("typedef struct { int n; } *NAME;\n")
            (Path(external) / "api.h").write_text("""\
#define NAME P
#include "alias.h"
#undef NAME
#ifdef __cplusplus
template<class T> struct Wrapper { T field; };
extern "C" {
#endif
#define NAME Q
#include "alias.h"
#undef NAME
static struct { int n; } object;
struct Holder { struct { int n; } field; };
#ifdef __cplusplus
}
#endif
""")
            c = self.command("-std=c17", "-I", external)
            cpp = self.command("-x", "c++", "-std=c++17", "-I", external)
            for order in ((c, cpp), (cpp, c)):
                with self.subTest(first=order[0]["arguments"]):
                    self.extract(*order)
                    names = {f: name for f, name, *_ in self.rows("functions")}
                    links = dict(self.rows("func_decl_types"))
                    signatures = {(names[f], links[d]) for d, f, _ in self.rows("func_decls")}
                    self.assertCountEqual([n for n, _ in signatures], ["use", "other", "object_type", "field_type"])
                    self.assertEqual(len({t for _, t in signatures}), 4)
                    self.assertEqual(self.rows("tag_decls"), [])
                    self.assertEqual(self.rows("typedef_decls"), [])
                    self.assertEqual(self.rows("fields"), [])
                    # The project refers to `object` in `__typeof__(object)`.
                    # Both commands share its type. Its declaration stays external.
                    self.assertEqual(len({t for _, n, _, t, _ in self.rows("variables") if n == "object"}), 1)
                    self.assertEqual(self.rows("var_decls"), [])
                    files = dict(self.rows("files"))
                    self.assertEqual({files[f] for _, f, *_ in self.rows("locations")}, {str(self.source)})

    def test_callback_tags_in_a_repeated_header(self):
        (self.root / "prototype.h").write_text("int NAME(int (*)(struct { int n; } *));\n")
        (self.root / "wrapper.h").write_text('#include "prototype.h"\n')
        (self.root / "shared.h").write_text("""\
#ifndef SECOND_ONLY
#define NAME first
#include "wrapper.h"
#undef NAME
#endif
#ifndef FIRST_ONLY
#define NAME second
#include "wrapper.h"
#endif
#if !defined(FIRST_ONLY) && !defined(SECOND_ONLY)
_Static_assert(!__builtin_types_compatible_p(__typeof__(first), __typeof__(second)), "distinct");
#endif
""")
        self.source.write_text('#include "shared.h"\n')
        both = self.command("-std=c17", "-DBOTH")
        self.source = self.root / "other.c"
        self.source.write_text('#include "shared.h"\n')
        commands = (both, self.command("-std=c17", "-DFIRST_ONLY"), self.command("-std=c17", "-DSECOND_ONLY"))
        for order in (commands, commands[::-1]):
            with self.subTest(first=order[0]["arguments"]):
                self.extract(*order)
                links = self.rows("func_decl_types")
                self.assertEqual(len(links), 2)
                self.assertEqual(len({sig for _, sig in links}), 2)
                self.assertEqual(len({t for _, t, *_ in self.rows("tag_decls")}), 2)
                members = set(self.membership())
                names = {f: name for f, name, *_ in self.rows("functions")}
                self.assertCountEqual([(arg, names[f]) for d, f, _ in self.rows("func_decls")
                                       for u, _, arg in self.rows("compilation_args")
                                       if arg.startswith("-D") and (u, d) in members],
                                      [("-DBOTH", "first"), ("-DBOTH", "second"),
                                       ("-DFIRST_ONLY", "first"), ("-DSECOND_ONLY", "second")])

    def test_unnamed_record_in_a_shared_c_and_cpp_header(self):
        (self.root / "shared.h").write_text("struct S { struct { int n; } x; };\n")
        self.source.write_text('#include "shared.h"\n')
        self.extract(self.command("-std=c17"), self.command("-x", "c++", "-std=c++17"))
        (member,) = [t for _, name, t, *_ in self.rows("fields") if name == "x"]
        self.assertEqual({t for _, t, name, _ in self.rows("tag_decls") if not name}, {member})

    def test_unnamed_return_types_in_a_repeated_header(self):
        self.source.write_text("""\
#define NAME first
#define OTHER left
#include "result.h"
#undef NAME
#undef OTHER
#define NAME second
#define OTHER right
#include "result.h"
_Static_assert(!__builtin_types_compatible_p(__typeof__(first), __typeof__(second)), "distinct");
""")
        for extra in ("", ", OTHER(void)"):
            with self.subTest(extra=extra):
                (self.root / "result.h").write_text("struct { int n; } NAME(void)" + extra + ";\n")
                self.extract(self.command("-std=c17"))
                names = {f: name for f, name, *_ in self.rows("functions")}
                links = dict(self.rows("func_decl_types"))
                signatures = {names[f]: links[d] for d, f, _ in self.rows("func_decls")}
                results = dict(self.rows("func_ret_types"))
                self.assertNotEqual(signatures["first"], signatures["second"])
                self.assertNotEqual(results[signatures["first"]], results[signatures["second"]])
                self.assertCountEqual([t for _, t, *_ in self.rows("tag_decls")],
                                      [results[signatures["first"]], results[signatures["second"]]])
                if extra:
                    self.assertEqual(signatures["first"], signatures["left"])
                    self.assertEqual(signatures["second"], signatures["right"])

    def test_return_types_in_alternative_branches(self):
        (self.root / "literal.h").write_text("""\
struct { int n; }
#ifdef ALT
A(void)
#else
B(void)
#endif
;
""")
        (self.root / "wrapper.h").write_text('#include "literal.h"\n')
        self.source.write_text("""\
#define ALT
#include "wrapper.h"
#undef ALT
#include "wrapper.h"
__typeof__(A) *cb = A;
_Static_assert(!__builtin_types_compatible_p(__typeof__(A), __typeof__(B)), "distinct");
""")
        both = self.command("-std=c17", "-DBOTH")
        self.source = self.root / "other.c"
        self.source.write_text('#include "literal.h"\n')
        commands = (both, self.command("-std=c17", "-DALT"), self.command("-std=c17", "-UALT"))
        for order in (commands, commands[::-1]):
            with self.subTest(first=order[0]["arguments"]):
                self.extract(*order)
                names = {f: name for f, name, *_ in self.rows("functions")}
                links = dict(self.rows("func_decl_types"))
                signatures = {names[f]: links[d] for d, f, _ in self.rows("func_decls")}
                self.assertNotEqual(signatures["A"], signatures["B"])
                self.assertCountEqual(links.values(), signatures.values())
                results = dict(self.rows("func_ret_types"))
                self.assertNotEqual(results[signatures["A"]], results[signatures["B"]])
                self.assertCountEqual([t for _, t, *_ in self.rows("tag_decls")],
                                      [results[signatures["A"]], results[signatures["B"]]])
                pointer, = [t for _, name, _, t, _ in self.rows("variables") if name == "cb"]
                self.assertIn([pointer, "Pointer", signatures["A"]], self.rows("derived_types"))
                members = set(self.membership())
                self.assertCountEqual([(arg, names[f]) for d, f, _ in self.rows("func_decls")
                                       for u, _, arg in self.rows("compilation_args")
                                       if arg in ("-DBOTH", "-DALT", "-UALT") and (u, d) in members],
                                      [("-DBOTH", "A"), ("-DBOTH", "B"), ("-DALT", "A"), ("-UALT", "B")])

    def test_repeated_tag_without_a_declarator(self):
        (self.root / "size.h").write_text('_Static_assert(sizeof(struct { int n; }) > 0, "");\n')
        (self.root / "wrapper.h").write_text('#include "size.h"\n')
        self.source.write_text("""\
#line 6 "repeat.c"
#include "wrapper.h"
#line 6 "repeat.c"
#include "wrapper.h"
""")
        self.extract(self.command("-std=c17"))
        tags = {t for _, t, *_ in self.rows("tag_decls")}
        self.assertEqual(len(tags), 2)
        self.assertCountEqual([t for _, name, _, t, *_ in self.rows("fields") if name == "n"], tags)

    def test_grouped_return_type_by_command(self):
        optional_last = """\
struct { int n; } first(void)
#ifdef EXTRA
, second(void)
#endif
;
"""
        optional_first = """\
struct { int n; }
#ifdef EXTRA
first(void),
#endif
second(void);
"""
        self.source.write_text('#include "group.h"\n')
        single = self.command("-std=c17")
        self.source = self.root / "other.c"
        self.source.write_text('#include "group.h"\n')
        cases = [
            (optional_first, "-DEXTRA"),
            (optional_last, "-DEXTRA"),
            (optional_first.replace("EXTRA", "NAME").replace("first", "NAME"), "-DNAME=first"),
            (optional_last.replace("EXTRA", "NAME").replace("second", "NAME"), "-DNAME=second"),
        ]
        for header, flag in cases:
            (self.root / "group.h").write_text(header)
            both = self.command("-std=c17", flag)
            for commands in ((single, both), (both, single)):
                with self.subTest(header=header, first=commands[0]["file"]):
                    self.extract(*commands)
                    self.assertCountEqual([name for _, name, *_ in self.rows("functions")], ["first", "second"])
                    self.assertEqual(len({t for _, t, *_ in self.rows("tag_decls")}), 1)
                    self.assertEqual(len({t for _, t in self.rows("func_decl_types")}), 1)

    def test_grouped_return_type_with_optional_macro(self):
        definitions = """\
#define LEADING first(void),
#define LAST second(void)
#ifdef EXTRA
#define FIRST first(void),
#define NESTED LEADING
#define TRAILING , second(void)
#else
#define FIRST
#define NESTED
#define TRAILING
#endif
"""
        commands = (self.command("-std=c17", "-DEXTRA"), self.command("-std=c17", "-UEXTRA"))
        for group in ("FIRST second(void)", "first(void) TRAILING", "FIRST LAST", "NESTED LAST"):
            self.source.write_text(definitions + "struct { int n; } " + group + ";\n")
            for order in (commands, commands[::-1]):
                with self.subTest(group=group, first=order[0]["arguments"]):
                    self.extract(*order)
                    self.assertCountEqual([name for _, name, *_ in self.rows("functions")], ["first", "second"])
                    self.assertEqual(len({t for _, t, *_ in self.rows("tag_decls")}), 1)
                    self.assertEqual(len({t for _, t in self.rows("func_decl_types")}), 1)

    def test_grouped_return_type_with_nested_guards(self):
        (self.root / "config.h").write_text("""\
#ifndef CONFIG_H
#define CONFIG_H
#define LAST second(void)
#define EXTRA_NAME third(void),
#ifdef EXTRA
#define FIRST first(void),
#else
#define FIRST
#endif
#ifdef MORE
#define THIRD EXTRA_NAME
#else
#define THIRD
#endif
#endif
""")
        literal = """\
struct { int n; }
#if 1
#ifdef EXTRA
first(void),
#endif
#ifdef MORE
third(void),
#endif
second(void);
#endif
"""
        macros = '#include "config.h"\nstruct { int n; } FIRST THIRD LAST;\n'
        commands = [self.command("-std=c17", first, third)
                    for first in ("-DEXTRA", "-UEXTRA") for third in ("-DMORE", "-UMORE")]
        for source in (literal, macros):
            self.source.write_text(source)
            for order in (commands, commands[::-1]):
                with self.subTest(source=source, first=order[0]["arguments"]):
                    self.extract(*order)
                    self.assertCountEqual([n for _, n, *_ in self.rows("functions")], ["first", "second", "third"])
                    self.assertEqual(len({t for _, t, *_ in self.rows("tag_decls")}), 1)
                    self.assertEqual(len({t for _, t in self.rows("func_decl_types")}), 1)

    def test_grouped_return_type_across_includes(self):
        (self.root / "extra.inc").write_text("first(void),\n")
        (self.root / "wrapper.h").write_text('#if 1\n#endif\n#include "extra.inc"\n')
        (self.root / "invalid.h").write_text('#ifdef 3\n#else\n#endif\n#include "extra.inc"\n')
        (self.root / "tag.inc").write_text("struct { int n; }\n")
        (self.root / "guarded.h").write_text("""\
#ifndef INNER
#define INNER
#include "tag.inc"
#endif
""")
        optional_name = """\
struct { int n; }
#ifdef EXTRA
#include "extra.inc"
#endif
second(void);
"""
        included_tag = """\
#ifndef OUTER
#define OUTER
#include "tag.inc"
#ifdef EXTRA
first(void),
#endif
second(void);
#endif
"""
        cases = [
            (optional_name, False),
            (optional_name.replace("extra.inc", "wrapper.h"), False),
            (optional_name.replace("extra.inc", "invalid.h"), True),
            (included_tag, False),
            (included_tag.replace("tag.inc", "guarded.h"), False),
        ]
        commands = (self.command("-std=c17", "-DEXTRA"), self.command("-std=c17", "-UEXTRA"))
        for source, partial in cases:
            self.source.write_text(source)
            for order in (commands, commands[::-1]):
                with self.subTest(source=source, first=order[0]["arguments"]):
                    self.extract(*order, allow_partial=partial)
                    statuses = {arg: status for unit, _, _, status in self.rows("compilations")
                                for u, _, arg in self.rows("compilation_args")
                                if u == unit and arg in ("-DEXTRA", "-UEXTRA")}
                    self.assertEqual(statuses, {"-DEXTRA": "0" if partial else "1", "-UEXTRA": "1"})
                    self.assertCountEqual([name for _, name, *_ in self.rows("functions")], ["first", "second"])
                    self.assertEqual(len({t for _, t, *_ in self.rows("tag_decls")}), 1)
                    self.assertEqual(len({t for _, t in self.rows("func_decl_types")}), 1)

    def test_grouped_return_type_after_an_invalid_ifdef(self):
        # Clang can omit the invalid `#ifdef` from its callbacks. Its
        # `#endif` must leave `second` in the same condition as the record.
        self.source.write_text("""\
#if 1
struct { int n; }
#ifdef 3
#else
#ifdef EXTRA
first(void),
#endif
#endif
second(void);
#endif
""")
        self.extract(self.command("-std=c17"), self.command("-std=c17", "-DEXTRA"), allow_partial=True)
        self.assertEqual([status for *_, status in self.rows("compilations")], ["0", "0"])
        self.assertCountEqual([name for _, name, *_ in self.rows("functions")], ["first", "second"])
        self.assertEqual(len({t for _, t in self.rows("func_decl_types")}), 1)

    def test_file_scope_tag_in_an_unnamed_record(self):
        (self.root / "shared.h").write_text("""\
extern struct { struct I { int n; } x; } v;
int use(struct I *);
""")
        self.source.write_text('#include "shared.h"\n')
        direct = self.command("-std=c17")
        self.source = self.root / "other.c"
        self.source.write_text('struct I;\n#include "shared.h"\n')
        forward = self.command("-std=c17")
        for commands in ((direct, forward), (forward, direct)):
            with self.subTest(first=commands[0]["file"]):
                self.extract(*commands)
                tags = {t for _, t, name, _ in self.rows("tag_decls") if name == "I"}
                self.assertEqual(len(tags), 1)
                self.assertEqual({t for _, name, t, *_ in self.rows("fields") if name == "x"}, tags)
                self.assertEqual(len({t for _, t in self.rows("func_decl_types")}), 1)

    def test_callback_field_with_an_optional_record_alias(self):
        cases = [
            ("int (*cb)(struct S *);", "#ifdef EXTRA\nA,\n#endif\nB;", "((B *)0)->cb"),
            ("int (*cb)(struct S *);", "B\n#ifdef EXTRA\n, A\n#endif\n;", "((B *)0)->cb"),
            ("int (*cb)(struct S *);", "#ifdef EXTRA\nA,\n#endif\n*B;", "((B)0)->cb"),
            ("struct { int (*cb)(struct S *); } i;", "#ifdef EXTRA\nA,\n#endif\nB;", "((B *)0)->i.cb"),
        ]
        commands = (self.command("-std=c17", "-DEXTRA"), self.command("-std=c17", "-UEXTRA"))
        for field, aliases, member in cases:
            self.source.write_text(f"typedef struct {{ {field} }}\n{aliases}\nint use(__typeof__({member}));\n")
            for order in (commands, commands[::-1]):
                with self.subTest(field=field, aliases=aliases, first=order[0]["arguments"]):
                    self.extract(*order)
                    tags = {t for _, t, name, _ in self.rows("tag_decls") if name == "S"}
                    self.assertEqual(len(tags), 1)
                    signature, = {t for _, t in self.rows("func_decl_types")}
                    pointer, = {t for _, name, t, *_ in self.rows("fields") if name == "cb"}
                    self.assertIn([signature, "0", pointer], self.rows("func_param_types"))
                    targets = {p: t for p, kind, t in self.rows("derived_types") if kind == "Pointer"}
                    self.assertEqual({targets[p] for s, _, p in self.rows("func_param_types")
                                      if s == targets[pointer]}, tags)

    def test_callback_fields_in_a_repeated_header(self):
        fields = [
            ("struct NAME { int (*cb)(struct S *); };", "((struct A *)0)->cb", "((struct B *)0)->cb"),
            ("typedef struct { int (*cb)(struct S *); } NAME;", "((A *)0)->cb", "((B *)0)->cb"),
            ("typedef struct { int (*cb)(struct S *); } *NAME;", "((A)0)->cb", "((B)0)->cb"),
            ("typedef struct { struct { int (*cb)(struct S *); } i; } NAME;", "((A *)0)->i.cb", "((B *)0)->i.cb"),
            ("struct { int (*cb)(struct S *); } NAME;", "A.cb", "B.cb"),
            ("struct { struct { struct { int (*cb)(struct S *); } i; } j; } NAME;", "A.j.i.cb", "B.j.i.cb"),
        ]
        for header, left, right in fields:
            (self.root / "record.h").write_text(header + "\n")
            self.source.write_text(f"""\
#ifdef SHARED
struct S;
#endif
#define NAME A
#include "record.h"
#undef NAME
#define NAME B
#include "record.h"
int x(__typeof__({left}));
int y(__typeof__({right}));
#ifdef SHARED
_Static_assert(__builtin_types_compatible_p(__typeof__(x), __typeof__(y)), "shared");
#else
_Static_assert(!__builtin_types_compatible_p(__typeof__(x), __typeof__(y)), "distinct");
#endif
""")
            for flag, count in (("-USHARED", 2), ("-DSHARED", 1)):
                with self.subTest(header=header, flag=flag):
                    self.extract(self.command("-std=c17", flag))
                    tags = {t for _, t, name, _ in self.rows("tag_decls") if name == "S"}
                    self.assertEqual(len(tags), count)
                    self.assertEqual(len({t for _, name, t, *_ in self.rows("fields") if name == "cb"}), count)
                    self.assertEqual(len({t for _, t in self.rows("func_decl_types")}), count)

    def test_callback_fields_in_local_blocks(self):
        (self.root / "local.h").write_text("struct T { int (*cb)(struct S *); };\n")
        (self.root / "body.h").write_text("""\
void FN(void) {
    {
#include "local.h"
        int FIRST(__typeof__(((struct T *)0)->cb));
    }
    {
#include "local.h"
        int SECOND(__typeof__(((struct T *)0)->cb));
    }
}
""")
        self.source.write_text("""\
#define FN f
#define FIRST a
#define SECOND b
#include "body.h"
#undef FN
#undef FIRST
#undef SECOND
#define FN g
#define FIRST c
#define SECOND d
#include "body.h"
""")
        self.extract(self.command("-std=c17"))
        for name in ("S", "T"):
            self.assertEqual(len({t for _, t, n, _ in self.rows("tag_decls") if n == name}), 4)
        self.assertEqual(len({t for _, name, t, *_ in self.rows("fields") if name == "cb"}), 4)
        names = {f: name for f, name, *_ in self.rows("functions")}
        links = dict(self.rows("func_decl_types"))
        signatures = {names[f]: links[d] for d, f, _ in self.rows("func_decls")}
        self.assertEqual(len({signatures[name] for name in ("a", "b", "c", "d")}), 4)

    def test_local_tags_in_a_repeated_statement(self):
        (self.root / "loop.h").write_text("""\
for (struct T { int n; } x = {0}; x.n; ) {
    int NAME(struct T *);
}
""")
        (self.root / "wrapper.h").write_text('#include "loop.h"\n')
        (self.root / "function.h").write_text("""\
static inline void f(void) {
#define NAME a
#include "wrapper.h"
#undef NAME
#define NAME b
#include "wrapper.h"
#undef NAME
}
""")
        self.source.write_text('#include "function.h"\n')
        direct = self.command("-std=c17")
        (self.root / "caller.h").write_text('#include "function.h"\n')
        self.source = self.root / "other.c"
        self.source.write_text('#include "caller.h"\n')
        indirect = self.command("-std=c17")
        for commands in ((direct, indirect), (indirect, direct)):
            with self.subTest(first=commands[0]["file"]):
                self.extract(*commands)
                tags = {t for _, t, name, _ in self.rows("tag_decls") if name == "T"}
                self.assertEqual(len(tags), 2)
                names = {f: name for f, name, *_ in self.rows("functions")}
                links = dict(self.rows("func_decl_types"))
                signatures = {links[d] for d, f, _ in self.rows("func_decls") if names[f] in ("a", "b")}
                self.assertEqual(len(signatures), 2)
                pointers = {p: t for p, kind, t in self.rows("derived_types") if kind == "Pointer"}
                self.assertEqual({pointers[p] for s, _, p in self.rows("func_param_types") if s in signatures},
                                 tags)

    def test_nested_record_after_a_callback_forward_declaration(self):
        self.source.write_text("""\
typedef int (*A)(struct S *, struct S { struct I { int n; } x; } *);
typedef int (*B)(struct S *, struct S { struct I { int n; } x; } *);
int foo(A);
int bar(B);
""")
        self.extract(self.command("-std=c17"))
        tags = self.rows("tag_decls")
        forward = [t for _, t, name, defined in tags if name == "S" and defined == "0"]
        self.assertEqual(len(set(forward)), 2)
        self.assertCountEqual(forward, [t for _, t, name, defined in tags if name == "S" and defined == "1"])
        inner = {t for _, t, name, _ in tags if name == "I"}
        self.assertEqual(len(inner), 2)
        fields = {record: t for _, name, t, record, *_ in self.rows("fields") if name == "x"}
        self.assertCountEqual([fields[t] for t in forward], inner)

    def test_variadic_type_by_command(self):
        self.source.write_text("int f(PARAMS);\n")
        options = ("-DPARAMS=int", "-DPARAMS=int,...")
        for flags in (options, options[::-1]):
            with self.subTest(flags=flags):
                self.extract(*(self.command("-std=c17", flag) for flag in flags))
                members = set(self.membership())
                variadic, = [sig for sig, in self.rows("func_variadic_types")]
                self.assertEqual(len({f for _, f, _ in self.rows("func_decls")}), 1)
                self.assertCountEqual([(arg, sig == variadic) for d, sig in self.rows("func_decl_types")
                                       for u, _, arg in self.rows("compilation_args")
                                       if arg in flags and (u, d) in members],
                                      [("-DPARAMS=int", False), ("-DPARAMS=int,...", True)])

    def test_variadic_callback_type(self):
        self.source.write_text("void use(int (*cb)(int, ...));\n")
        self.extract(self.command("-std=c17"))
        (_, outer), = self.rows("func_decl_types")
        pointer, = [p for t, i, p in self.rows("func_param_types") if t == outer and i == "0"]
        callback, = [t for p, kind, t in self.rows("derived_types") if p == pointer and kind == "Pointer"]
        self.assertEqual(self.rows("func_variadic_types"), [[callback]])
        self.assertEqual(dict(self.rows("types"))[callback], "int (int, ...)")

    def test_old_style_function_type(self):
        self.source.write_text("int h(x) char x; { return x; }\n")
        self.extract(self.command("-std=c17"))
        (site, sig), = self.rows("func_decl_types")
        types = dict(self.rows("types"))
        self.assertEqual(self.rows("func_prototypes"), [[site, "none"]])
        self.assertEqual(types[sig], "int (int)")
        self.assertEqual([(t, i, types[p]) for t, i, p in self.rows("func_param_types")],
                         [(sig, "0", "int")])
        self.assertEqual([types[t] for _, t, _ in self.rows("param_decl_types")], ["char"])

    def test_field_variants(self):
        self.source.write_text("""\
#ifdef WIDE
typedef void Callback(int);
#define WIDTH 4
#else
typedef void Callback(void);
#define WIDTH 2
#endif
struct S { Callback *run; unsigned bits : WIDTH; };
void use(struct S *p) { (void)p->run; (void)p->bits; }
""")
        plain = self.command("-std=c17")
        self.extract(plain, self.command("-std=c17", "-DWIDE"), plain)
        types = dict(self.rows("types"))
        widths = {f: n for f, n, _ in self.rows("bit_fields")}
        # Each access must join to the type and width in its own build.
        uses = [(e, name, widths.get(f, types[t]))
                for e, target, _ in self.rows("member_refs")
                for f, name, t, *_ in self.rows("fields") if f == target]
        self.assertCountEqual([(name, value) for _, name, value in uses], [
            ("run", "void (*)(int)"), ("run", "void (*)(void)"), ("bits", "2"), ("bits", "4"),
        ])
        self.assertEqual(len({e for e, _, _ in uses}), 4)

    def test_field_layout_variants(self):
        self.source.write_text("""\
struct Node { char tag; struct Node *next; };
struct Node head = { .next = &head };
struct Node *read_next(void) { return head.next; }
struct Node make(struct Node *p) { return (struct Node){ .next = p }; }
""")
        plain = self.command("-std=c17", "--target=x86_64-linux-gnu")
        packed = self.command("-std=c17", "--target=x86_64-linux-gnu", "-fpack-struct=1")
        self.extract(plain, packed, plain)
        offsets = {f: offset for f, name, _, _, _, offset, _ in self.rows("fields") if name == "next"}
        self.assertCountEqual(offsets.values(), ["1", "8"])
        self.assertCountEqual([f for _, f, _ in self.rows("member_refs")], offsets.keys())
        self.assertCountEqual([f for _, _, f, *_ in self.rows("field_inits") if f in offsets], list(offsets) * 2)

    def test_callback_array_parameters(self):
        self.source.write_text("""\
void f(int n, int a[n][n]);
void f(int n, int a[n][n]) {}
void (*cb)(int n, int (*a)[n]) = f;
void (*other)(int m, int (*a)[m]) = f;
""")
        self.extract(self.command("-std=c17"))
        pointers = [t for _, name, _, t, _ in self.rows("variables") if name in {"cb", "other"}]
        self.assertEqual(len(pointers), 2)
        self.assertEqual(pointers[0], pointers[1])
        self.assertEqual(len({t for t, _, _ in self.rows("func_param_types")}), 1)
        self.assertEqual(len({t for _, n, _, t, _ in self.rows("variables") if n == "a"}), 1)

    def test_callback_parameter_references(self):
        self.source.write_text("""\
typedef int Length;
#define PAIR(N) void (*one)(Length N, int a[N][N]); void (*two)(Length N, int b[N]);
PAIR(n)
void prototype(Length n, int a[n]);
void run(Length n) { void (*local)(Length n, int a[n]); }
typedef void Action(Length n, int a[n]);
void (*unused)(Length n);
""")
        self.extract()
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        functions = {name: f for f, name, *_ in self.rows("functions")}
        ordinary = {v: (f, i) for v, _, f, i in self.rows("func_params")}
        variables = {v: (name, kind, types[t], f) for v, name, kind, t, f in self.rows("variables")}
        callbacks = {v for v, (_, kind, _, _) in variables.items() if kind == "Parameter" and v not in ordinary}
        # Both references in `one` use the same parameter. The second
        # callback has a different parameter at the same macro location.
        refs = self.rows("decl_refs_var")
        self.assertEqual(len(callbacks), 4)
        self.assertCountEqual([sum(target == v for _, target, _ in refs) for v in callbacks], [2, 1, 1, 1])
        self.assertCountEqual([(lines[e], lines[v], f) for e, v, f in refs if v in callbacks],
                              [(3, 3, "0")] * 3 + [(5, 5, functions["run"]), (6, 6, "0")])
        written = dict(self.rows("written_type"))
        for e, v, f in refs:
            if v in callbacks:
                self.assertEqual(variables[v], ("n", "Parameter", "int", f))
                self.assertEqual(written[v], "Length")
        # The prototype keeps its parameter declaration. Only a
        # definition supplies the ordinary variable for a function body.
        self.assertEqual([(lines[e], ordinary[v]) for e, v, _ in refs if v not in callbacks],
                         [(4, (functions["prototype"], "0"))])
        self.assertCountEqual([ordinary[v] for v in variables if v in ordinary], [(functions["run"], "0")])
        self.assertTrue(callbacks.isdisjoint(v for _, v, _ in self.rows("var_decls")))

    def test_callback_parameter_reference_reuse(self):
        (self.root / "shared.h").write_text("""\
typedef WIDTH Length;
__typeof__(void (*)(Length n, int (*p)[n])) handler __attribute__((noreturn));
""")
        self.source.write_text('#include "shared.h"\n')
        commands = [self.command("-DWIDTH=int"), self.command("-DWIDTH=short"),
                    self.command("-DWIDTH=int", "-DOTHER")]
        for order in (commands, commands[::-1]):
            self.extract(*order)
            members = set(self.membership())
            types = dict(self.rows("types"))
            params = {v: types[t] for v, _, k, t, _ in self.rows("variables") if k == "Parameter"}
            refs = self.rows("decl_refs_var")
            # Equivalent commands share the declaration and its bound.
            # A different width changes the type of the referenced `n`.
            self.assertCountEqual(params.values(), ["int", "short"])
            self.assertCountEqual([v for _, v, _ in refs], params.keys())
            for unit, _, flag in self.rows("compilation_args"):
                if flag.startswith("-DWIDTH="):
                    self.assertEqual([params[v] for e, v, _ in refs if (unit, e) in members and (unit, v) in members],
                                     [flag.split("=")[1]])

    def test_function_type_identity(self):
        self.load_fixture("function_type_identity")
        first = self.command("-std=c17", "--target=x86_64-linux-gnu")
        self.source = self.root / "other.c"
        second = self.command("-std=c17", "--target=x86_64-linux-gnu")
        self.extract(first, second)
        types = self.rows("types")
        variables = {name: t for _, name, _, t, _ in self.rows("variables")}
        self.assertEqual(variables.pop("another"), variables["plain"])
        for name in ("outer", "table", "fatal", "alternate", "one_reg"):
            self.assertEqual(variables.pop(name + "_copy"), variables[name])
        self.assertEqual(len(set(variables.values())), len(variables))
        self.assertEqual(len(dict(types)), len(types))

        # A join through the expression type must give just the declared
        # return type, even if the other file used an empty parameter list.
        names = {node: name for node, name, _ in self.rows("expr_text")}
        self.assertCountEqual(
            [(names[e], spelling) for e, sig, *_ in self.rows("expr_types")
             for f, ret in self.rows("func_ret_types") if f == sig
             for t, spelling in types if t == ret],
            [("first", "void"), ("second", "unsigned int")],
        )

    def test_extended_c_type_identity(self):
        self.source.write_text("""\
_Atomic int a;
_Atomic long b;
_BitInt(7) x;
_BitInt(9) y;
unsigned _BitInt(9) z;
void (*f)(_Atomic int *);
void (*g)(_Atomic long *);
void (*h)(_BitInt(7));
void (*i)(_BitInt(9));
void sizes(int n, int m) { int left[n], right[m], next[m + 1]; }
""")
        self.extract(self.command("-std=c17", "--target=x86_64-linux-gnu"))
        for group in ({"a", "b", "x", "y", "z"}, {"f", "g", "h", "i"}, {"left", "right", "next"}):
            self.assertEqual(len({t for _, name, _, t, _ in self.rows("variables") if name in group}), len(group))
        types = self.rows("types")
        self.assertEqual(len(dict(types)), len(types))

    def test_arm_streaming_callbacks(self):
        self.source.write_text("""\
void (*plain)(void);
void (*streaming)(void) __arm_streaming;
void (*compatible)(void) __arm_streaming_compatible;
""")
        self.extract(self.command("-std=c17", "--target=aarch64-linux-gnu"))
        self.assertEqual(len({t for _, _, _, t, _ in self.rows("variables")}), 3)

    def test_address_spaces_and_vector_elements(self):
        self.source.write_text("""\
typedef _BitInt(8) Bytes __attribute__((ext_vector_type(4)));
typedef _BitInt(16) Words __attribute__((ext_vector_type(4)));
Bytes bytes;
Words words;
int *plain;
int __attribute__((address_space(1))) *one;
int __attribute__((address_space(2))) *two;
void (*f)(int __attribute__((address_space(1))) *);
void (*g)(int __attribute__((address_space(2))) *);
""")
        self.extract(self.command("-std=c17", "--target=x86_64-linux-gnu"))
        variables = {name: t for _, name, _, t, _ in self.rows("variables")}
        self.assertEqual(len(set(variables.values())), 7)
        self.assertFalse(any(t == base for t, _, base in self.rows("derived_types")))

    def test_nested_macro_arguments(self):
        self.source.write_text("""\
#define ID(x) x
#define TWICE(x) x x
#define SCOPE(v) { int n = (v); int buf[n]; }
void use(int a, int b) {
    ID(SCOPE(a + 0 + 0 + 0 + 0 + 0 + 0 + 0 + 0 + 0 + 0 + 0 + 0 + 0 + 0) SCOPE(b))
    TWICE(SCOPE(a))
}
""")
        self.extract(self.command("-std=c17"))
        for name in ("buf", "n"):
            self.assertEqual(len({v for v, n, *_ in self.rows("variables") if n == name}), 4)
        self.assertEqual(len({t for _, n, _, t, _ in self.rows("variables") if n == "buf"}), 4)

    def test_macro_local_tags(self):
        self.source.write_text("""\
#define SCOPE { struct Tmp { int x; } t; enum E { V }; enum E e = V; typedef int Alias; Alias a; t.x=1; }
#define BOTH SCOPE SCOPE
void f(void) { BOTH }
""")
        self.extract(self.command("-std=c17"))
        for name in ("t", "e"):
            self.assertEqual(len({t for _, n, _, t, _ in self.rows("variables") if n == name}), 2)
        self.assertEqual(len({f for _, f, _ in self.rows("member_refs")}), 2)
        self.assertEqual(len(self.rows("enum_constants")), 2)
        self.assertEqual(len(self.rows("typedefs")), 2)

    def test_field_forward_enum(self):
        self.source.write_text("""\
#ifdef FIRST
enum State { DONE };
enum Fixed : int { OFF };
#endif
enum State;
enum Fixed : int;
struct Job {
    enum State *state;
    enum State **indirect;
    enum State *list[2];
    void (*cb)(enum State *);
    enum Fixed *fixed;
};
#ifdef LAST
enum State { DONE };
enum Fixed : int { OFF };
#endif
void *read_state(struct Job *p) { return p->state; }
""")
        self.extract(self.command("-std=gnu17"), self.command("-std=gnu17", "-DFIRST"),
                     self.command("-std=gnu17", "-DLAST"))
        for name in ("state", "indirect", "list", "cb", "fixed"):
            with self.subTest(field=name):
                self.assertEqual(len({f for f, n, *_ in self.rows("fields") if n == name}), 1)
        self.assertEqual(len({f for _, f, _ in self.rows("member_refs")}), 1)

    def test_macro_local_identity(self):
        self.source.write_text("""\
#define SCOPE(v, buf) { int n = (v); int buf[n]; }
#define BOTH(a,b) SCOPE(a, left) SCOPE(b, right)
void use(int a, int b) { BOTH(a,b) }
""")
        self.extract(self.command("-std=c17"))
        lengths = [v for v, name, *_ in self.rows("variables") if name == "n"]
        self.assertEqual(len(set(lengths)), 2)
        arrays = {v: t for v, name, _, t, _ in self.rows("variables") if name in {"left", "right"}}
        self.assertEqual(len(set(arrays.values())), 2)
        refs = {e: v for e, v, _ in self.rows("decl_refs_var")}
        self.assertCountEqual([refs[e] for v, e in self.rows("vla_sizes") if v in arrays], lengths)

    def test_empty_parameters_by_language(self):
        self.source.write_text("int f();")
        self.extract(self.command("-std=c17"), self.command("-std=c23"))
        members = set(self.membership())
        signatures = dict(self.rows("func_decl_types"))
        types = dict(self.rows("types"))
        self.assertCountEqual([(arg, kind, types[signatures[d]]) for d, kind in self.rows("func_prototypes")
                               for unit, _, arg in self.rows("compilation_args")
                               if arg.startswith("-std=") and (unit, d) in members],
                              [("-std=c17", "none", "int ()"), ("-std=c23", "written", "int (void)")])

    def test_inherited_function_type_by_command(self):
        self.source.write_text("""\
#ifdef T
int f(T);
#endif
int f();
""")
        options = ("-DT=int", "-DT=long", "-UT")
        for flags in (options, options[::-1]):
            with self.subTest(flags=flags):
                self.extract(*(self.command("-std=c17", flag) for flag in flags))
                members = set(self.membership())
                lines = {d: line for d, _, line, *_ in self.rows("decl_names")}
                types = dict(self.rows("types"))
                self.assertCountEqual([(arg, types[t]) for d, t in self.rows("func_decl_types")
                                       for u, _, arg in self.rows("compilation_args")
                                       if lines[d] == "4" and arg in flags and (u, d) in members],
                                      [("-DT=int", "int (int)"), ("-DT=long", "int (long)"), ("-UT", "int ()")])

    def test_prototype_visibility(self):
        self.source.write_text("void g(void) { extern int f(int); }\nint f();\nint abs();\n")
        self.extract(self.command("-std=c17"))
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        names = {fid: name for fid, name, *_ in self.rows("functions")}
        kinds = dict(self.rows("func_prototypes"))
        signatures = dict(self.rows("func_decl_types"))
        types = dict(self.rows("types"))
        self.assertCountEqual([(names[fid], lines[d], kinds[d], types[signatures[d]])
                               for d, fid, _ in self.rows("func_decls")], [
            ("g", 1, "written", "void (void)"), ("f", 1, "written", "int (int)"),
            ("f", 2, "none", "int ()"), ("abs", 3, "inherited", "int (int)"),
        ])

    def test_typedef_chains(self):
        self.load_fixture("typedef_chains")
        self.extract()
        names = {alias: name for alias, name, *_ in self.rows("typedefs")}
        types = dict(self.rows("types"))
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        sites = {alias: lines[site] for site, alias in self.rows("typedef_decls")}
        self.assertCountEqual([(name, types[t], sites.get(base)) for alias, name, t, base in self.rows("typedefs")], [
            ("Count", "int", None), ("Size", "int", 3), ("Length", "int", 4),
            ("Count", "long", None), ("Local", "long", 9),
        ])
        self.assertCountEqual([(lines[use], names[alias], sites[alias]) for use, alias in self.rows("typedef_uses")], [
            (4, "Count", 3), (5, "Size", 4), (6, "Size", 4), (7, "Length", 5),
            (10, "Count", 9), (11, "Local", 10),
        ])

    def test_typedef_base_changes(self):
        self.source.write_text("""\
typedef int A;
typedef int B;
typedef BASE Name;
typedef Name *Ptr;
typedef const Name Qualified;
Name item;
""")
        self.extract(self.command("-DBASE=A"), self.command("-DBASE=B"))
        aliases = {a: (name, t, base) for a, name, t, base in self.rows("typedefs")}
        types = dict(self.rows("types"))
        self.assertCountEqual([(types[t], aliases[base][0]) for name, t, base in aliases.values()
                               if name == "Qualified"], [("const int", "Name")] * 2)
        self.assertEqual([(types[t], base) for name, t, base in aliases.values() if name == "Ptr"],
                         [("int *", "0")])
        members = set(self.membership())
        self.assertCountEqual([(arg, aliases[aliases[a][2]][0]) for use, a in self.rows("typedef_uses")
                               for unit, _, arg in self.rows("compilation_args")
                               if arg.startswith("-DBASE=") and (unit, use) in members and aliases[a][0] == "Name"],
                              [("-DBASE=A", "A"), ("-DBASE=B", "B")] * 3)

    def test_external_typedef_chain(self):
        with tempfile.TemporaryDirectory() as external:
            (Path(external) / "api.h").write_text("typedef int Count; typedef Count (Size);")
            self.source.write_text('#include "api.h"\nSize number;')
            self.extract(self.command("-I", external))
        aliases = {a: (name, base) for a, name, _, base in self.rows("typedefs")}
        (_, size), = self.rows("typedef_uses")
        self.assertEqual(aliases[size][0], "Size")
        self.assertCountEqual(self.rows("typedef_forms"), [[a, "typedef"] for a in aliases])
        self.assertEqual(aliases[aliases[size][1]], ("Count", "0"))
        self.assertEqual(self.rows("typedef_decls"), [])

    def test_repeated_typedefs(self):
        self.source.write_text("""\
typedef int T; T first; typedef int T; T second;
#define LOCAL typedef int A; { typedef int A; A inner; } A outer;
void f(void) { LOCAL }
""")
        self.extract()
        self.assertEqual(len({a for _, a in self.rows("typedef_decls")}), 4)
        self.assertEqual(len({a for _, a in self.rows("typedef_uses")}), 4)

    def test_pasted_and_tagged_typedefs(self):
        self.source.write_text("""\
#define CAT(a,b) a##b
#ifdef EXTRA
int CAT(ex,tra);
#endif
#define DEF(n) typedef int n##_t;
DEF(foo)
foo_t item;
typedef int Count;
typedef Count __attribute__((btf_type_tag("user"))) Size;
Size another;
""")
        self.extract(self.command(), self.command("-DEXTRA"))
        aliases = {name: (alias, base) for alias, name, _, base in self.rows("typedefs")}
        self.assertEqual(len(self.rows("typedefs")), 3)
        self.assertEqual(aliases["Size"][1], aliases["Count"][0])
        self.assertTrue({a for _, a in self.rows("typedef_uses")}.issubset(
            {a for _, a in self.rows("typedef_decls")}))

    def test_macro_parents(self):
        self.load_fixture("macro_parents")
        self.extract(self.command(), self.command("-DOTHER"))
        uses = {node: name for node, name, _, kind in self.rows("macro_uses") if kind == "expansion"}
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        edges = self.rows("macro_parents")
        self.assertCountEqual([(lines[parent], uses[child], uses[parent]) for child, parent in edges], [
            (10, "NUM", "OUTER"), (10, "INNER", "OUTER"),
            (11, "OUTER", "WRAP"), (11, "INNER", "OUTER"),
            (12, "INNER", "PAIR"), (12, "INNER", "PAIR"),
            (13, "INNER", "FORWARD"), (14, "INNER", "REF"), (14, "NUM", "INNER"),
            (15, "INNER", "OUTER"), (15, "NUM", "INNER"), (15, "INNER", "OUTER"),
        ])
        self.assertEqual(len(dict(edges)), len(edges))
        self.assertEqual(len(uses), 18)
        for unit, *_ in self.rows("compilations"):
            self.assertTrue(set(uses).issubset(node for u, node in self.membership() if u == unit))

    def test_macro_parent_variants(self):
        self.source.write_text("""\
#define B(x) x
#define A(x) B(0) + x
int n = A(FLAG);
""")
        self.extract(self.command("-DFLAG=1"), self.command("-DFLAG=2"))
        members = set(self.membership())
        for unit, *_ in self.rows("compilations"):
            edges = [(c, p) for c, p in self.rows("macro_parents") if (unit, c) in members]
            self.assertEqual(len(edges), 2)
            self.assertTrue(all((unit, p) in members for _, p in edges))

    def test_expansion_identity_across_commands(self):
        self.source.write_text("""\
#define B(x) x
#define PAIR X + B(1)
int f(void) {
#ifndef X
    int X = 0;
#endif
    return PAIR;
}
#define FLAG 1
#define NUM 7
int a = B(
#if FLAG
NUM
#endif
);
""")
        self.extract(self.command(), self.command("-DX=1"))
        names = {node: name for node, name, _, kind in self.rows("macro_uses") if kind == "expansion"}
        self.assertCountEqual([(names[c], names[p]) for c, p in self.rows("macro_parents")],
                              [("B", "PAIR"), ("X", "PAIR"), ("NUM", "B")])
        self.assertIn("FLAG", names.values())

    def test_delayed_macro_parent(self):
        self.source.write_text("""\
#define B(x) x
#define OBJ B(1)
int a = B(
#if OBJ
2
#endif
);
int b = M;
""")
        self.extract(self.command("-DM=B(1)"), self.command("-DEXTRA", "-DM=B(1)"))
        names = {node: name for node, name, _, _ in self.rows("macro_uses")}
        self.assertCountEqual([(names[c], names[p]) for c, p in self.rows("macro_parents")],
                              [("B", "OBJ"), ("B", "M")])

    def test_diagnostics_by_command(self):
        self.load_fixture("diagnostics")
        self.extract(self.command(), self.command("-Werror"), self.command("-w"))
        success, error, quiet = self.rows("compilations")
        self.assertEqual([success[-1], error[-1], quiet[-1]], ["1", "0", "1"])
        self.assertEqual(self.rows("diagnostics"), [
            [success[0], "0", "warning", "check build", success[1], "3", "2"],
            [error[0], "0", "error", "check build", error[1], "3", "2"],
        ])
        self.assertEqual({u for u, _ in self.membership()}, {success[0], quiet[0]})

    def test_diagnostic_header_after_rollback(self):
        header = self.root / "bad.h"
        header.write_text("int a;\nfloat a;\n")
        self.source.write_text('#include "bad.h"\n')
        self.extract(self.command())
        self.assertFalse(self.rows("variables"))
        self.assertFalse(self.rows("locations"))
        files = dict(self.rows("files"))
        self.assertEqual([(i, severity, files[file], line, col)
                          for _, i, severity, _, file, line, col in self.rows("diagnostics")],
                         [("0", "error", str(header), "2", "7"), ("1", "note", str(header), "1", "5")])

    def test_diagnostic_without_position(self):
        self.source.write_text("int value;")
        self.extract(self.command("-fno-such-option"))
        unit, _, _, ok = self.rows("compilations")[0]
        # The driver reports this flag but still runs the frontend.
        self.assertEqual(ok, "1")
        self.assertEqual([name for _, name, *_ in self.rows("variables")], ["value"])
        self.assertTrue(any(owner == unit and severity == "error" and "-fno-such-option" in msg
                            and (file, line, col) == ("0", "0", "0")
                            for owner, _, severity, msg, file, line, col in self.rows("diagnostics")))

    def test_command_line_diagnostics_have_no_file(self):
        self.source.write_text("int value;")
        self.extract(self.command("-DX=1", "-DX=2"))
        self.assertEqual([(level, file, line, col)
                          for _, _, level, _, file, line, col in self.rows("diagnostics")],
                         [("warning", "0", "0", "0"), ("note", "0", "0", "0")])
        self.assertEqual([path for _, path in self.rows("files")], [str(self.source)])

    def test_diagnostic_presumed_location(self):
        build = self.root / "build"
        build.mkdir()
        self.source.write_text('#line 42 "generated.c"\n#warning generated\n')
        self.extract(self.command(directory=build))
        (_, _, level, _, file, line, col), = self.rows("diagnostics")
        self.assertEqual((level, dict(self.rows("files"))[file], line, col),
                         ("warning", str(build / "generated.c"), "42", "2"))

    def test_diagnostic_at_macro_argument(self):
        self.source.write_text("#define ID(x) x\nint v = ID(\n  missing);\n")
        self.extract(self.command())
        (_, _, level, message, file, line, col), = self.rows("diagnostics")
        self.assertIn("missing", message)
        self.assertEqual((level, dict(self.rows("files"))[file], line, col),
                         ("error", str(self.source), "3", "3"))

    def test_parameter_bounds(self):
        self.load_fixture("parameter_bounds")
        self.extract(self.command("-std=c17"))
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        expressions = {node: text for node, text, _ in self.rows("expr_text")}
        parameters = {(fn, index): param for param, _, fn, index in self.rows("func_params")}
        sites = {site: fn for site, fn, _ in self.rows("func_decls")}
        refs = {expr: var for expr, var, _ in self.rows("decl_refs_var")}
        bounds = self.rows("param_array_bounds")
        self.assertCountEqual([(lines[site], int(index), expressions.get(expr, ""), modifier)
                               for site, index, expr, modifier in bounds], [
            (3, 1, "len", "static"), (3, 2, "len", "normal"),
            (4, 1, "n", "static"), (4, 2, "n", "normal"),
            (5, 0, "8", "normal"), (5, 1, "", "normal"), (5, 2, "", "star"),
            (6, 2, "n+1", "normal"),
        ])
        for site, index, expr, _ in bounds:
            self.assertIn((sites[site], index), parameters)
            if expr != "0":
                self.assertEqual(lines[expr], lines[site])
            if lines[site] in (3, 4):
                self.assertEqual(refs[expr], parameters[sites[site], "0"])
        self.assertFalse(self.rows("vla_sizes"))

    def test_parameter_bound_variants(self):
        self.source.write_text("typedef int Row[5]; void f(int n, int a[const n+N], Row b);")
        self.extract(self.command("-DN=1"), self.command("-DN=2"))
        self.assertEqual(len(self.rows("param_array_bounds")), 2)
        self.assertEqual({index for _, index, *_ in self.rows("param_array_bounds")}, {"1"})
        members = set(self.membership())
        for unit, *_ in self.rows("compilations"):
            (site, bound), = [(site, expr) for site, _, expr, _ in self.rows("param_array_bounds")
                              if (unit, site) in members]
            self.assertIn((unit, bound), members)

    def test_synthesized_parameter_bounds(self):
        self.source.write_text("""\
typedef void Callback(int a[static 4]);
Callback f;
void g(int a[4]);
__typeof__(g) h;
""")
        self.extract()
        (site, _, expr, _), = self.rows("param_array_bounds")
        self.assertIn([expr, "4", next(f for d, f, _ in self.rows("func_decls") if d == site)],
                      self.rows("expr_text"))
        self.assertEqual({line for node, _, line, *_ in self.rows("locations") if node == site}, {"3"})

    def test_parameter_types_at_each_site(self):
        self.load_fixture("declaration_sites")
        self.extract()
        names = {site: name for site, _, _, _, name in self.rows("param_decls")}
        pairs = self.rows("param_decl_types")
        self.assertCountEqual([site for site, _, _ in pairs], names.keys())
        self.assertCountEqual([(names[site], adjusted, original)
                               for site, t, declared in pairs
                               for key, adjusted in self.rows("types") if key == t
                               for other, original in self.rows("types") if other == declared], [
            ("values", "int *", "int[4]"), ("p", "int *", "int *"),
            ("", "int *", "int[8]"), ("cb", "int (*)(int)", "int (int)"),
            ("a", "int *", "int[static 4]"), ("b", "int *const", "int[const 4]"),
            ("plain", "int *", "int[4]"),
        ])
        # The parameter of `process` comes from `Handler`. The declaration
        # of `process` has no parameter list and adds no parameter site.
        self.assertEqual(len(names), 7)
        self.assertEqual([name for _, name, kind, _, _ in self.rows("variables")
                          if kind == "Parameter"], ["p"])

    def test_parameter_type_per_command(self):
        self.source.write_text("void f(int a[N]);\n")
        self.extract(self.command("-DN=4"), self.command("-DN=8"))
        args = {u: arg[-1] for u, _, arg in self.rows("compilation_args") if arg.startswith("-DN=")}
        members = set(self.membership())
        types = dict(self.rows("types"))
        self.assertCountEqual([(n, types[t], types[declared])
                               for site, t, declared in self.rows("param_decl_types")
                               for u, n in args.items() if (u, site) in members],
                              [("4", "int *", "int[4]"), ("8", "int *", "int[8]")])

    def test_parameter_type_with_variable_bound(self):
        self.source.write_text("void f(int n, int a[static n], int b[*]);\n")
        self.extract(self.command("-std=c17"))
        types = dict(self.rows("types"))
        self.assertCountEqual([(types[t], types[declared]) for _, t, declared in self.rows("param_decl_types")],
                              [("int", "int"), ("int *", "int[static n]"), ("int *", "int[*]")])
        self.assertCountEqual([(index, modifier) for _, index, _, modifier in self.rows("param_array_bounds")],
                              [("1", "static"), ("2", "star")])

    def test_return_type_at_each_site(self):
        self.load_fixture("declaration_sites")
        self.extract()
        functions = {f: name for f, name, *_ in self.rows("functions")}
        sites = {d: (functions[f], defined) for d, f, defined in self.rows("func_decls")}
        types = dict(self.rows("types"))
        self.assertCountEqual([(*sites[d], types[t], spelling) for d, t, spelling in self.rows("func_decl_returns")],
                              [("read_count", "0", "int", "Count"), ("read_count", "1", "int", "int"),
                               ("inspect", "0", "void", "void"), ("process", "0", "int", "int")])
        signatures = dict(self.rows("func_decl_types"))
        read_count, = {signatures[d] for d, (name, _) in sites.items() if name == "read_count"}
        self.assertEqual(types[read_count], "int (int *)")

    def test_return_type_before_merging_declarations(self):
        self.source.write_text("""\
int (*f(void))[4];
int (*f(void))[];
enum E { A };
unsigned g(void);
enum E g(void);
struct S { int x; };
struct S *find(void);
int (*callback(void))(int);
""")
        self.extract(self.command("-std=c17"))
        lines = {d: line for d, _, line, *_ in self.rows("decl_names")}
        types = dict(self.rows("types"))
        self.assertCountEqual([(lines[d], types[t], spelling) for d, t, spelling in self.rows("func_decl_returns")],
                              [("1", "int (*)[4]", "int (*)[4]"), ("2", "int (*)[]", "int (*)[]"),
                               ("4", "unsigned int", "unsigned int"), ("5", "enum E", "enum E"),
                               ("7", "struct S *", "struct S *"), ("8", "int (*)(int)", "int (*)(int)")])
        # Both function types include the bound that the first declaration supplies.
        returns = dict(self.rows("func_ret_types"))
        self.assertCountEqual([(lines[d], types[returns[t]]) for d, t in self.rows("func_decl_types")
                               if lines[d] in {"1", "2"}], [("1", "int (*)[4]"), ("2", "int (*)[4]")])

    def test_return_spelling_in_each_language_mode(self):
        self.source.write_text("struct { int x; } make(void);\n_Bool ready(void);\n")
        self.extract(self.command("-std=c17"), self.command("-std=c23"))
        args = {u: arg for u, _, arg in self.rows("compilation_args") if arg.startswith("-std=")}
        members = set(self.membership())
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        self.assertCountEqual([(arg, names[d], spelling) for d, _, spelling in self.rows("func_decl_returns")
                               for u, arg in args.items() if (u, d) in members],
                              [("-std=c17", "ready", "_Bool"), ("-std=c23", "ready", "bool"),
                               ("-std=c17", "make", "struct (unnamed)"),
                               ("-std=c23", "make", "struct (unnamed)")])

    def test_return_spelling_per_command(self):
        self.source.write_text("typedef int Count; typedef int Size; RESULT *find(void);\n")
        self.extract(self.command("-DRESULT=Count"), self.command("-DRESULT=Size"))
        args = {u: arg.split("=")[1] for u, _, arg in self.rows("compilation_args") if arg.startswith("-DRESULT=")}
        members = set(self.membership())
        types = dict(self.rows("types"))
        self.assertCountEqual([(name, types[t], spelling) for d, t, spelling in self.rows("func_decl_returns")
                               for u, name in args.items() if (u, d) in members],
                              [("Count", "int *", "Count *"), ("Size", "int *", "Size *")])

    def test_declaration_name_ranges(self):
        self.load_fixture("identifier_locations")
        self.extract()
        lines = self.source.read_text().splitlines()
        locs = {d: int(line) for d, _, line, *_ in self.rows("locations")}
        spans = []
        for d, _, line, col, last, end, name, macro in self.rows("decl_names"):
            self.assertEqual(line, last)
            self.assertIn(d, locs)
            text = lines[int(line) - 1][int(col) - 1:int(end)]
            spans.append((name, text, macro))
        written = ["x", "y", "total", "Row", "value", "Entry", "Color", "RED", "use", "row"]
        self.assertCountEqual(spans, [(name, name, "0") for name in written] +
                              [("generated", "FIXED()", "1"), ("item_count", "JOIN(item)", "1")])

    def test_function_name_on_next_line(self):
        self.load_fixture("declaration_sites")
        self.extract()
        starts = {d: line for d, _, line, *_ in self.rows("locations")}
        self.assertCountEqual([(starts[d], line, col, end) for d, _, line, col, _, end, name, _ in self.rows("decl_names")
                               if name == "read_count"], [("4", "5", "1", "10"), ("6", "6", "5", "14")])

    def test_macro_selects_name_position(self):
        # The same identifier appears in both arguments. The selected
        # column depends on the macro definition for this command.
        self.source.write_text("int PICK(x, x);\n")
        self.extract(self.command("-DPICK(a,b)=a"), self.command("-DPICK(a,b)=b"))
        args = {u: arg[-1] for u, _, arg in self.rows("compilation_args") if arg.startswith("-DPICK")}
        members = set(self.membership())
        self.assertCountEqual([(a, col, name) for d, _, _, col, _, _, name, _ in self.rows("decl_names")
                               for u, a in args.items() if (u, d) in members],
                              [("a", "10", "x"), ("b", "13", "x")])

    def test_macro_selects_member_position(self):
        self.source.write_text("struct S { int PICK(x,x); };\nenum E { PICK(A,A) };\n")
        self.extract(self.command("-DPICK(a,b)=a"), self.command("-DPICK(a,b)=b"))
        args = {u: arg[-1] for u, _, arg in self.rows("compilation_args") if arg.startswith("-DPICK")}
        members = set(self.membership())
        field, = [f for f, name, *_ in self.rows("fields") if name == "x"]
        constant, = [e for e, name, *_ in self.rows("enum_constants") if name == "A"]
        sites = dict(self.rows("member_decls"))
        self.assertCountEqual([(a, sites[d], col) for d, _, _, col, *_ in self.rows("decl_names") if d in sites
                               for u, a in args.items() if (u, d) in members],
                              [("a", field, "21"), ("b", field, "23"), ("a", constant, "15"), ("b", constant, "17")])

    def test_conditional_name_position(self):
        # Both commands see the same type, name and array bound.
        # Only the line of the identifier changes.
        choice = "\n#ifdef FIRST\nx\n#else\nx\n#endif\n[4]"
        self.source.write_text(f"""\
struct S {{ int{choice}; }};
void f(int{choice});
void g(void) {{ int{choice}; }}
""")
        self.extract(self.command("-DFIRST"), self.command("-DSECOND"))
        args = {u: arg for u, _, arg in self.rows("compilation_args") if arg in ("-DFIRST", "-DSECOND")}
        members = set(self.membership())
        self.assertCountEqual([(args[u], int(line)) for d, _, line, _, _, _, name, _ in self.rows("decl_names")
                               for u in args if name == "x" and (u, d) in members],
                              [("-DFIRST", 3), ("-DSECOND", 5), ("-DFIRST", 10), ("-DSECOND", 12),
                               ("-DFIRST", 17), ("-DSECOND", 19)])

    def test_array_bound_from_parameter_alias(self):
        self.source.write_text("typedef int Buf[N];\nvoid f(Buf b);\n")
        self.extract(self.command("-DN=4"), self.command("-DN=8"))
        args = {u: arg[-1] for u, _, arg in self.rows("compilation_args") if arg.startswith("-DN=")}
        members = set(self.membership())
        types = dict(self.rows("types"))
        self.assertCountEqual([(n, types[t], types[declared]) for site, t, declared in self.rows("param_decl_types")
                               for u, n in args.items() if (u, site) in members],
                              [("4", "int *", "int[4]"), ("8", "int *", "int[8]")])

    def test_predefined_name_with_parameter_alias(self):
        self.source.write_text("""\
typedef int Count;
typedef int Size;
int f(T x) { return sizeof __PRETTY_FUNCTION__; }
""")
        self.extract(self.command("-DT=Count"), self.command("-DT=Size"))
        args = {u: arg.split("=")[1] for u, _, arg in self.rows("compilation_args") if arg.startswith("-DT=")}
        members = set(self.membership())
        values = {e: text for e, text, _ in self.rows("const_values")}
        children = {e: c for e, c, i, _ in self.rows("expr_child") if i == "0"}
        uses = self.rows("predefined_names")
        self.assertEqual(len({a for _, a, *_ in uses}), 2)
        self.assertCountEqual([(name, values[children[e]]) for e, a, *_ in uses
                               for u, name in args.items() if (u, e) in members],
                              [("Count", "int f(Count)"), ("Size", "int f(Size)")])

    def test_name_after_multiline_type(self):
        self.source.write_text("""\
void f(const char
       *name) {
    typedef struct {
        int value;
    } Value;
}
""")
        self.extract()
        starts = {d: line for d, _, line, *_ in self.rows("locations")}
        self.assertCountEqual([(name, starts[d], line) for d, _, line, _, _, _, name, _ in self.rows("decl_names")
                               if name in ("name", "Value")], [("name", "1", "2"), ("Value", "3", "5")])

    def test_local_type_owners(self):
        self.load_fixture("local_type_owners")
        self.extract()
        functions = {f: name for f, name, *_ in self.rows("functions")}
        tags = {site: name for site, _, name, _ in self.rows("tag_decls")}
        aliases = {a: name for a, name, *_ in self.rows("typedefs")}
        tags.update({site: aliases[a] for site, a in self.rows("typedef_decls")})
        scopes = dict(self.rows("type_decl_scopes"))
        self.assertCountEqual([(tags[d], scopes[d], functions[f]) for d, f in self.rows("type_decl_functions")], [
            ("Outer", "Function", "first"), ("Item", "Record", "first"), ("", "Typedef", "first"),
            ("Value", "Function", "first"), ("Mode", "Function", "first"),
            ("Item", "Function", "second"), ("Value", "Function", "second"),
        ])

    def test_tag_owner_in_callback_parameter(self):
        self.source.write_text("""\
struct Global { int n; };
void (*fp)(struct Hidden *);
void FN(void (*cb)(struct S { struct R { int n; } x; } *, struct Global *));
""")
        self.extract(self.command("-DFN=f"), self.command("-DFN=g"))
        args = {u: arg[-1] for u, _, arg in self.rows("compilation_args") if arg.startswith("-DFN=")}
        functions = {f: name for f, name, *_ in self.rows("functions")}
        tags = {d: name for d, _, name, _ in self.rows("tag_decls")}
        members = set(self.membership())
        self.assertCountEqual([(args[u], tags[d], functions[f]) for d, f in self.rows("type_decl_functions")
                               for u in args if (u, d) in members],
                              [("f", "S", "f"), ("f", "R", "f"), ("g", "S", "g"), ("g", "R", "g")])

    def test_shared_return_type_has_no_parameter_owner(self):
        # The callback type belongs to both declarations. The parameter
        # list of each function contains only `void`.
        self.source.write_text("""\
typeof(void (*)(struct S { int n; } *)) a(void), b(void);
void outer(void) {
    typeof(void (*)(struct T { int n; } *)) c(void), d(void);
}
""")
        self.extract(self.command("-std=gnu11"))
        tags = {d: name for d, _, name, _ in self.rows("tag_decls")}
        functions = {f: name for f, name, *_ in self.rows("functions")}
        self.assertCountEqual(tags.values(), ["S", "T"])
        self.assertEqual([(tags[d], functions[f]) for d, f in self.rows("type_decl_functions")],
                         [("T", "outer")])

    def test_predefined_name_arrays(self):
        self.load_fixture("predefined_names")
        self.extract()
        functions = {f: name for f, name, *_ in self.rows("functions")}
        values = {e: text for e, text, _ in self.rows("const_values")}
        children = {e: c for e, c, i, _ in self.rows("expr_child") if i == "0"}
        lengths = {t: int(n) for t, n, *_ in self.rows("array_sizes")}
        uses = self.rows("predefined_names")
        self.assertCountEqual([(functions[f], name, values[children[e]], lengths[t]) for e, _, name, t, f in uses], [
            ("run", "__func__", "run", 4), ("run", "__func__", "run", 4), ("next", "__func__", "next", 5),
            ("length", "__FUNCTION__", "length", 7), ("length", "__PRETTY_FUNCTION__", "int length(void)", 17),
        ])
        self.assertEqual(len({e for e, *_ in uses}), 5)
        self.assertEqual(len({a for _, a, *_ in uses}), 4)
        self.assertEqual(len({a for _, a, _, _, f in uses if functions[f] == "run"}), 1)
        self.assertFalse(any(name.startswith("__") for _, name, *_ in self.rows("variables")))

    def test_predefined_name_in_parameter_list(self):
        self.source.write_text("""\
void f(int a[sizeof __func__]) { (void)__func__; }
void outer(void) {
    void g(int a[sizeof __func__]);
    (void)__func__;
}
""")
        self.extract(self.command("-std=c17"))
        functions = {f: name for f, name, *_ in self.rows("functions")}
        uses = self.rows("predefined_names")
        # The parameter list of `f` occurs outside its body. Only the use
        # in the body refers to the array for `f`. The prototype of `g`
        # occurs inside `outer`. Both uses there refer to the array for `outer`.
        self.assertCountEqual([functions[f] for *_, f in uses], ["f", "outer", "outer"])
        self.assertEqual(len({a for _, a, *_ in uses}), 2)

    def test_written_function_names_are_not_implicit_sites(self):
        self.source.write_text("""\
float fabs(float) __attribute__((overloadable));
#pragma omp begin declare variant match(device={kind(host)})
int f(void) { return 1; }
#pragma omp end declare variant
void g(void) { extern void free(void *); free(0); }
int use(void) { return f(); }
""")
        self.extract(self.command("-fopenmp"))
        sites = {n for n, kind in self.rows("generated_nodes") if kind == "Declaration"}
        self.assertFalse(sites)
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        self.assertCountEqual([lines[d] for d, _, _ in self.rows("func_decls")], [1, 3, 5, 5, 6])

    def test_library_variant_without_earlier_call(self):
        # Clang can add two declarations for the name of a library
        # function. Neither comes from a call before the variant.
        # The overload of `fabs` also has a different type from the
        # built-in function. Only the name position links the two.
        self.source.write_text("""\
#pragma omp begin declare variant match(device={kind(host)})
int abs(int x) { return x < 0 ? -x : x; }
float fabs(float x) __attribute__((overloadable)) { return x; }
#pragma omp end declare variant
int use(void) { return abs(-1); }
""")
        self.extract(self.command("-std=gnu89", "-fopenmp"))
        self.assertFalse(any(kind == "Declaration" for _, kind in self.rows("generated_nodes")))

    def test_implicit_use_before_openmp_variant(self):
        # The call declares `abs`. The later OpenMP variant supplies
        # another implementation. Keep the declaration at the first call.
        self.source.write_text("""\
int use(void) { return abs(-1); }
#pragma omp begin declare variant match(device={kind(host)})
int abs(int x) { return x < 0 ? -x : x; }
#pragma omp end declare variant
""")
        self.extract(self.command("-std=gnu89", "-fopenmp"))
        site, = [n for n, kind in self.rows("generated_nodes") if kind == "Declaration"]
        self.assertEqual([row[2:] for row in self.rows("locations") if row[0] == site],
                         [["1", "24", "1", "26"]])

    def test_macro_declares_function(self):
        self.source.write_text("""\
#define CALL() later(3)
int f(void) { return CALL(); }
""")
        self.extract(self.command("-std=gnu89"))
        site, = [n for n, kind in self.rows("generated_nodes") if kind == "Declaration"]
        self.assertEqual([row[2:] for row in self.rows("locations") if row[0] == site],
                         [["2", "22", "2", "27"]])

    def test_prototype_in_folded_type(self):
        self.source.write_text("""\
void f(void) {
    typedef int V __attribute__((vector_size(
        4 * sizeof(({ extern void free(void *); 1; })))));
}
""")
        self.extract(self.command("-std=gnu89"))
        self.assertFalse(any(kind == "Declaration" for _, kind in self.rows("generated_nodes")))

    def test_overload_in_folded_type(self):
        # Clang evaluates the vector size before the visitor reads the body.
        # The overload declares `free`. Only the call to `later` needs
        # an implicit declaration.
        self.source.write_text("""\
void f(void) {
    typedef int V __attribute__((vector_size(4 * sizeof(({
        extern int free(int) __attribute__((overloadable));
        later();
    })))));
}
""")
        self.extract(self.command("-std=gnu89"))
        names = {f: name for f, name, *_ in self.rows("functions")}
        sites = {n for n, kind in self.rows("generated_nodes") if kind == "Declaration"}
        self.assertEqual([names[f] for d, f, _ in self.rows("func_decls") if d in sites], ["later"])

    def test_implicit_sites_in_folded_types(self):
        self.source.write_text("""\
typedef int V __attribute__((vector_size(4 * sizeof(first()))));
int f(void) {
    typedef int Local __attribute__((vector_size(4 * sizeof(second()))));
    return 0;
}
""")
        self.extract(self.command("-std=gnu89", "-DA"), self.command("-std=gnu89", "-DB"))
        names = {f: name for f, name, *_ in self.rows("functions")}
        sites = {n for n, kind in self.rows("generated_nodes") if kind == "Declaration"}
        locations = {n: (int(line), int(col)) for n, _, line, col, *_ in self.rows("locations")}
        self.assertCountEqual([(names[f], locations[d]) for d, f, _ in self.rows("func_decls")
                               if d in sites], [("first", (1, 53)), ("second", (3, 61))])
        units = {u for u, *_ in self.rows("compilations")}
        self.assertEqual(len(units), 2)
        for site in sites:
            self.assertEqual({u for u, n in self.membership() if n == site}, units)
        self.assertEqual(self.rows("calls"), [])

    def test_header_dependent_and_rewritten_functions(self):
        self.source.write_text("""\
void fence(void) { _mm_mfence(); }
unsigned long length(const char __attribute__((address_space(1))) *p) {
    return strlen(p);
}
int absolute(int x) { return __builtin_abs(x); }
""")
        self.extract(self.command("--target=x86_64-linux-gnu", "-std=gnu89"))
        names = {f: name for f, name, *_ in self.rows("functions")}
        sites = {n for n, kind in self.rows("generated_nodes") if kind == "Declaration"}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        self.assertCountEqual([(names[f], lines[d]) for d, f, _ in self.rows("func_decls")
                               if d in sites], [("_mm_mfence", 1), ("strlen", 3)])

    def test_implicit_function_site(self):
        self.source.write_text("""\
int caller(void) { return later(3) + later(4) + __builtin_abs(-1); }
int later(int x) { return x; }
""")
        self.extract(self.command("-std=gnu89"))
        site, = [n for n, kind in self.rows("generated_nodes") if kind == "Declaration"]
        later, = [f for f, name, *_ in self.rows("functions") if name == "later"]
        self.assertIn([later, "Function"], self.rows("generated_nodes"))
        sites = {d: defined for d, f, defined in self.rows("func_decls") if f == later}
        self.assertCountEqual(sites.values(), ["0", "1"])
        self.assertEqual(sites[site], "0")
        self.assertEqual(dict(self.rows("func_prototypes"))[site], "none")
        self.assertEqual([span for n, _, *span in self.rows("locations") if n == site],
                         [["1", "27", "1", "31"]])
        self.assertEqual([text for d, _, text in self.rows("func_decl_returns") if d == site], ["int"])
        types = dict(self.rows("types"))
        self.assertCountEqual([(sites[d], types[t]) for d, t in self.rows("func_decl_types") if d in sites],
                              [("0", "int ()"), ("1", "int (int)")])

    def test_implicit_function_in_one_build(self):
        self.source.write_text("""\
#ifdef DECLARE
int later();
#endif
int f(void) { return later(1); }
""")
        for first, second in [("-DDECLARE", "-UDECLARE"), ("-UDECLARE", "-DDECLARE")]:
            with self.subTest(first=first):
                self.extract(*(self.command("-std=gnu89", option) for option in (first, second)))
                site, = [n for n, kind in self.rows("generated_nodes") if kind == "Declaration"]
                units = {unit for unit, _, arg in self.rows("compilation_args")
                         if arg == "-UDECLARE"}
                self.assertEqual(len(units), 1)
                self.assertEqual({u for u, node in self.membership() if node == site}, units)

    def test_implicit_library_prototype(self):
        self.source.write_text('int f(void) { return printf("text"); }\n')
        self.extract(self.command("-std=gnu89"))
        site, = [n for n, kind in self.rows("generated_nodes") if kind == "Declaration"]
        self.assertEqual(dict(self.rows("func_prototypes"))[site], "inherited")
        signature = dict(self.rows("func_decl_types"))[site]
        self.assertEqual(dict(self.rows("types"))[signature], "int (const char *, ...)")

    def test_library_declaration_without_call(self):
        self.source.write_text("int (*p)(const char *, ...) = printf;\n")
        self.extract(self.command("-std=gnu89"))
        site, = [n for n, kind in self.rows("generated_nodes") if kind == "Declaration"]
        function, = [f for d, f, defined in self.rows("func_decls") if d == site and defined == "0"]
        self.assertIn([function, "printf", "Function", "1"], self.rows("functions"))
        self.assertEqual(dict(self.rows("func_prototypes"))[site], "inherited")
        self.assertEqual(self.rows("calls"), [])

    def test_cleanup_introduces_function(self):
        self.source.write_text("""\
#ifdef DECLARE
void free(void *);
#endif
void f(void) {
    int *p __attribute__((cleanup(free))) = 0;
    (void)p;
}
""")
        for first, second in [("-DDECLARE", "-UDECLARE"), ("-UDECLARE", "-DDECLARE")]:
            with self.subTest(first=first):
                self.extract(*(self.command("-std=gnu89", option) for option in (first, second)))
                site, = [n for n, kind in self.rows("generated_nodes") if kind == "Declaration"]
                units = {u for u, _, arg in self.rows("compilation_args") if arg == "-UDECLARE"}
                self.assertEqual(len(units), 1)
                self.assertEqual({u for u, n in self.membership() if n == site}, units)
                self.assertEqual([span for n, _, *span in self.rows("locations") if n == site],
                                 [["5", "35", "5", "38"]])
                implicit, = [f for d, f, _ in self.rows("func_decls") if d == site]
                self.assertIn([implicit, "free", "Function", "0"], self.rows("functions"))
                self.assertEqual(self.rows("calls"), [])

    def test_block_literal_in_two_builds(self):
        self.source.write_text("int (^inc)(int) = ^int(int x) { return x + 1; };\n")
        self.extract(self.command("-fblocks", "-DA"), self.command("-fblocks", "-DB"))
        (expr, block, _), = self.rows("block_literals")
        units = {u for u, *_ in self.rows("compilations")}
        self.assertEqual(len(units), 2)
        for node in (expr, block):
            self.assertEqual({u for u, n in self.membership() if n == node}, units)

    def test_block_signature_in_two_builds(self):
        self.source.write_text("""\
typedef TYPE Number;
Number (^inc)(Number) = ^Number(Number x) { return x + 1; };
""")
        self.extract(self.command("-fblocks", "-DTYPE=int"), self.command("-fblocks", "-DTYPE=long"))
        types = dict(self.rows("types"))
        options = {u: a.split("=")[1] for u, _, a in self.rows("compilation_args")
                   if a.startswith("-DTYPE=")}
        self.assertCountEqual(options.values(), ["int", "long"])
        results = dict(self.rows("func_ret"))
        params = {f: t for _, t, f, _ in self.rows("func_params")}
        members = set(self.membership())
        self.assertCountEqual([(options[u], types[results[f]], types[params[f]])
                               for _, f, _ in self.rows("block_literals")
                               for u in options if (u, f) in members],
                              [("int", "int", "int"), ("long", "long", "long")])

    def test_block_literals(self):
        self.source.write_text("""\
int use(int);
int (^inc)(int) = ^int(int x) { return x + 1; };
int f(void) {
    int (^outer)(int) = ^int(int x) {
        int (^inner)(int) = ^int(int x) { return use(x); };
        return inner(x);
    };
    return outer(3);
}
""")
        self.extract(self.command("-fblocks"))
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        functions = {name: f for f, name, kind, _ in self.rows("functions") if kind == "Function"}
        blocks = {lines[e]: (f, parent) for e, f, parent in self.rows("block_literals")}
        self.assertEqual(set(blocks), {2, 4, 5})
        inc, outer, inner = (blocks[n][0] for n in (2, 4, 5))
        self.assertEqual([blocks[n][1] for n in (2, 4, 5)], ["0", functions["f"], outer])
        self.assertEqual({f for f, name, kind, flag in self.rows("functions")
                          if (name, kind, flag) == ("", "Block", "0")}, {inc, outer, inner})
        self.assertCountEqual([(lines[e], f) for e, f in self.rows("returns")],
                              [(2, inc), (5, inner), (6, outer), (8, functions["f"])])
        self.assertCountEqual([(caller, target) for _, caller, target, _ in self.rows("calls")],
                              [(inner, functions["use"]), (outer, "0"), (functions["f"], "0")])
        params = {v: f for v, name, kind, _, f in self.rows("variables")
                  if name == "x" and kind == "Parameter"}
        self.assertCountEqual(params.values(), [inc, outer, inner])
        self.assertEqual({p: f for p, _, f, pos in self.rows("func_params") if f in params.values()
                          and pos == "0"}, params)
        self.assertCountEqual([(v, f) for _, v, f in self.rows("decl_refs_var") if v in params],
                              params.items())
        self.assertFalse(any(d == v for d, v, _ in self.rows("var_decls") if v in params))
        self.assertTrue(all(parent == "0" for _, parent, _ in self.rows("blockscope")))
        types = dict(self.rows("types"))
        results = dict(self.rows("func_ret"))
        self.assertEqual([types[results[f]] for f in (inc, outer, inner)], ["int"] * 3)

    def test_block_callback_parameter(self):
        self.source.write_text("""\
int (^apply)(int (*)(int)) = ^int(int (*cb)(int n)) { return cb(1); };
""")
        self.extract(self.command("-fblocks"))
        (_, block, owner), = self.rows("block_literals")
        self.assertEqual(owner, "0")
        self.assertEqual([(name, f) for _, name, kind, _, f in self.rows("variables")
                          if kind == "Parameter"], [("cb", block)])

    def test_scalable_vectors(self):
        self.source.write_text("""\
typedef __clang_svint8x2_t Pair;
Pair keep(Pair a) { return a; }
void use(__SVInt8_t a, __SVCount_t b, __SVBool_t c);
typedef int Fixed __attribute__((vector_size(16)));
""")
        self.extract(self.command("--target=aarch64-linux-gnu", "-march=armv8-a+sve"))
        types = dict(self.rows("types"))
        shapes = [(types[t], types[base], int(count), int(vectors))
                  for t, base, count, vectors in self.rows("scalable_vectors")]
        self.assertCountEqual(shapes, [("__clang_svint8x2_t", "signed char", 16, 2),
                                       ("__SVInt8_t", "signed char", 16, 1),
                                       ("__SVBool_t", "_Bool", 16, 1)])
        self.assertEqual([count for _, count, *_ in self.rows("vector_sizes")], ["4"])

    def test_qualified_scalable_parameters(self):
        self.source.write_text("""\
typedef const __SVInt8_t ReadOnly;
void use(__SVInt8_t a, const __SVInt8_t b, ReadOnly c);
""")
        self.extract(self.command("--target=aarch64-linux-gnu", "-march=armv8-a+sve"))
        signatures = {p: t for p, t, _ in self.rows("param_decl_types")}
        types = {name: signatures[p] for p, _, _, _, name in self.rows("param_decls")}
        self.assertNotEqual(types["a"], types["b"])
        self.assertEqual(types["b"], types["c"])
        shapes = {t: (base, count, size) for t, base, count, size in self.rows("scalable_vectors")}
        self.assertEqual(shapes[types["a"]], shapes[types["b"]])
        self.assertEqual(shapes[types["a"]][1:], ("16", "1"))

    def test_riscv_vector_tuple(self):
        self.source.write_text("void f(__rvv_int32m1x2_t t);\n")
        self.extract(self.command("--target=riscv64-linux-gnu", "-march=rv64gcv"))
        (_, base, lanes, vectors), = self.rows("scalable_vectors")
        self.assertEqual((dict(self.rows("types"))[base], lanes, vectors), ("int", "2", "2"))

    def test_inferred_variables(self):
        self.source.write_text("""\
int f(void) {
    auto n = 3;
    const auto m = 4;
    auto int storage = 2;
    __auto_type other = 1L;
    return n + m + storage + other;
}
""")
        self.extract(self.command("-std=c23"))
        types = dict(self.rows("types"))
        uses = {u: types[t] for u, t, _ in self.rows("type_uses")}
        resolved = {d: types[t] for d, t, _ in self.rows("var_decl_types")}
        names = {v: name for v, name, *_ in self.rows("variables")}
        declarations = {d: names[v] for d, v, _ in self.rows("var_decls")}
        lines = {e: int(line) for e, _, line, *_ in self.rows("locations")}
        self.assertCountEqual([(declarations[d], uses[u], resolved[d], lines[u])
                               for d, u in self.rows("var_decl_autos")],
                              [("n", "auto", "int", 2), ("m", "auto", "const int", 3),
                               ("other", "__auto_type", "long", 5)])

    def test_predefined_name_in_block_literal(self):
        self.source.write_text("""\
void f(void) {
    (void)__func__;
    void (^block)(void) = ^{ (void)__func__; };
    (void)__func__;
}
void (^other)(void) = ^{ (void)__func__; };
""")
        self.extract(self.command("-fblocks"))
        lines = {e: int(line) for e, _, line, *_ in self.rows("locations")}
        arrays = {lines[e]: a for e, a, *_ in self.rows("predefined_names")}
        self.assertEqual(arrays[2], arrays[4])
        self.assertNotEqual(arrays[2], arrays[3])
        blocks = {lines[e]: (block, parent) for e, block, parent in self.rows("block_literals")}
        owners = {lines[e]: f for e, _, _, _, f in self.rows("predefined_names")}
        self.assertEqual(blocks, {3: (owners[3], owners[2]), 6: (owners[6], "0")})
        self.assertNotEqual(owners[6], "0")
        self.assertEqual(len(set(arrays.values())), 3)

    def test_variable_declaration_types(self):
        self.load_fixture("var_decl_types")
        self.extract()
        declarations = self.rows("var_decls")
        pairs = self.rows("var_decl_types")
        self.assertCountEqual([d for d, _, _ in pairs], [d for d, _, _ in declarations])
        self.assertEqual(len({d for d, _, _ in pairs}), len(declarations))
        types = dict(self.rows("types"))
        lines = {d: int(line) for d, _, line, *_ in self.rows("locations")}
        resolved = {lines[d]: types[t] for d, t, _ in pairs}
        # The third declaration inherits the length from the second.
        # The initializer supplies the length of `inferred` on line 7.
        self.assertEqual(resolved, {
            3: "int[]", 4: "int[10]", 5: "int[10]", 7: "int[2]",
            8: "int (*)[]", 9: "int (*)[4]", 11: "int *", 12: "int",
        })
        declared = {lines[d]: types[t] for d, _, t in pairs}
        self.assertEqual(declared, {**resolved, 5: "int[]", 7: "int[]", 11: "int[3]"})
        self.assertEqual(len({v for d, v, _ in declarations if lines[d] in (3, 4, 5)}), 1)
        self.assertCountEqual([lines[d] for d, _, _, _, kind in self.rows("array_dimensions")
                               if kind == "unspecified"], [3, 5, 7, 8])

    def test_variable_declarations_on_one_line(self):
        # The two declarators start at the same column in `locations`.
        # The end column identifies which brackets belong to each type.
        self.source.write_text("extern int a[], a[4];\n")
        self.extract()
        ends = {node: int(end) for node, _, _, _, _, end in self.rows("locations")}
        types = dict(self.rows("types"))
        pairs = self.rows("var_decl_types")
        self.assertCountEqual([(ends[d], types[t], types[declared]) for d, t, declared in pairs],
                              [(14, "int[]", "int[]"), (20, "int[4]", "int[4]")])

    def test_variable_type_per_compilation(self):
        self.source.write_text("extern int values[LENGTH];\n")
        self.extract(self.command("-DLENGTH=2"), self.command("-DLENGTH=7"))
        lengths = {unit: arg.split("=")[1] for unit, _, arg in self.rows("compilation_args")
                   if arg.startswith("-DLENGTH=")}
        declarations = self.rows("var_decls")
        self.assertEqual(len({v for _, v, _ in declarations}), 1)
        self.assertEqual(len({d for d, _, _ in declarations}), 2)
        types = dict(self.rows("types"))
        pairs = self.rows("var_decl_types")
        self.assertCountEqual([d for d, _, _ in pairs], [d for d, _, _ in declarations])
        self.assertTrue(all(t == declared for _, t, declared in pairs))
        members = set(self.membership())
        self.assertCountEqual([(lengths[unit], types[t]) for d, t, _ in pairs
                               for unit in lengths if (unit, d) in members],
                              [("2", "int[2]"), ("7", "int[7]")])

    def test_variable_qualifiers_per_compilation(self):
        # Both commands see the same line. Only the second command
        # adds `const` to the type of `value`.
        self.source.write_text("extern QUALIFIER unsigned value;\n")
        self.extract(self.command("-DQUALIFIER="), self.command("-DQUALIFIER=const"))
        declarations = self.rows("var_decls")
        self.assertEqual(len({v for _, v, _ in declarations}), 1)
        qualifiers = {u: arg.split("=")[1] for u, _, arg in self.rows("compilation_args")
                      if arg.startswith("-DQUALIFIER=")}
        members = set(self.membership())
        types = dict(self.rows("types"))
        self.assertCountEqual([(qualifiers[u], types[t]) for d, t, _ in self.rows("var_decl_types")
                               for u in qualifiers if (u, d) in members],
                              [("", "unsigned int"), ("const", "const unsigned int")])

    def test_variable_types_from_prior_declarations(self):
        # The same header follows different declarations in the two files.
        # Only `client.c` supplies the array length before the include.
        (self.root / "shared.h").write_text("extern int values[];\nextern T value;\n")
        self.source.write_text('typedef int T;\n#include "shared.h"\n')
        unit = self.command()
        self.source = self.root / "client.c"
        self.source.write_text('typedef long T;\nint values[3];\n#include "shared.h"\n')
        self.extract(unit, self.command())
        files = {f: Path(path).name for f, path in self.rows("files")}
        sources = {u: files[f] for u, f, *_ in self.rows("compilations")}
        sites = {d for d, _, kind in self.rows("var_decls") if kind == "declaration"}
        types = dict(self.rows("types"))
        pairs = self.rows("var_decl_types")
        self.assertEqual(len(sites), 4)
        self.assertCountEqual([d for d, _, _ in pairs if d in sites], sites)
        members = set(self.membership())
        self.assertCountEqual([types[t] for d, _, t in pairs if d in sites],
                              ["int[]", "int[]", "int", "long"])
        self.assertCountEqual([(source, types[t]) for d, t, _ in pairs if d in sites
                               for u, source in sources.items() if (u, d) in members],
                              [("unit.c", "int[]"), ("unit.c", "int"),
                               ("client.c", "int[3]"), ("client.c", "long")])

    def test_equal_resolved_types_in_two_builds(self):
        # Both builds produce an array of two elements and a pointer.
        # Only the second build gives the array length in the declaration.
        self.source.write_text("int a[LENGTH] = {1, 2};\nvoid f(int PARAM) {}\n")
        self.extract(self.command("-DLENGTH=", "-DPARAM=p[3]"),
                     self.command("-DLENGTH=2", "-DPARAM=*p"))
        lengths = {unit: arg.split("=")[1] for unit, _, arg in self.rows("compilation_args")
                   if arg.startswith("-DLENGTH=")}
        members = set(self.membership())
        types = dict(self.rows("types"))
        pairs = self.rows("var_decl_types")
        self.assertEqual(len({d for d, _, _ in pairs}), 4)
        self.assertCountEqual([(bound, types[t], types[original]) for d, t, original in pairs
                               for unit, bound in lengths.items() if (unit, d) in members],
                              [("", "int[2]", "int[]"), ("2", "int[2]", "int[2]"),
                               ("", "int *", "int[3]"), ("2", "int *", "int *")])

    def test_variable_types_after_deduction(self):
        self.source.write_text("""\
int wide __attribute__((mode(DI)));
void f(void) { __auto_type x = 1; }
""")
        self.extract(self.command("-std=gnu17"))
        sizes = {t: int(size) for t, _, size, *_ in self.rows("builtin_types")}
        names = {v: name for v, name, *_ in self.rows("variables")}
        sites = {d: names[v] for d, v, _ in self.rows("var_decls")}
        self.assertCountEqual([(sites[d], sizes[t], sizes[original])
                               for d, t, original in self.rows("var_decl_types")],
                              [("wide", 8, 8), ("x", 4, 4)])

    def test_tentative_array_type(self):
        # Without a later definition, C gives the array one element
        # at the end of the translation unit.
        self.source.write_text("int values[];\n")
        self.extract()
        (site, _, kind), = self.rows("var_decls")
        (d, t, original), = self.rows("var_decl_types")
        types = dict(self.rows("types"))
        self.assertEqual((d, kind, types[t], types[original]),
                         (site, "tentative", "int[1]", "int[]"))

    def test_shared_header_variable_types(self):
        (self.root / "shared.h").write_text("extern int values[];\n")
        self.source.write_text('#include "shared.h"\nint values[3] = {0};\n')
        definition = self.command()
        self.source = self.root / "client.c"
        self.source.write_text('#include "shared.h"\n')
        self.extract(definition, self.command())
        declarations = self.rows("var_decls")
        self.assertEqual(len({v for _, v, _ in declarations}), 1)
        sites = {d: kind for d, _, kind in declarations}
        types = dict(self.rows("types"))
        members = list(self.membership())
        self.assertCountEqual([(sites[d], types[t], sum(node == d for _, node in members))
                               for d, t, _ in self.rows("var_decl_types")],
                              [("declaration", "int[]", 2), ("definition", "int[3]", 1)])

    def test_cpp_variable_declaration_types(self):
        self.source = self.root / "unit.cpp"
        self.source.write_text("""\
namespace ns { extern int a[]; }
int ns::a[4];
struct S { static int b[]; };
int S::b[4];
""")
        self.extract()
        names = {v: name for v, name, *_ in self.rows("variables")}
        sites = {d: (names[v], kind) for d, v, kind in self.rows("var_decls")}
        types = dict(self.rows("types"))
        self.assertCountEqual([(*sites[d], types[t], types[original])
                               for d, t, original in self.rows("var_decl_types")],
                              [(name, kind, t, t) for name in ("a", "b")
                               for kind, t in (("declaration", "int[]"), ("definition", "int[4]"))])

    def test_array_dimensions(self):
        self.load_fixture("array_dimensions")
        self.extract()
        names = {v: name for v, name, *_ in self.rows("variables")}
        sites = {d: names[v] for d, v, _ in self.rows("var_decls")}
        text = {e: value for e, value, _ in self.rows("expr_text")}
        rows = self.rows("array_dimensions")
        self.assertCountEqual([(sites[d], int(i), p, text[e], k) for d, i, p, e, k in rows],
                              [(name, i, "0", val, "constant" if val.isdigit() else "variable")
                               for name, dims in [("a", "nm"), ("b", "3m"), ("c", "n2m"), ("d", "nn")]
                               for i, val in enumerate(dims)])
        self.assertEqual(len({e for _, _, _, e, _ in rows}), 9)

    def test_array_dimension_owners(self):
        self.source.write_text("""\
int size(void);
void resize(int n, int m) {
    typedef int Row[m];
    Row values[n];
    int (*rows[n])[m];
    int (*p)[n];
    int calls[size()][size()];
}
""")
        self.extract()
        sites = {d: line for d, _, line, *_ in self.rows("locations")}
        text = {e: value for e, value, _ in self.rows("expr_text")}
        self.assertCountEqual([(int(sites[d]), int(i), int(p), text[e])
                               for d, i, p, e, _ in self.rows("array_dimensions")],
                              [(3, 0, 0, "m"), (4, 0, 0, "n"), (5, 0, 0, "n"),
                               (5, 1, 1, "m"), (6, 0, 1, "n"),
                               (7, 0, 0, "size()"), (7, 1, 0, "size()")])
        self.assertEqual(len(self.rows("calls")), 2)

    def test_written_array_dimensions(self):
        self.source.write_text("""\
const int count = 3;
int folded[count];
void f(int n, int a[n][n]) {
    __typeof__(int[n]) b;
    int arr[] = {1, 2};
    int (*cb)(int p[5]);
}
""")
        self.extract()
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        expressions = {e for e, *_ in self.rows("exprs")}
        dims = self.rows("array_dimensions")
        self.assertCountEqual([(lines[d], int(i), k) for d, i, _, _, k in dims],
                              [(2, 0, "constant"), (3, 0, "variable"), (3, 1, "variable"),
                               (4, 0, "variable"), (5, 0, "unspecified")])
        self.assertTrue(all(e in expressions if k != "unspecified" else e == "0"
                            for _, _, _, e, k in dims))

    def test_literal_controls(self):
        self.load_fixture("literal_controls")
        first = self.command()
        self.source = self.root / "other.c"
        self.source.write_text(r'const char *another = "line\nnext";')
        self.extract(first, self.command())
        expected = ["a\tb\r\n", r"a\tb\r\n", '"quote"', "a\0b", "", "\n\n", "line\nnext"]
        self.assertCountEqual([v for _, v, _ in self.rows("const_values")], expected)
        output = json.loads(self.relic("query", self.root / "values.dl", "--db", self.db,
                                       "--format", "json"))
        self.assertCountEqual([row["value"] for row in output["result"]], expected)

    def test_literal_values_across_failed_compilation(self):
        self.load_fixture("literal_controls")
        commands = []
        for i, value in enumerate(["first", "discarded", "last"]):
            self.source = self.root / f"part{i}.c"
            source = f'const char *v{i} = "{value}\\n";\n'
            if i == 1:
                source += '#error compilation failed\n'
            self.source.write_text(source)
            commands.append(self.command())
        for partial in (False, True):
            self.extract(*commands, allow_partial=partial)
            expected = ["first\n", "last\n"]
            if partial:
                expected.append("discarded\n")
            output = json.loads(self.relic("query", self.root / "values.dl", "--db", self.db,
                                           "--format", "json"))
            self.assertCountEqual([row["value"] for row in output["result"]], expected)

    def test_query_requires_json_literal_schema(self):
        self.load_fixture("literal_controls")
        self.extract()
        path = self.db / "relic-db.json"
        metadata = json.loads(path.read_text())
        metadata["schema_version"] = 7
        path.write_text(json.dumps(metadata))
        (self.db / "const_values.facts").write_text('1\t"\t0\n')
        with self.assertRaises(subprocess.CalledProcessError) as error:
            self.relic("query", self.root / "values.dl", "--db", self.db)
        self.assertIn("Rebuild the database", error.exception.stderr)

    def test_subscript_pointer_casts(self):
        self.source.write_text("""\
int fetch(void *p, int *a, int i, unsigned long address) {
    return ((unsigned char *)p)[i] + (a)[i] + i[(int *)p]
         + ((char *)address)[i] + (a + 1)[i];
}
""")
        self.extract()
        names = {node: name for node, name, *_ in self.rows("variables")}
        refs = {e: names[v] for e, v, _ in self.rows("decl_refs_var")}
        self.assertCountEqual([(names[v], refs[i]) for _, v, i, _ in self.rows("subscript_refs")],
                              [("p", "i"), ("a", "i"), ("p", "i")])

    def test_subscript_base_conversions(self):
        self.source = self.root / "unit.cpp"
        self.source.write_text("""\
struct Base { int id; };
struct Derived : Base {};
int up(Derived *p, int i) { return ((Base *)p)[i].id; }
int down(Base *q, int i) { return static_cast<Derived *>(q)[i].id; }
int bytes(char *buf) { return ((int *)buf)[1]; }
""")
        self.extract()
        names = {node: name for node, name, *_ in self.rows("variables")}
        self.assertCountEqual([names[v] for _, v, _, _ in self.rows("subscript_refs")], ["p", "q", "buf"])

    def test_field_accesses(self):
        self.load_fixture("field_accesses")
        self.extract(self.command())
        names = {field: name for field, name, *_ in self.rows("fields")}
        refs = {e: names[field] for e, field, _ in self.rows("member_refs")}
        files = dict(self.rows("files"))
        access = self.rows("field_accesses")
        # Each access through the unnamed union also has an implicit step.
        # Only the named field has a position that a query can highlight.
        self.assertIn("", refs.values())
        self.assertCountEqual([e for e, *_ in access], [e for e, name in refs.items() if name])
        # The two copies of `p->value` in `TWICE` have different IDs.
        # Both refer to the same token. The definition of `GET` supplies
        # the name, so its range covers the invocation.
        lines = self.source.read_text().splitlines()
        actual = []
        for e, f, line, col, last, end, name, origin in access:
            self.assertEqual(files[f], str(self.source))
            self.assertEqual(name, refs[e])
            self.assertEqual(line, last)
            text = lines[int(line) - 1][int(col) - 1:int(end)]
            actual.append((int(line), int(col), text, int(origin)))
        self.assertCountEqual(actual, [
            (13, 8, "item", 0), (13, 13, "value", 0), (13, 24, "value", 0),
            (15, 9, "flag", 0), (16, 23, "value", 0), (16, 32, "GET(p)", 1),
            (16, 44, "NAME", 1), (17, 17, "value", 0), (17, 35, "value", 0),
            (17, 35, "value", 0), (18, 14, "CAT(val, ue)", 1), (18, 37, "NAME", 1),
        ])
        spans = {e: tuple(map(int, coords)) for e, _, *coords in self.rows("locations")}
        self.assertCountEqual([spans[e] for e, _, line, *_ in access if line in ("13", "15")], [
            (13, 5, 13, 11), (13, 5, 13, 17), (13, 21, 13, 28), (14, 5, 15, 12),
        ])

    def test_nested_field_macro(self):
        self.source.write_text("""\
struct S { int value; };
#define GET(p) ((p)->value)
#define ID(x) x
int read(struct S *p) { return ID(GET(p)) + ID(p->value); }
""")
        self.extract(self.command())
        # In `ID(GET(p))`, the inner macro supplies the name. In
        # `ID(p->value)`, the caller supplies the name.
        self.assertCountEqual([row[2:] for row in self.rows("field_accesses")], [
            ["4", "35", "4", "40", "value", "1"],
            ["4", "51", "4", "55", "value", "0"],
        ])

    def test_external_field_access(self):
        with tempfile.TemporaryDirectory() as external:
            (Path(external) / "api.h").write_text("struct State { int value; };")
            self.source.write_text('#include "api.h"\nvoid set(struct State *p) { p->value = 1; }\n')
            self.extract(self.command("-I", external))
        self.assertFalse(self.rows("fields"))
        (expr, _, _), = self.rows("member_refs")
        (node, f, *position), = self.rows("field_accesses")
        self.assertEqual(node, expr)
        self.assertEqual(dict(self.rows("files"))[f], str(self.source))
        self.assertEqual(position, ["2", "32", "2", "36", "value", "0"])

    def test_cpp_field_access(self):
        self.source = self.root / "unit.cpp"
        self.source.write_text("""\
struct S {
    int value;
    enum { constant };
    int read() { return value; }
};
int test(S s) { return s.read() + s.constant + s.value; }
""")
        self.extract(self.command("-std=c++17"))
        # The implicit `this` in `read` still has a written field name.
        # The method and the enum constant have no `field_accesses` rows.
        self.assertEqual(len(self.rows("member_refs")), 4)
        self.assertCountEqual([r[2:] for r in self.rows("field_accesses")], [
            ["4", "25", "4", "29", "value", "0"],
            ["6", "50", "6", "54", "value", "0"],
        ])

    def test_implicit_cpp_field_accesses(self):
        self.source = self.root / "unit.cpp"
        self.source.write_text("""\
struct Part { Part &operator=(const Part &); };
struct Box { Part item; Box &operator=(const Box &) = default; };
void copy(Box &a, Box &b) { a = b; }
struct Base { int value; };
struct Derived : Base {};
int read(Derived d) {
    auto [binding] = d;
    return binding + d.Base::value;
}
""")
        self.extract(self.command("-std=c++17"))
        # The default assignment copies `item`. The binding reads `value`.
        # Only the qualified access on line 8 contains a field name.
        self.assertEqual([r[2:] for r in self.rows("field_accesses")],
                         [["8", "30", "8", "34", "value", "0"]])

    def test_field_access_variants(self):
        self.source.write_text("""\
struct Pair { int left, right; };
int read(struct Pair *p) { return p->SIDE; }
""")
        self.extract(self.command("-DSIDE=left"), self.command("-DSIDE=right"))
        units = {node: unit for unit, node in self.membership()}
        names = {field: name for field, name, *_ in self.rows("fields")}
        refs = {e: names[field] for e, field, _ in self.rows("member_refs")}
        selected = {unit: arg.split("=")[1] for unit, _, arg in self.rows("compilation_args")
                    if arg.startswith("-DSIDE=")}
        accesses = self.rows("field_accesses")
        self.assertCountEqual([row[-2] for row in accesses], ["left", "right"])
        for e, _, line, col, last, end, name, origin in accesses:
            self.assertEqual(name, selected[units[e]])
            self.assertEqual(name, refs[e])
            self.assertEqual((line, col, last, end, origin), ("2", "38", "2", "41", "1"))

    def type_use_aliases(self):
        names = {a: name for a, name, *_ in self.rows("typedefs")}
        return {u: names[a] for u, a in self.rows("typedef_uses")}

    def test_type_use_declaration_identity(self):
        self.source.write_text("""\
typedef int Count;
typedef int Size;
#define DECLARE() Count x; Size y;
#define REPEAT(n) extern Count n; extern Size n; extern Count n;
DECLARE()
REPEAT(same)
extern Count n; Size n;
const Count plain, *ptr;
typedef Size *Address;
""")
        self.extract()
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        uses = self.type_use_aliases()
        parts = self.rows("decl_type_uses")
        owners = {d for d, *_ in self.rows("var_decls")} | {d for d, _ in self.rows("typedef_decls")}
        self.assertCountEqual([d for d, _, root in parts if root == "1"], owners)
        self.assertCountEqual([(names[d], uses[u], root) for d, u, root in parts if u in uses], [
            ("x", "Count", "1"), ("y", "Size", "1"), ("same", "Count", "1"), ("same", "Size", "1"),
            ("same", "Count", "1"), ("n", "Count", "1"), ("n", "Size", "1"), ("plain", "Count", "1"),
            ("ptr", "Count", "0"), ("Address", "Size", "0")])
        # In `extern Count n; Size n;`, use the declaration kind to
        # check which of the two declarations supplies each spelling.
        n = {d: kind for d, _, kind in self.rows("var_decls") if names[d] == "n"}
        self.assertCountEqual([(n[d], uses[u]) for d, u, _ in parts if d in n],
                              [("declaration", "Count"), ("tentative", "Size")])
        # All three declarations in `REPEAT(same)` have the same location,
        # variable and resolved type. Each still needs its own use ID.
        same = {d: var for d, var, _ in self.rows("var_decls") if names[d] == "same"}
        self.assertEqual(len(set(same.values())), 1)
        self.assertEqual(len({u for d, u, _ in parts if d in same}), 3)
        locations = {u: span for u, *span in self.rows("locations")}
        x, = [u for d, u, _ in parts if names[d] == "x"]
        y, = [u for d, u, _ in parts if names[d] == "y"]
        self.assertEqual(locations[x], locations[y])

    def test_type_use_declaration_boundaries(self):
        self.source.write_text("""\
typedef int Count, Size, Index;
#define DECLARE() _Alignas(Size) _Alignas(Index) Count x = (Index)0; Size a[sizeof(Count)];
DECLARE()
struct S { Count : 2; Size width : 3; } item;
enum E : Index { A };
int n = sizeof(struct Inner { Size field; });
typeof((Index)0) inferred;
typeof(Size *) derived;
_Atomic(Count) atom;
_Alignas(Size *) char aligned;
""")
        self.extract(self.command("-std=c23"))
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        fields = {f: name for f, name, *_ in self.rows("fields")}
        unnamed, = [d for d, f in self.rows("member_decls") if fields.get(f) == ""]
        self.assertNotIn(unnamed, names)
        names[unnamed] = "unnamed"
        uses = self.type_use_aliases()
        parts = self.rows("decl_type_uses")
        self.assertCountEqual([(names[d], uses[u], root) for d, u, root in parts if u in uses], [
            ("x", "Count", "1"), ("a", "Size", "0"), ("unnamed", "Count", "1"),
            ("width", "Size", "1"), ("E", "Index", "1"), ("field", "Size", "1"),
            ("derived", "Size", "0"), ("atom", "Count", "0")])
        operands = self.rows("expr_type_uses")
        self.assertCountEqual([(uses[u], root) for _, _, u, root in operands if u in uses],
                              [("Index", "1"), ("Count", "1"), ("Index", "1")])
        alignments = self.rows("attribute_type_uses")
        self.assertCountEqual([(uses[u], root) for _, _, u, root in alignments if u in uses],
                              [("Size", "1"), ("Index", "1"), ("Size", "0")])
        self.assertCountEqual([(a, i) for a, i, _, root in alignments if root == "1"],
                              [(a, i) for a, i, _ in self.rows("attribute_arg_types")])
        # A field declared in `sizeof` has its own type. Every type
        # belongs to exactly one declaration, expression or attribute.
        all_uses = [u for _, u, _ in parts] + [u for _, _, u, _ in operands + alignments]
        self.assertCountEqual(all_uses, [u for u, *_ in self.rows("type_uses")])
        children = {c for _, c, _ in self.rows("type_use_child")}
        self.assertEqual(children, {u for _, u, root in parts if root == "0"} |
                         {u for _, _, u, root in operands + alignments if root == "0"})

    def test_type_use_alignment_owners_in_one_macro(self):
        self.source.write_text("""\
typedef int T, U;
#define D() _Alignas(T) char x; _Alignas(U) char y;
D()
""")
        self.extract()
        names = {v: name for v, name, *_ in self.rows("variables")}
        owners = {a: names[v] for a, v, *_ in self.rows("attributes")}
        uses = self.type_use_aliases()
        aligned = self.rows("attribute_type_uses")
        self.assertCountEqual([(owners[a], i, uses[u], root) for a, i, u, root in aligned],
                              [("x", "0", "T", "1"), ("y", "0", "U", "1")])
        locations = {u: tuple(span) for u, *span in self.rows("locations")}
        self.assertEqual(len({locations[u] for u in uses}), 1)

    def test_type_use_attribute_arguments(self):
        self.source.write_text("""\
typedef int Count, Size;
#define TAG(k, T) __attribute__((type_tag_for_datatype(k, T)))
#define D() static const int a TAG(k, Count) = 1; static const int b TAG(k, Size) = 2;
D()
int callback TAG(k, Size (*)(Count, Size));
struct Bits { unsigned int size:8 __attribute__((preferred_type(Count))); };
int builtin TAG(k, int);
""")
        self.extract()
        names = {v: name for v, name, *_ in self.rows("variables") + self.rows("fields")}
        owners = {a: (names[v], attr) for a, v, attr, _ in self.rows("attributes")}
        types = {u: t for u, t, _ in self.rows("type_uses")}
        uses = self.type_use_aliases()
        written = self.rows("attribute_type_uses")
        self.assertCountEqual([(a, i, types[u]) for a, i, u, root in written if root == "1"],
                              [tuple(row) for row in self.rows("attribute_arg_types")])
        self.assertCountEqual([u for _, _, u, _ in written if u in uses], uses.keys())
        children = {c: pos for _, c, pos in self.rows("type_use_child")}
        tag = "type_tag_for_datatype"
        self.assertCountEqual([(*owners[a], i, uses[u], root, children.get(u))
                               for a, i, u, root in written if u in uses], [
            ("a", tag, "1", "Count", "1", None), ("b", tag, "1", "Size", "1", None),
            ("callback", tag, "1", "Size", "0", "0"), ("callback", tag, "1", "Count", "0", "1"),
            ("callback", tag, "1", "Size", "0", "2"), ("size", "preferred_type", "0", "Count", "1", None)])
        self.assertFalse(any(u in uses for _, u, _ in self.rows("decl_type_uses")))

    def test_type_use_inferred_block_return(self):
        self.source.write_text("""\
typedef int A, B;
int (^b)(A) = ^(B p) { return p; };
""")
        self.extract(self.command("-fblocks"))
        # The block has no written return type. The declaration of
        # `p` still names `B`. Only the type of the variable `b` uses `A`.
        (_, block, _), = self.rows("block_literals")
        (param, _, fn, index), = self.rows("func_params")
        self.assertEqual((fn, index), (block, "0"))
        owners = {d: v for d, v, _ in self.rows("var_decls")}
        uses = self.type_use_aliases()
        written = self.rows("decl_type_uses")
        self.assertNotIn(block, {d for d, _, _ in written})
        self.assertCountEqual([(owners[d] == param, uses[u], root) for d, u, root in written if u in uses],
                              [(True, "B", "1"), (False, "A", "0")])

    def test_type_use_zero_width_field(self):
        self.source.write_text("""\
typedef unsigned Width, Count;
struct S { Width :0; Count n:1; };
""")
        self.extract()
        bits = {f: width for f, _, width in self.rows("bit_fields")}
        fields = dict(self.rows("member_decls"))
        uses = self.type_use_aliases()
        self.assertCountEqual([(bits[fields[d]], uses[u], root) for d, u, root in self.rows("decl_type_uses")
                               if u in uses], [("0", "Width", "1"), ("1", "Count", "1")])

    def test_type_use_unselected_generic_association(self):
        self.source.write_text("""\
typedef int A, B;
int x = _Generic(0, A: 1, default: _Generic(0, A *: (B)1, default: sizeof(B *)));
""")
        self.extract()
        # The first association supplies the value of `x`. The inner
        # selection, cast and `sizeof` still own their written types.
        exprs = {e: kind for e, kind, _ in self.rows("exprs")}
        uses = self.type_use_aliases()
        self.assertCountEqual([(exprs[e], uses[u], root) for e, _, u, root in self.rows("expr_type_uses")
                               if u in uses], [
            ("GenericSelectionExpr", "A", "1"), ("GenericSelectionExpr", "A", "0"),
            ("CStyleCastExpr", "B", "1"), ("UnaryExprOrTypeTraitExpr", "B", "0")])

    def test_type_use_attributed_function_aliases(self):
        self.source.write_text("""\
typedef int Count;
typedef void First(int), Second(int);
#define NR __attribute__((noreturn))
#define D() First x NR; Second y NR;
D()
First z;
typedef Count Get(Count);
Get (wrapped) NR;
Get *ptr NR;
typedef Get *Callback;
struct Box { Callback field NR; };
void ordinary(int) NR;
""")
        self.extract()
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        actual = {u: t for u, t, _ in self.rows("type_uses")}
        aliases = {a: (name, t) for a, name, t, _ in self.rows("typedefs")}
        used = dict(self.rows("typedef_uses"))
        parts = self.rows("decl_type_uses")
        selected = {"x", "y", "z", "wrapped", "ptr", "field", "ordinary"}
        written = [(d, u, root) for d, u, root in parts if names.get(d) in selected and u in used]
        # A use of `Get` does not repeat either use of `Count` in
        # the alias declaration. The token for `Callback` names the
        # entire pointer. The token for `Get` in `Get *ptr NR;` does not.
        self.assertCountEqual([(names[d], aliases[used[u]][0], root) for d, u, root in written], [
            ("x", "First", "0"), ("y", "Second", "0"), ("z", "First", "1"),
            ("wrapped", "Get", "0"), ("ptr", "Get", "0"), ("field", "Callback", "0")])
        functions = dict(self.rows("func_decl_typedefs"))
        ranges = {n: tuple(map(int, coords)) for n, _, *coords in self.rows("locations")}
        expected = {"x": (5, 1, 5, 3), "y": (5, 1, 5, 3), "z": (6, 1, 6, 5),
                    "wrapped": (8, 1, 8, 3), "ptr": (9, 1, 9, 3), "field": (11, 14, 11, 21)}
        for d, u, _ in written:
            self.assertEqual(actual[u], aliases[used[u]][1])
            self.assertEqual(ranges[u], expected[names[d]])
            if names[d] in ("x", "y", "z", "wrapped"):
                self.assertEqual(used[u], functions[d])
        self.assertEqual([ranges[u] for d, u, root in parts if names.get(d) == "ptr" and root == "1"],
                         [(9, 1, 9, 5)])

    def test_type_use_attributed_local_aliases(self):
        self.source.write_text("""\
typedef void Work(int);
#define NR __attribute__((noreturn))
void run(void) {
    typedef void Local(int);
    Local inside NR;
    Work other NR;
    Local *p NR = 0;
    {
        typedef void Work(int);
        Work nearer NR;
        { typedef void Work(int); Work inner NR; }
        Work again NR;
    }
    Work outer NR;
}
""")
        self.extract()
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        declared = {a: lines[d] for d, a in self.rows("typedef_decls")}
        used = dict(self.rows("typedef_uses"))
        # The three declarations of `Work` have identical types.
        # The innermost open block selects the alias at each token.
        expected = [("inside", 4), ("other", 1), ("nearer", 9), ("inner", 11), ("again", 9), ("outer", 1)]
        self.assertCountEqual([(names[d], declared[a]) for d, a in self.rows("func_decl_typedefs")], expected)
        self.assertCountEqual([(names[d], declared[used[u]]) for d, u, _ in self.rows("decl_type_uses")
                               if u in used], expected + [("p", 4)])

    def test_type_use_attributed_alias_scope(self):
        self.source.write_text("""\
typedef void Work(int);
#define NR __attribute__((noreturn))
void f(void) {
    typedef void Work(Work *arg NR);
    Work inner NR;
}
Work outer NR;
typedef void Before(int *);
typedef void Before(int a[sizeof(Before * NR)]);
Before latest NR;
struct Work { Work *member NR; };
void g(void) {
    typedef void Work(Work *arg NR) __attribute__((ms_abi));
    Work local NR;
}
""")
        self.extract(self.command("--target=x86_64-linux-gnu"))
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        declared = {a: lines[d] for d, a in self.rows("typedef_decls")}
        used = dict(self.rows("typedef_uses"))
        # The parameter of each local `Work` still uses the outer alias,
        # even when a calling convention follows the parameter list.
        # The tag `struct Work` cannot hide the alias in the field type.
        self.assertCountEqual([(names[d], declared[used[u]]) for d, u, _ in self.rows("decl_type_uses")
                               if u in used], [("Work", 1), ("inner", 4), ("outer", 1),
                                              ("latest", 9), ("member", 1), ("Work", 1), ("local", 13)])
        # The two declarations of `Before` give the same function type.
        # Only the first declaration is in scope in the array bound.
        self.assertEqual([declared[used[u]] for _, _, u, _ in self.rows("expr_type_uses") if u in used], [8])
        self.assertCountEqual([(names[d], declared[a]) for d, a in self.rows("func_decl_typedefs")],
                              [("inner", 4), ("outer", 1), ("latest", 9), ("local", 13)])

    def test_type_use_attributed_alias_spelling(self):
        self.source.write_text(r"""typedef void Task(int);
#define NR __attribute__((noreturn))
Tas\
k stop NR;
Task plain NR;
typedef void Tâsk(int);
T\u00E2sk escaped NR;
Tâsk direct NR;
""")
        self.extract()
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        aliases = {a: name for a, name, *_ in self.rows("typedefs")}
        uses = self.type_use_aliases()
        ranges = {n: tuple(map(int, coords)) for n, _, *coords in self.rows("locations")}
        # The spelling selects the alias. Keep the original token range
        # even when Clang joins two lines or decodes a character escape.
        expected = [("stop", "Task", (3, 1, 4, 1)), ("plain", "Task", (5, 1, 5, 4)),
                    ("escaped", "Tâsk", (7, 1, 7, 9)), ("direct", "Tâsk", (8, 1, 8, 5))]
        self.assertCountEqual([(names[d], uses[u], ranges[u]) for d, u, _ in self.rows("decl_type_uses")
                               if u in uses], expected)
        self.assertCountEqual([(names[d], aliases[a]) for d, a in self.rows("func_decl_typedefs")],
                              [(name, alias) for name, alias, _ in expected])

    def test_type_use_attributed_typeof(self):
        self.source.write_text("""\
typedef void Task(int), Other(int);
#define NR __attribute__((noreturn))
__typeof__(Task) stop NR;
__typeof__(Task *) p NR;
__typeof__(Task) *q NR;
__typeof__(Task) control;
__typeof__(__typeof__(Other) *) nested NR;
typeof_unqual(Task *const) unqualified NR;
#define DECLARE(A, B) __typeof__(A) first NR; __typeof__(B) second NR;
DECLARE(Other, Task)
""")
        self.extract(self.command("-std=gnu23"))
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        uses = self.type_use_aliases()
        written = {u: names[d] for d, u, _ in self.rows("decl_type_uses")}
        # Clang can replace the type at the operator with a function
        # type and its return type. None of these declarations repeats
        # the `void` in the alias definitions.
        types = dict(self.rows("types"))
        self.assertCountEqual([written[u] for u, t, _ in self.rows("type_uses") if types[t] == "void"],
                              ["Task", "Other"])
        self.assertCountEqual([(written[u], alias) for u, alias in uses.items()], [
            ("stop", "Task"), ("p", "Task"), ("q", "Task"), ("control", "Task"),
            ("nested", "Other"), ("unqualified", "Task"), ("first", "Other"), ("second", "Task")])
        ranges = {n: tuple(map(int, coords)) for n, _, *coords in self.rows("locations")}
        self.assertEqual({written[u]: ranges[u] for u in uses if written[u] in ("stop", "p", "q", "control")},
                         {"stop": (3, 12, 3, 15), "p": (4, 12, 4, 15),
                          "q": (5, 12, 5, 15), "control": (6, 12, 6, 15)})
        # In `p`, the operand includes the pointer. In `q`, the
        # pointer is outside the operator. Both use the same alias.
        self.assertCountEqual([ranges[u] for _, u, root in self.rows("decl_type_uses")
                               if root == "1" and written[u] in ("p", "q")], [(4, 1, 4, 18), (5, 1, 5, 18)])
        operands = self.rows("typeof_types")
        pointers = {t for t, k, _ in self.rows("derived_types") if k == "Pointer"}
        self.assertCountEqual([(written[u], t in pointers, flag) for u, t, flag in operands], [
            ("stop", False, "0"), ("p", True, "0"), ("q", False, "0"), ("control", False, "0"),
            ("nested", True, "0"), ("nested", False, "0"), ("unqualified", True, "1"),
            ("first", False, "0"), ("second", False, "0")])

    def test_type_use_attributed_typeof_declarators(self):
        self.source.write_text("""\
typedef int Count, Size;
typedef void Task(int);
typedef void (*Callback)(int);
#define NR __attribute__((noreturn))
__typeof__(void (*)(Count)) handler NR;
__typeof__(Task (*)) wrapped NR;
__typeof__(Count (Size)) fn NR;
__typeof__(Task *[2]) tasks NR;
__typeof__(Callback[2]) callbacks NR;
__typeof__(Count (*)(Size)) plain;
""")
        self.extract()
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        uses = self.type_use_aliases()
        positions = {c: int(i) for _, c, i in self.rows("type_use_child")}
        ranges = {n: tuple(map(int, coords)) for n, _, *coords in self.rows("locations")}
        # Function results use position zero. The first parameter uses
        # position one, including a parameter in a function pointer.
        self.assertCountEqual([(names[d], uses[u], positions[u], ranges[u])
                               for d, u, _ in self.rows("decl_type_uses") if u in uses], [
            ("handler", "Count", 1, (5, 21, 5, 25)), ("wrapped", "Task", 0, (6, 12, 6, 15)),
            ("fn", "Count", 0, (7, 12, 7, 16)), ("fn", "Size", 1, (7, 19, 7, 22)),
            ("tasks", "Task", 0, (8, 12, 8, 15)), ("callbacks", "Callback", 0, (9, 12, 9, 19)),
            ("plain", "Count", 0, (10, 12, 10, 16)), ("plain", "Size", 1, (10, 22, 10, 25))])
        # The two written bounds give one dimension each. A pointer
        # belongs to the element of `tasks`, outside the array bound.
        self.assertCountEqual([(names[d], i, p, k) for d, i, p, _, k in self.rows("array_dimensions")],
                              [("tasks", "0", "0", "constant"), ("callbacks", "0", "0", "constant")])

    def test_type_use_attributed_typeof_parameter_scope(self):
        self.source.write_text("""\
typedef int Unit, M;
#define NR __attribute__((noreturn))
void run(char M) {
    __typeof__(void (*)(Unit a[sizeof(M)])) hidden NR;
    __typeof__(void (*)(Unit a[sizeof(M)])) plain;
}
__typeof__(void (*)(Unit Unit)) named NR;
__typeof__(void (*)(Unit Unit)) ordinary;
__typeof__(void (*)(M M, Unit a[sizeof(M)])) inner NR;
__typeof__(void (*)(Unit a[sizeof(M)])) visible NR;
""")
        self.extract()
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        uses = self.type_use_aliases()
        locations = {n: (int(line), int(col)) for n, _, line, col, *_ in self.rows("locations")}
        # A parameter name can repeat the name of its type. Only the
        # first token names the type in both `Unit Unit` and `M M`.
        self.assertCountEqual([(names[d], uses[u], locations[u]) for d, u, _ in self.rows("decl_type_uses")
                               if u in uses], [
            ("hidden", "Unit", (4, 25)), ("plain", "Unit", (5, 25)),
            ("named", "Unit", (7, 21)), ("ordinary", "Unit", (8, 21)),
            ("inner", "M", (9, 21)), ("inner", "Unit", (9, 26)), ("visible", "Unit", (10, 21))])
        # The parameter of `run` and the callback parameter each hide
        # the alias. Only the bound in `visible` contains a type use.
        self.assertEqual([(uses[u], locations[u]) for _, _, u, _ in self.rows("expr_type_uses") if u in uses],
                         [("M", (10, 35))])
        param, = [v for v, *_ in self.rows("func_params")]
        self.assertCountEqual([locations[e][0] for e, v, _ in self.rows("decl_refs_var") if v == param], [4, 5])
        self.assertFalse(self.rows("diagnostics"))

    def test_type_use_attributed_typeof_variable_bound(self):
        self.source.write_text("""\
typedef int Count, Element;
#define NR __attribute__((noreturn))
__typeof__(void (*)(Count n, Element (*p)[n])) sized NR;
__typeof__(void (*)(Count n, Element (*p)[n])) plain;
""")
        self.extract()
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        uses = self.type_use_aliases()
        locations = {n: (int(line), int(col)) for n, _, line, col, *_ in self.rows("locations")}
        # Both declarations use the first parameter for the bound.
        # The attributed declaration must keep both written aliases.
        self.assertCountEqual([(names[d], uses[u], locations[u]) for d, u, _ in self.rows("decl_type_uses")
                               if u in uses], [
            ("sized", "Count", (3, 21)), ("sized", "Element", (3, 30)),
            ("plain", "Count", (4, 21)), ("plain", "Element", (4, 30))])
        self.assertFalse(self.rows("diagnostics"))

    def test_type_use_attributed_typeof_nested_bounds(self):
        self.source.write_text("""\
typedef int Index, Cell, Hidden;
#define NR __attribute__((noreturn))
#define PARAM(N) __typeof__(Cell[N]) *p
__typeof__(void (*)(Index n, PARAM(n))) nested NR;
__typeof__(void (*)(Index n, PARAM(n))) plain;
__typeof__(void (*)(int Hidden, __typeof__(Cell[sizeof(Hidden)]) *p)) shadow NR;
__typeof__(void (*)(int Hidden, __typeof__(Cell[sizeof(Hidden)]) *p)) control;
__typeof__(void (*)(Index n, __typeof__(n) value)) expression NR;
""")
        self.extract()
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        uses = self.type_use_aliases()
        # Clang must see each parameter before reading the inner
        # operand. In particular, both readings of `sizeof(Hidden)`
        # give the same size. Only the parameter is in scope.
        self.assertCountEqual([(names[d], uses[u]) for d, u, _ in self.rows("decl_type_uses") if u in uses], [
            ("nested", "Index"), ("nested", "Cell"), ("plain", "Index"), ("plain", "Cell"),
            ("shadow", "Cell"), ("control", "Cell"), ("expression", "Index")])
        self.assertNotIn("Hidden", uses.values())
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        params = {v: name for v, name, k, *_ in self.rows("variables") if k == "Parameter"}
        refs = self.rows("decl_refs_var")
        self.assertEqual(len(params), 5)
        self.assertCountEqual([(lines[e], lines[v], params[v]) for e, v, _ in refs],
                              [(4, 4, "n"), (5, 5, "n"), (6, 6, "Hidden"), (7, 7, "Hidden"), (8, 8, "n")])
        self.assertFalse(self.rows("diagnostics"))

    def test_type_use_attributed_typeof_returns_and_builtins(self):
        self.source.write_text("""\
typedef int Index, Cell;
#define NR __attribute__((noreturn))
__typeof__(void (*(*)(Cell))(Index n, Cell (*p)[n])) make NR;
__typeof__(void (*(*)(Cell))(Index n, Cell (*p)[n])) plain;
void f(int bound) {
    __typeof__(Cell (*(*)(Index))[bound]) row NR;
    __typeof__(Cell (*(*)(Index))[bound]) control;
}
__typeof__(void (*)(__builtin_va_list, Index)) print NR;
__typeof__(void (*)(__builtin_va_list, Index)) raw;
""")
        self.extract(self.command("--target=x86_64-linux-gnu"))
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        uses = self.type_use_aliases()
        columns = {n: int(col) for n, _, _, col, *_ in self.rows("locations")}
        # The return type can contain a variable array directly or
        # inside a returned callback. The compiler also supplies a
        # declaration for `__builtin_va_list` without a source position.
        expected = {
            "make": [("Cell", 23), ("Index", 30), ("Cell", 39)],
            "row": [("Cell", 16), ("Index", 27)],
            "print": [("__builtin_va_list", 21), ("Index", 40)],
        }
        for name, control in [("make", "plain"), ("row", "control"), ("print", "raw")]:
            for owner in (name, control):
                self.assertCountEqual([(uses[u], columns[u]) for d, u, _ in self.rows("decl_type_uses")
                                       if u in uses and names[d] == owner], expected[name], owner)
        self.assertFalse(self.rows("diagnostics"))

    def test_type_use_attributed_typeof_nested_attributes(self):
        self.source.write_text("""\
typedef int Width, Cell;
#define NR __attribute__((noreturn))
#define INNER(B) __typeof__(void (*)(Cell (*p)[B])) cb NR
__typeof__(void (*)(char Width, INNER(sizeof(Width)))) shadow NR;
__typeof__(void (*)(char Width, INNER(sizeof(Width)))) plain;
__typeof__(void (*)(int length, INNER(length))) sized NR;
__typeof__(void (*)(int length, INNER(length))) control;
__typeof__(void (*)(INNER(sizeof(Width)))) visible NR;
""")
        self.extract()
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        uses = self.type_use_aliases()
        # The attribute on `cb` can remove the inner prototype even
        # after Clang restores the outer one. A second lookup must
        # find the parameters of that outer prototype.
        self.assertCountEqual([(names[d], uses[u]) for d, u, _ in self.rows("decl_type_uses") if u in uses],
                              [(name, "Cell") for name in ("shadow", "plain", "sized", "control", "visible")])
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        params = {v: name for v, name, k, *_ in self.rows("variables") if k == "Parameter"}
        self.assertCountEqual([(lines[e], lines[v], params[v]) for e, v, _ in self.rows("decl_refs_var")],
                              [(4, 4, "Width"), (5, 5, "Width"), (6, 6, "length"), (7, 7, "length")])
        self.assertEqual([(uses[u], lines[u]) for _, _, u, _ in self.rows("expr_type_uses") if u in uses],
                         [("Width", 8)])

    def test_type_use_attributed_typeof_enumerator_scope(self):
        self.source.write_text("""\
typedef int Size;
#define NR __attribute__((noreturn))
void run(void) {
    enum {
        Size = sizeof(__typeof__(void (int a[sizeof(Size)])) *NR),
        Next = sizeof(__typeof__(void (int a[sizeof(Size)])) *NR)
    };
}
""")
        self.extract()
        # The first bound still uses the outer alias. The next
        # enumerator can use the value of the completed `Size`.
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        uses = self.type_use_aliases()
        self.assertEqual([(uses[u], lines[u]) for _, _, u, _ in self.rows("expr_type_uses") if u in uses],
                         [("Size", 5)])
        self.assertEqual([(lines[e], lines[c]) for e, c, _ in self.rows("decl_refs_enum_const")], [(6, 5)])

    def test_type_use_attributed_typeof_parameter_enum(self):
        self.source.write_text("""\
typedef int Width;
#define NR __attribute__((noreturn))
void run(enum { Width = 3 } e) {
    __typeof__(void (*)(int a[sizeof(Width)])) hidden NR;
    __typeof__(void (*)(int a[sizeof(Width)])) plain;
}
void prototype(enum { Width = 4 } e);
__typeof__(void (*)(int a[sizeof(Width)])) visible NR;
""")
        self.extract(self.command("-Wno-visibility"))
        # The enumerator in the definition hides the alias throughout
        # the body of `run`. The one in the prototype goes out of scope
        # at the closing parenthesis. The bound on `visible` uses the alias.
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        uses = self.type_use_aliases()
        self.assertEqual([(uses[u], lines[u]) for _, _, u, _ in self.rows("expr_type_uses") if u in uses],
                         [("Width", 8)])
        self.assertCountEqual([(lines[e], lines[c]) for e, c, _ in self.rows("decl_refs_enum_const")],
                              [(4, 3), (5, 3)])

    def test_type_use_attributed_typeof_record_parameter_enum(self):
        self.source.write_text("""\
typedef int Width;
#define NR __attribute__((noreturn))
void run(struct Outer { union { enum { Width = 3 } e; } f; } s) {
    __typeof__(void (*)(int a[sizeof(Width)])) hidden NR;
    __typeof__(void (*)(int a[sizeof(Width)])) plain;
}
void prototype(struct Arg { enum { Width = 4 } e; } p,
               __typeof__(void (*)(int a[sizeof(Width)])) cb NR);
void control(struct Call { void (*cb)(enum { Width = 5 } e); } s) {
    __typeof__(void (*)(int a[sizeof(Width)])) visible NR;
    __typeof__(void (*)(int a[sizeof(Width)])) plain;
}
""")
        self.extract(self.command("-Wno-visibility"))
        # A record does not end the scope of the enumerator. The
        # bounds in `run` and the later parameter of `prototype` use
        # that value. The callback in `struct Call` has its own parameter
        # list. Its enumerator cannot hide the alias in `control`.
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        uses = self.type_use_aliases()
        self.assertCountEqual([(uses[u], lines[u]) for _, _, u, _ in self.rows("expr_type_uses") if u in uses],
                              [("Width", 10), ("Width", 11)])
        self.assertCountEqual([(lines[e], lines[c]) for e, c, _ in self.rows("decl_refs_enum_const")],
                              [(4, 3), (5, 3), (8, 7)])

    def test_type_use_attributed_typeof_callback_parameter_enum(self):
        self.source.write_text("""\
typedef int Width;
#define NR __attribute__((noreturn))
void (*cb)(struct Outer { union { enum { Width = 3 } e; } f, g; } s,
           __typeof__(void (*)(int a[sizeof(Width)])) inner NR,
           __typeof__(void (*)(int a[sizeof(Width)])) plain);
__typeof__(void (*)(int a[sizeof(Width)])) outside NR;
void (*control)(struct Arg { void (*f)(enum { Width = 4 } e); } s,
                __typeof__(void (*)(int a[sizeof(Width)])) visible NR,
                __typeof__(void (*)(int a[sizeof(Width)])) plain);
void run(void) {
    void (*local)(struct Item { struct Item *next; enum { Width = 5 } *p; } s,
                  __typeof__(void (*)(int a[sizeof(Width)])) inner NR);
    __typeof__(void (*)(int a[sizeof(Width)])) after NR;
}
""")
        self.extract(self.command("-Wno-visibility"))
        # The records in `cb` and `local` introduce enumerators for
        # later parameters. The fields `f` and `g` share one union.
        # The alias becomes visible again after each callback's
        # parameter list. In `control`, the parameter list of the
        # field `f` ends before the two bounds.
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        uses = self.type_use_aliases()
        self.assertCountEqual([(uses[u], lines[u]) for _, _, u, _ in self.rows("expr_type_uses") if u in uses],
                              [("Width", 6), ("Width", 8), ("Width", 9), ("Width", 13)])
        self.assertCountEqual([(lines[e], lines[c]) for e, c, _ in self.rows("decl_refs_enum_const")],
                              [(4, 3), (5, 3), (12, 11)])

    def test_type_use_attributed_typeof_callback_parameter_operands(self):
        self.source.write_text("""\
typedef int Width;
#define NR __attribute__((noreturn))
#define PARAM __typeof__(void (*)(int a[sizeof(Width)]))
void (*record)(__typeof__(struct S { enum { Width = 2 } e; }) s, PARAM inner NR, PARAM plain);
void (*bound)(int x[sizeof(enum { Width = 3 })], PARAM inner NR, PARAM plain);
void (*member)(struct Arg { union { enum { Width = 4 } e; }; } s, PARAM inner NR, PARAM plain);
PARAM outside NR;
""")
        self.extract(self.command("-Wno-visibility"))
        # A type operand, an array bound and an anonymous member
        # can each introduce the enumerator. Both expansions of
        # `PARAM` in each callback refer to its own `Width`. Only
        # the expansion after all three callbacks uses the alias.
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        uses = self.type_use_aliases()
        self.assertEqual([(uses[u], lines[u]) for _, _, u, _ in self.rows("expr_type_uses") if u in uses],
                         [("Width", 7)])
        self.assertCountEqual([(lines[e], lines[c]) for e, c, _ in self.rows("decl_refs_enum_const")],
                              [(4, 4), (4, 4), (5, 5), (5, 5), (6, 6), (6, 6)])

    def test_type_use_attributed_typeof_local_callback_enum_scope(self):
        self.source.write_text("""\
typedef int Width;
#define NR __attribute__((noreturn))
#define PARAM __typeof__(void (*)(int a[sizeof(Width)]))
void run(void) {
    struct Member { void (*f)(enum { Width = 3 } e,
                              PARAM inside NR, PARAM plain); } member;
    PARAM after NR;
    PARAM after_plain;
    struct Local { enum { Width = 4 } e; } local;
    PARAM hidden NR;
    PARAM hidden_plain;
}
PARAM outside NR;
""")
        self.extract(self.command("-Wno-visibility"))
        # Both enums occur in a local record. Only the first belongs
        # to a callback. Its enumerator goes out of scope before
        # `after`. The second hides the alias until the end of `run`.
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        uses = self.type_use_aliases()
        self.assertCountEqual([(uses[u], lines[u]) for _, _, u, _ in self.rows("expr_type_uses") if u in uses],
                              [("Width", 7), ("Width", 8), ("Width", 13)])
        self.assertCountEqual([(lines[e], lines[c]) for e, c, _ in self.rows("decl_refs_enum_const")],
                              [(6, 5), (6, 5), (10, 9), (11, 9)])

    def test_type_use_attributed_typeof_parameter_attribute_scope(self):
        self.source.write_text("""\
typedef int Width;
#define NR __attribute__((noreturn))
#define PARAM __typeof__(void (*)(int a[sizeof(Width)]))
#define ALIGN __attribute__((aligned(sizeof(enum { Width = 3 }))))
void (*cb)(int x ALIGN, PARAM inner NR, PARAM plain);
PARAM after NR;
void run(int x ALIGN) {
    PARAM hidden NR;
    PARAM hidden_plain;
}
PARAM outside NR;
""")
        self.extract(self.command("-Wno-visibility"))
        # The enum in `ALIGN` belongs to the parameter list. In
        # `cb`, only the later parameters use it. The definition
        # of `run` extends the scope of its enumerator through the body.
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        uses = self.type_use_aliases()
        self.assertCountEqual([(uses[u], lines[u]) for _, _, u, _ in self.rows("expr_type_uses") if u in uses],
                              [("Width", 6), ("Width", 11)])
        self.assertCountEqual([(lines[e], lines[c]) for e, c, _ in self.rows("decl_refs_enum_const")],
                              [(5, 5), (5, 5), (8, 7), (9, 7)])

    def test_type_use_attributed_typeof_shared_parameter(self):
        self.source.write_text("""\
typedef void (*Action)(int);
#define NR __attribute__((noreturn))
__typeof__(void (*)(Action prior, __typeof__(prior) cb NR, __typeof__(prior) next)) root NR;
__typeof__(void (*)(Action prior, __typeof__(prior) cb NR, __typeof__(prior) next)) plain;
""")
        self.extract()
        # Clang retains the original operand of the operator on `cb`.
        # Reading the outer type again gives a new operand on `next`.
        # Both refer to the same declaration of `prior` on each line.
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        params = {v: lines[v] for v, name, k, *_ in self.rows("variables") if k == "Parameter" and name == "prior"}
        self.assertCountEqual(params.values(), [3, 4])
        refs = {e: v for e, v, _ in self.rows("decl_refs_var")}
        self.assertCountEqual([(lines[e], params[refs[e]]) for _, e, _ in self.rows("typeof_exprs")],
                              [(3, 3), (3, 3), (4, 4), (4, 4)])

    def test_type_use_attributed_parenthesized_pointers(self):
        self.source.write_text("""\
typedef void Task(int);
#define NR __attribute__((noreturn))
#define STAR *
Task *(p) NR;
Task *plain NR;
Task STAR((wrapped)) NR;
Task (other) NR;
Task *const (qualified) NR = 0;
Task *const (same) = 0;
Task *const STAR volatile ((nested)) NR = 0;
""")
        self.extract()
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        ranges = {n: tuple(map(int, coords)) for n, _, *coords in self.rows("locations")}
        roots = {names[d]: u for d, u, root in self.rows("decl_type_uses") if root == "1"}
        # Both the pointer and the parentheses around the name must
        # include the star. The function `other` has no pointer.
        self.assertEqual(ranges[roots["p"]], (4, 1, 4, 6))
        self.assertEqual(ranges[roots["plain"]], (5, 1, 5, 6))
        self.assertEqual(ranges[roots["wrapped"]], (6, 1, 6, 9))
        self.assertEqual(ranges[roots["other"]], (7, 1, 7, 4))
        # A qualifier can separate the parentheses from the pointer
        # in Clang's type. The plain type keeps the complete range from
        # Clang. Each recovered range must reach the last star.
        self.assertEqual(ranges[roots["qualified"]], (8, 1, 8, 6))
        self.assertEqual(ranges[roots["same"]], (9, 1, 9, 18))
        self.assertEqual(ranges[roots["nested"]], (10, 1, 10, 16))
        stars = {u for u, name, _, k in self.rows("macro_uses") if k == "expansion" and name == "STAR"}
        pointers = [t for t, u, _ in self.rows("macro_dependencies") if u in stars]
        self.assertIn(roots["wrapped"], pointers)
        self.assertIn(roots["nested"], pointers)

    def test_type_use_attributed_array_and_block_ranges(self):
        self.source.write_text("""\
typedef void Task(int);
#define NR __attribute__((noreturn))
#define DIM 3
#define CARET ^
Task *jobs[2] NR;
Task *plain[2];
Task *queue[DIM][4] NR;
Task *control[DIM][4];
Task ^block NR;
Task ^normal;
Task CARET macro NR;
Task ^table[DIM] NR;
Task *(*entry)[DIM] NR;
""")
        self.extract(self.command("-fblocks"))
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        ranges = {n: tuple(map(int, coords)) for n, _, *coords in self.rows("locations")}
        roots = {names[d]: u for d, u, root in self.rows("decl_type_uses") if root == "1"}
        # An array includes the last closing bracket. A block pointer
        # ends at the caret or at the end of the macro that supplies it.
        for line, (name, end) in enumerate([("jobs", 13), ("plain", 14), ("queue", 19), ("control", 21),
                                            ("block", 6), ("normal", 6), ("macro", 10), ("table", 16),
                                            ("entry", 19)], 5):
            self.assertEqual(ranges[roots[name]], (line, 1, line, end), name)
        macros = {u: n for u, n, _, kind in self.rows("macro_uses") if kind == "expansion"}
        deps = {(t, macros[u]) for t, u, _ in self.rows("macro_dependencies") if u in macros}
        self.assertIn((roots["macro"], "CARET"), deps)
        for name in ("queue", "control", "table", "entry"):
            self.assertIn((roots[name], "DIM"), deps)
        # A trailing `NR` changes the function type even when the
        # written range stops at the closing bracket or the caret.
        # Both the declaration and its type depend on that expansion.
        expected = ["jobs", "queue", "block", "macro", "table", "entry"]
        self.assertCountEqual([names[d] for d, macro in deps if d in names and macro == "NR"], expected)
        self.assertCountEqual([name for name, u in roots.items() if (u, "NR") in deps], expected)
        # The element type of `table` ends at the caret. Only the array
        # depends on the bound `DIM`.
        element, = [c for p, c, _ in self.rows("type_use_child") if p == roots["table"]]
        self.assertEqual(ranges[element], (12, 1, 12, 6))
        self.assertNotIn((element, "DIM"), deps)

    def test_type_use_grouped_array_attributes(self):
        self.source.write_text("""\
typedef void Task(int);
#define NR __attribute__((noreturn))
#define DIM 3
#define ARRAY [2]
#define USED __attribute__((unused))
Task *first[DIM] NR, *plain[DIM], *last[DIM] NR;
Task (*group[DIM]) NR, *other[2] NR, *control[DIM];
Task *bounds ARRAY NR, *next ARRAY;
Task *before[2], *after[DIM] USED NR;
""")
        self.extract()
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        roots = {u: names[d] for d, u, root in self.rows("decl_type_uses") if root == "1"}
        positions = {n: (int(line), int(col)) for n, _, line, col, *_ in self.rows("locations")}
        # The same macro can supply a bound or an attribute in several
        # declarators. Match each expansion by line and column so that
        # an earlier declarator cannot supply the macro for a later one.
        expected = [("first", 6, 13), ("first", 6, 18), ("plain", 6, 29), ("last", 6, 41), ("last", 6, 46),
                    ("group", 7, 14), ("group", 7, 20), ("other", 7, 34), ("control", 7, 47),
                    ("bounds", 8, 14), ("bounds", 8, 20), ("next", 8, 30), ("after", 9, 25), ("after", 9, 35)]
        deps = self.rows("macro_dependencies")
        # Only the declaration of `after` uses `USED`. Its type depends
        # on `DIM` and the second attribute, `NR`.
        self.assertCountEqual([(names[d], *positions[u]) for d, u, _ in deps if d in names],
                              expected + [("after", 9, 30)])
        self.assertCountEqual([(roots[t], *positions[u]) for t, u, _ in deps if t in roots], expected)

    def test_type_use_attributed_typeof_commands(self):
        self.source.write_text("""\
typedef int Count, Size;
#define NR __attribute__((noreturn))
#define DECLARE(A, B) __typeof__(A (*)(B, A)) handler NR;
DECLARE(RESULT, Size)
""")
        commands = [self.command("-DRESULT=Count"), self.command("-DRESULT=Size")]
        for order in (commands, commands[::-1]):
            self.extract(*order)
            members = set(self.membership())
            uses = self.type_use_aliases()
            positions = {c: int(i) for _, c, i in self.rows("type_use_child")}
            for unit, _, flag in self.rows("compilation_args"):
                if flag.startswith("-DRESULT="):
                    alias = flag.split("=")[1]
                    self.assertCountEqual([(positions[u], uses[u]) for d, u, _ in self.rows("decl_type_uses")
                                           if u in uses and (unit, d) in members and (unit, u) in members],
                                          [(0, alias), (1, "Size"), (2, alias)])

    def test_type_use_attributed_typeof_isolation(self):
        self.source.write_text("""\
typedef int A, B;
#define NR __attribute__((noreturn))
__typeof__(void (*)(A x)) before NR;
enum { N = 2 };
__typeof__(void (*)(A a[N])) bound NR;
struct Limits { int count; } limits;
__typeof__(void (*)(int a[sizeof(limits.count)])) member NR;
__typeof__(void (*)(B x)) after NR;
""")
        self.extract()
        # Clang can find the enumerator `N` by ordinary name lookup.
        # The separate parser can fail to resolve the member `count`.
        # Keep the original compilation free of extra diagnostics.
        # The declarations on both sides must retain their aliases.
        self.assertFalse(self.rows("diagnostics"))
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        uses = self.type_use_aliases()
        self.assertCountEqual([(names[d], uses[u]) for d, u, _ in self.rows("decl_type_uses") if u in uses],
                              [("before", "A"), ("bound", "A"), ("after", "B")])

    def test_type_use_attributed_typeof_expression(self):
        self.source.write_text("""\
typedef void (*Callback)(int);
#define NR __attribute__((noreturn))
__typeof__(Callback) visible NR;
void f(Callback Callback) {
    __typeof__(Callback) hidden NR;
    __typeof__(__typeof__(Callback)) nested NR;
}
""")
        self.extract()
        # The parameter hides the alias in both expressions. The
        # declaration of `visible` has the same type and uses the alias.
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        uses = self.type_use_aliases()
        written = {u: names[d] for d, u, _ in self.rows("decl_type_uses")}
        self.assertCountEqual([written[u] for u in uses], ["visible", "Callback"])
        refs = {e: v for e, v, _ in self.rows("decl_refs_var")}
        param, = [v for v, *_ in self.rows("func_params")]
        self.assertCountEqual([(written[u], refs[e]) for u, e, _ in self.rows("typeof_exprs")],
                              [("hidden", param), ("nested", param)])
        self.assertCountEqual([names[d] for _, d, role in self.rows("expr_owners") if role == "TypeOf"],
                              ["hidden", "nested"])

    def test_type_use_implicit_member(self):
        self.source.write_text("""\
typedef struct { int n; } Inner, Other;
struct Outer { Inner; };
struct Qualified { const Inner; };
struct Atomic { _Atomic Inner; };
struct Selected { ALIAS; };
struct Ordinary { struct { int i; }; };
""")
        commands = [self.command("-fms-extensions", "-DALIAS=Inner"),
                    self.command("-fms-extensions", "-DALIAS=Other")]
        for order in (commands, commands[::-1]):
            self.extract(*order)
            members = set(self.membership())
            uses = self.type_use_aliases()
            fields = {f: t for f, name, _, t, *_ in self.rows("fields") if not name}
            tags = {t: name for _, t, name, _ in self.rows("tag_decls")}
            sites = {d: tags[fields[f]] for d, f in self.rows("member_decls") if f in fields}
            generated = {n for n, kind in self.rows("generated_nodes") if kind == "Field"}
            self.assertEqual(set(fields), generated)
            self.assertNotIn("Ordinary", sites.values())
            self.assertTrue(set(sites).isdisjoint(d for d, *_ in self.rows("decl_names")))
            # The compiler supplies the field. The source supplies the
            # type. Only `Selected` changes the alias between commands.
            for unit, _, flag in self.rows("compilation_args"):
                if flag.startswith("-DALIAS="):
                    self.assertCountEqual([(sites[d], uses[u], root) for d, u, root in self.rows("decl_type_uses")
                                           if d in sites and u in uses and (unit, d) in members], [
                        ("Outer", "Inner", "1"), ("Qualified", "Inner", "1"),
                        ("Atomic", "Inner", "0"), ("Selected", flag.split("=")[1], "1")])

    def test_type_use_vector_typeof_element(self):
        self.source.write_text("""\
typedef float Real;
typedef __typeof__(Real) Vec __attribute__((vector_size(16)));
typedef __typeof__(Real) Scalar;
typedef Real V __attribute__((vector_size(16)));
""")
        self.extract()
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        uses = self.type_use_aliases()
        ranges = {n: tuple(map(int, coords)) for n, _, *coords in self.rows("locations")}
        # In both `Vec` and `Scalar`, `Real` starts inside the parentheses.
        # Only `V` has an alias at the start of the element type.
        self.assertCountEqual([(names[d], ranges[u]) for d, u, _ in self.rows("decl_type_uses")
                               if uses.get(u) == "Real"],
                              [("Vec", (2, 20, 2, 23)), ("Scalar", (3, 20, 3, 23)), ("V", (4, 9, 4, 12))])

    def test_type_use_vector_elements(self):
        self.source.write_text("""\
typedef float Real, Scalar;
#define V __attribute__((vector_size(16)))
Real V load(void);
Real V value;
typedef Real Vec V;
Vec normal;
Scalar V *ptr;
typedef Scalar Ext __attribute__((ext_vector_type(4)));
float V builtin;
int n = sizeof(Real V);
void store(Scalar V arg);
""")
        self.extract()
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        uses = self.type_use_aliases()
        written = self.rows("decl_type_uses")
        self.assertCountEqual([(names[d], uses[u], root) for d, u, root in written if u in uses], [
            ("load", "Real", "0"), ("value", "Real", "0"), ("Vec", "Real", "0"), ("normal", "Vec", "1"),
            ("ptr", "Scalar", "0"), ("Ext", "Scalar", "0"), ("arg", "Scalar", "0")])
        self.assertEqual([(uses[u], root) for _, _, u, root in self.rows("expr_type_uses") if u in uses],
                         [("Real", "0")])
        # The alias names the scalar. Its parent use has the vector
        # type. A use of the vector alias `Vec` stops at that name.
        types = {u: t for u, t, _ in self.rows("type_uses")}
        element = {t: part for t, kind, part in self.rows("derived_types") if kind == "Vector"}
        parents = {c: p for p, c, pos in self.rows("type_use_child") if pos == "0"}
        locations = {u: tuple(map(int, span)) for u, _, *span in self.rows("locations")}
        lines = self.source.read_text().splitlines()
        for u, name in uses.items():
            line, start, end, last = locations[u]
            self.assertEqual(line, end)
            self.assertEqual(lines[line - 1][start - 1:last], name)
            if name != "Vec":
                self.assertEqual(types[u], element[types[parents[u]]])

    def test_type_use_callback_positions(self):
        self.source.write_text("""\
typedef int A, B, C;
#define CALLS() A (*cb)(B (*)(C, A), B, C); int n = sizeof(C (*)(B, A));
CALLS()
B f(C arg, A (*fp)(B, C));
A f(B arg, C (*fp)(A, B)) { return arg; }
int old(x, y) C y; B x; { return x; }
A (^block)(B) = ^C(A p) { return p; };
""")
        self.extract(self.command("-std=gnu17", "-fblocks"))
        uses = self.type_use_aliases()
        children = self.rows("type_use_child")
        links = {(p, i): c for p, c, i in children}
        self.assertEqual(len(links), len(children))
        parts = self.rows("decl_type_uses")
        roots = {d: u for d, u, root in parts if root == "1"}
        self.assertCountEqual([d for d, _, root in parts if root == "1"], roots.keys())
        for param, fn, pos, *_ in self.rows("param_decls"):
            self.assertEqual(links[roots[fn], str(int(pos) + 1)], roots[param])
        # Follow the pointer and the parentheses to each function.
        # Retain all parameter positions, including repeated aliases.
        def signature(root):
            while (root, "1") not in links:
                root = links[root, "0"]
            return tuple(uses.get(links[root, str(i)], "callback")
                         for i in range(sum(p == root for p, _ in links)))

        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        cb, = [root for d, root in roots.items() if names.get(d) == "cb"]
        self.assertEqual(signature(cb), ("A", "callback", "B", "C"))
        nested, = [c for p, c, i in children if i == "1" and (p, "3") in links]
        self.assertEqual(signature(nested), ("B", "C", "A"))
        self.assertCountEqual([signature(root) for d, root in roots.items() if names.get(d) == "fp"],
                              [("A", "B", "C"), ("C", "A", "B")])
        self.assertCountEqual([(definition, signature(roots[d])) for d, _, definition in self.rows("func_decls")
                               if names[d] == "f"],
                              [("0", ("B", "C", "callback")), ("1", ("A", "B", "callback"))])
        _, block, _ = self.rows("block_literals")[0]
        self.assertEqual(signature(roots[block]), ("C", "A"))
        operand, = [u for _, _, u, root in self.rows("expr_type_uses") if root == "1"]
        self.assertEqual(signature(operand), ("C", "B", "A"))

    def test_type_use_shared_operands(self):
        self.source.write_text("""\
typedef int T;
#define TWICE(e) ((e) + (e))
typeof(sizeof(T *)) first, second;
void f(int n) { int a[sizeof(T *) + n]; int b[TWICE(sizeof(T *))]; }
""")
        self.extract(self.command("-std=c23"))
        # The declarations of `first` and `second` share one expression.
        # Relic visits the bound of `a` explicitly in `VisitVarDecl` and
        # again during normal traversal. The macro supplies two separate
        # expressions at the same source position.
        operands = self.rows("expr_type_uses")
        roots = [(e, u) for e, _, u, root in operands if root == "1"]
        self.assertEqual(len(roots), 4)
        self.assertEqual(len({e for e, _ in roots}), 4)
        uses = self.type_use_aliases()
        self.assertCountEqual([e for e, _, u, _ in operands if u in uses], [e for e, _ in roots])
        self.assertCountEqual([(p, i) for p, c, i in self.rows("type_use_child") if c in uses],
                              [(u, "0") for _, u in roots])

    def test_type_use_header_reuse(self):
        (self.root / "shared.h").write_text("""\
typedef int Count, Size;
#define PAIR(T, U) extern T v; extern U (*cb)(T, U);
PAIR(FIRST, SECOND)
""")
        self.source.write_text('#include "shared.h"\n')
        commands = [self.command("-DFIRST=Count", "-DSECOND=Size"),
                    self.command("-DFIRST=Count", "-DSECOND=Size", "-w"),
                    self.command("-DFIRST=Size", "-DSECOND=Count")]
        for order in (commands, commands[::-1]):
            self.extract(*order)
            members = set(self.membership())
            uses = self.type_use_aliases()
            names = {d: name for d, *_, name, _ in self.rows("decl_names")}
            links = {child: pos for _, child, pos in self.rows("type_use_child")}
            parts = [(d, u) for d, u, _ in self.rows("decl_type_uses") if u in uses]
            self.assertEqual(len(parts), 8)
            for unit, _, arg in self.rows("compilation_args"):
                if arg.startswith("-DFIRST="):
                    first = arg.split("=")[1]
                    second = "Size" if first == "Count" else "Count"
                    rows = [(names[d], uses[u], links.get(u)) for d, u in parts
                            if (unit, d) in members and (unit, u) in members]
                    self.assertCountEqual(rows, [("v", first, None), ("cb", second, "0"),
                                                 ("cb", first, "1"), ("cb", second, "2")])

    def test_type_use_shared_c_and_cpp_header(self):
        (self.root / "shared.h").write_text("""\
typedef int Count;
extern Count *ptr;
struct Example { Count *field; };
void fn(Count arg);
""")
        self.source.write_text('#include "shared.h"\n')
        commands = [self.command("-std=c17"), self.command("-x", "c++", "-std=c++17")]
        for order in (commands, commands[::-1]):
            self.extract(*order)
            # Both languages record the alias uses. Only C supplies
            # the links to the declaration and its written type.
            languages = dict(self.rows("compilation_languages"))
            members = set(self.membership())
            uses = self.type_use_aliases()
            self.assertCountEqual([languages[unit] for unit, u in members if u in uses],
                                  ["C"] * 3 + ["C++"] * 3)
            names = {d: name for d, *_, name, _ in self.rows("decl_names")}
            parts = self.rows("decl_type_uses")
            self.assertCountEqual([(names[d], uses[u], root) for d, u, root in parts if u in uses],
                                  [("ptr", "Count", "0"), ("field", "Count", "0"), ("arg", "Count", "1")])
            nodes = {node for d, u, _ in parts for node in (d, u)}
            nodes.update(node for p, c, _ in self.rows("type_use_child") for node in (p, c))
            self.assertEqual({(languages[unit], node) for unit, node in members if node in nodes},
                             {("C", node) for node in nodes})

    def test_type_use_vector_destination_aliases(self):
        self.source.write_text("""\
typedef float F4 __attribute__((vector_size(16)));
typedef int I4 __attribute__((vector_size(16)));
typedef int J4 __attribute__((vector_size(16)));
I4 convert(F4 v) { return __builtin_convertvector(v, DEST); }
""")
        commands = [self.command("-DDEST=I4"), self.command("-DDEST=J4")]
        for order in (commands, commands[::-1]):
            self.extract(*order)
            # Only the destination alias changes. Both commands keep
            # the same vector type and the same return type spelling.
            dest = {unit: arg.split("=")[1] for unit, _, arg in self.rows("compilation_args")
                    if arg.startswith("-DDEST=")}
            members = set(self.membership())
            uses = self.type_use_aliases()
            operands = self.rows("expr_type_uses")
            self.assertCountEqual([(dest[unit], uses[u], pos, root) for e, pos, u, root in operands
                                   for unit in dest if (unit, e) in members and (unit, u) in members],
                                  [("I4", "I4", "0", "1"), ("J4", "J4", "0", "1")])
            functions = {d for d, _, _ in self.rows("func_decls")}
            self.assertCountEqual([uses[u] for d, u, _ in self.rows("decl_type_uses")
                                   if d in functions and u in uses], ["I4", "I4"])

    def test_type_use_shared_expression_reuse(self):
        self.source.write_text("""\
typedef int T;
typeof(sizeof(T *)) first = INIT, second, third;
int other[sizeof(T)] = { INIT }, independent;
""")
        # A change to `INIT` requires a new group of declarations for
        # the shared `sizeof(T *)`. The bound of `other` belongs only
        # to `other`, so all three commands can reuse `independent`.
        commands = [self.command("-std=c23", "-DINIT=1"),
                    self.command("-std=c23", "-DINIT=1", "-w"),
                    self.command("-std=c23", "-DINIT=2")]
        for order in (commands, commands[::-1]):
            self.extract(*order)
            members = set(self.membership())
            names = {d: name for d, *_, name, _ in self.rows("decl_names")}
            operands = {u: e for u, e, _ in self.rows("typeof_exprs")}
            parts = self.rows("expr_type_uses")
            for unit, *_ in self.rows("compilations"):
                shared = {names[d]: operands[u] for d, u, _ in self.rows("decl_type_uses")
                          if u in operands and (unit, d) in members}
                self.assertEqual(set(shared), {"first", "second", "third"})
                expr = shared["first"]
                self.assertEqual(set(shared.values()), {expr})
                self.assertIn((unit, expr), members)
                self.assertCountEqual([root for e, _, u, root in parts if e == expr and (unit, u) in members],
                                      ["1", "0"])
            self.assertCountEqual([names[d] for d, *_ in self.rows("var_decls")],
                                  ["first", "second", "third", "other"] * 2 + ["independent"])

    def test_type_use_repeated_declaration_visits(self):
        self.source.write_text("""\
typedef int T;
void f(int n) {
    int a[({ _Alignas(T) T i = n; i; })];
    __typeof__(({ _Alignas(T) T j = n; j; })) first, second;
}
""")
        self.extract(self.command("-std=gnu17"))
        # Relic visits `i` in the bound of `a` explicitly in `VisitVarDecl`
        # and again during normal traversal. Both `first` and `second`
        # use the expression that declares `j`. For each of `i` and `j`,
        # keep one use for the variable type and one for the alignment.
        names = {d: name for d, *_, name, _ in self.rows("decl_names")}
        uses = self.type_use_aliases()
        written = self.rows("decl_type_uses")
        aligned = self.rows("attribute_type_uses")
        self.assertCountEqual([(names[d], root) for d, u, root in written if u in uses], [("i", "1"), ("j", "1")])
        self.assertCountEqual([a for a, _, u, root in aligned if u in uses and root == "1"],
                              [a for a, *_ in self.rows("attribute_arg_types")])
        self.assertCountEqual(uses.values(), ["T"] * 4)

    def test_type_use_inherited_alignment(self):
        self.source.write_text("""\
#include "api.h"
typedef int Size, Count;
_Alignas(Size) extern int x;
extern int x;
#define DECLARE(n, T) _Alignas(Size) extern int n; _Alignas(T) extern int n;
DECLARE(y, Count)
DECLARE(z, Size)
extern int external;
typedef int Word __attribute__((aligned(sizeof(Count))));
""")
        with tempfile.TemporaryDirectory() as external:
            (Path(external) / "api.h").write_text("typedef int Other; _Alignas(Other) extern int external;\n")
            self.extract(self.command("-I", external))
        # Only the first declaration of `x` spells an alignment. Each
        # declaration of `y` or `z` spells its own alignment. The header
        # supplies the only alignment for `external`.
        names = {v: name for v, name, *_ in self.rows("variables")}
        owners = {a: names[v] for a, v, *_ in self.rows("attributes") if v in names}
        uses = self.type_use_aliases()
        aligned = self.rows("attribute_type_uses")
        # The alignment of `Word` has an expression. The use of
        # `Count` belongs to `sizeof`, even without an attribute ID.
        operand, = [u for _, _, u, root in self.rows("expr_type_uses") if root == "1"]
        self.assertEqual(uses[operand], "Count")
        self.assertCountEqual([u for _, _, u, _ in aligned] + [operand], uses.keys())
        self.assertCountEqual([(owners[a], uses[u]) for a, _, u, root in aligned if root == "1"], [
            ("x", "Size"), ("y", "Size"), ("y", "Count"), ("z", "Size"), ("z", "Size"), ("external", "Other")])

    def test_type_use_shared_alignment_expression(self):
        for alignment in ("_Alignas(sizeof(T *))", "__attribute__((aligned(sizeof(T *))))"):
            self.source.write_text(f"typedef int T; {alignment} char first = INIT, second;\n")
            commands = [self.command("-DINIT=1"), self.command("-DINIT=2")]
            for order in (commands, commands[::-1]):
                self.extract(*order)
                members = set(self.membership())
                # The two attributes have separate constant expressions.
                # Each compilation must keep their common `sizeof` and
                # both type uses, even when only `first` changes.
                arguments = {e for _, _, e in self.rows("attribute_arg_exprs")}
                children = {e: child for e, child, *_ in self.rows("expr_child") if e in arguments}
                for unit, *_ in self.rows("compilations"):
                    values = [e for e in arguments if (unit, e) in members]
                    self.assertEqual(len(values), 2)
                    size = children[values[0]]
                    self.assertEqual(children[values[1]], size)
                    self.assertIn((unit, size), members)
                    self.assertCountEqual([root for e, _, u, root in self.rows("expr_type_uses")
                                           if e == size and (unit, u) in members], ["1", "0"])

    def test_type_use_shared_function_expression(self):
        self.source.write_text("""\
typedef int T;
__typeof__(sizeof(T)) f(void), g(void);
__typeof__(sizeof(T[sizeof(T)])) outer(void), inner(void);
""")
        self.extract()
        functions = {f: name for f, name, *_ in self.rows("functions")}
        operands = self.rows("expr_type_uses")
        exprs = self.rows("exprs")
        uses = self.rows("type_uses")
        self.assertEqual(len(operands), 4)
        self.assertEqual(len(self.type_use_aliases()), 3)
        # The second pair shares the complete array operand, including
        # its nested bound. Both expressions belong to both functions.
        for expr, _, use, _ in operands:
            owners = [functions[f] for e, _, f in exprs if expr == e]
            self.assertIn(sorted(owners), [["f", "g"], ["inner", "outer"]])
            self.assertCountEqual([functions[f] for u, _, f in uses if u == use], owners)

    def test_expression_type_uses(self):
        self.source.write_text("""\
typedef int Count;
typedef int Other;
#define BOTH(v) ((Count)(v) + (Other)(v))
int value = BOTH(1);
int size = sizeof(Count *);
int array(void) { return (Count[]){1,2}[1]; }
int tag = sizeof(struct S { Count member; });
int nested = sizeof(Count[sizeof(Other)]);
int qualified = sizeof(const Count);
int selected = _Generic(0, default: 1, Count: 2);
int signature = sizeof(void (*)(Other));
typedef float F4 __attribute__((vector_size(16)));
typedef int I4 __attribute__((vector_size(16)));
I4 convert(F4 v) { return __builtin_convertvector(v, I4); }
int via_type = sizeof(__typeof__(Count));
struct Pair { int member; } pair = { .member = (Other)1 };
""")
        self.extract()
        exprs = {e: k for e, k, _ in self.rows("exprs")}
        aliases = {a: name for a, name, *_ in self.rows("typedefs")}
        uses = {u: aliases[a] for u, a in self.rows("typedef_uses")}
        locations = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        parts = self.rows("expr_type_uses")
        roots = {(e, pos) for e, pos, _, root in parts if root == "1"}
        self.assertEqual(roots, {(e, pos) for e, pos, _, _ in parts})
        self.assertCountEqual(
            [(locations[e], exprs[e], pos, uses[u], root) for e, pos, u, root in parts if u in uses],
            [(4, "CStyleCastExpr", "0", "Count", "1"), (4, "CStyleCastExpr", "0", "Other", "1"),
             (5, "UnaryExprOrTypeTraitExpr", "0", "Count", "0"),
             (6, "CompoundLiteralExpr", "0", "Count", "0"),
             (8, "UnaryExprOrTypeTraitExpr", "0", "Count", "0"),
             (8, "UnaryExprOrTypeTraitExpr", "0", "Other", "1"),
             (9, "UnaryExprOrTypeTraitExpr", "0", "Count", "1"),
             (10, "GenericSelectionExpr", "1", "Count", "1"),
             (11, "UnaryExprOrTypeTraitExpr", "0", "Other", "0"),
             (14, "ConvertVectorExpr", "0", "I4", "1"),
             (15, "UnaryExprOrTypeTraitExpr", "0", "Count", "0"),
             (16, "CStyleCastExpr", "0", "Other", "1")],
        )
        # Both casts expand at the same macro call. Check the left
        # operand separately. That operand uses `Count`. A join on
        # the location alone would give the left operand both type names.
        left = next(child for e, child, pos, _ in self.rows("expr_child") if exprs[e] == "Add" and pos == "0")
        self.assertEqual([uses[u] for e, _, u, _ in parts if e == left], ["Count"])

    def test_value_reads(self):
        self.source.write_text("""\
int f(int *p, int x, int a[3]) {
    int b[4];
    int v = x;
    x = 1;
    x += 2;
    (*p)++;
    b[1] = v;
    return a[1] + x + sizeof(x) + sizeof(x + 1);
}
void pointers(int x, int a[3]) {
    int *p = &x;
    int *q = &a[x];
    (x)--;
    (void)sizeof(x++);
    (void)sizeof(int[x]);
}
""")
        self.extract()
        expr = {e: (kind, f) for e, kind, f in self.rows("exprs")}
        text = {e: value for e, value, _ in self.rows("expr_text")}
        line = {e: int(row) for e, _, row, *_ in self.rows("locations")}
        reads = []
        for operation, obj, kind, func in self.rows("value_reads"):
            self.assertEqual(expr[operation][1], func)
            self.assertEqual(expr[obj][1], func)
            reads.append((line[operation], kind, text[obj]))
        self.assertCountEqual(
            reads, [(3, "Load", "x"), (5, "Update", "x"), (6, "Load", "p"),
                    (6, "Update", "*p"), (7, "Load", "v"), (8, "Load", "a"),
                    (8, "Load", "a[1]"), (8, "Load", "x"), (8, "Load", "x"),
                    (12, "Load", "a"), (12, "Load", "x"), (13, "Update", "x"),
                    (14, "Update", "x"), (15, "Load", "x")],
        )

    def test_array_bound_reads(self):
        self.source.write_text("""\
void f(int n, int a[*]);
void f(int n, int a[n]) {
    int b[n];
    int c[(n)];
    int d[n + 1];
}
""")
        self.extract()
        expr = {e: k for e, k, _ in self.rows("exprs")}
        line = {e: int(row) for e, _, row, *_ in self.rows("locations")}
        reads = self.rows("value_reads")
        self.assertCountEqual([line[op] for op, *_ in reads], [2, 3, 4, 5])
        for op, obj, kind, _ in reads:
            self.assertEqual((expr[op], expr[obj], kind), ("ImplicitCastExpr", "DeclRefExpr", "Load"))

    def test_compound_types(self):
        self.source.write_text("""\
void f(unsigned char x, double d, int *p) {
    x += 2;
    x *= d;
    x <<= 2u;
    p += 1;
    x = 1;
}
void more(unsigned short v, unsigned long n) {
    v >>= n;
    v |= n;
    ++v;
}
typedef unsigned int Word;
typedef int *Pointer;
void aliases(Word x, Pointer p) { x += 1; p += 2; }
void qualified(int *volatile p) { p -= 1; }
""")
        self.extract()
        names = dict(self.rows("types"))
        stored = {e: names[t] for e, t, *_ in self.rows("expr_types")}
        text = {e: code for e, code, _ in self.rows("expr_text")}
        self.assertCountEqual(
            [(text[e], stored[e], names[left], names[result])
             for e, left, result in self.rows("compound_types")],
            [("x += 2", "unsigned char", "int", "int"),
             ("x *= d", "unsigned char", "double", "double"),
             ("x <<= 2u", "unsigned char", "int", "int"),
             ("p += 1", "int *", "int *", "int *"),
             ("v >>= n", "unsigned short", "int", "int"),
             ("v |= n", "unsigned short", "unsigned long", "unsigned long"),
             ("x += 1", "unsigned int", "unsigned int", "unsigned int"),
             ("p += 2", "int *", "int *", "int *"),
             ("p -= 1", "int *", "int *volatile", "int *volatile")],
        )

    def test_parameter_aliases(self):
        self.source.write_text("""\
typedef int Count;
typedef int Other;
void take(Count x, Other *p);
void take(Other x, int *p) {}
typedef Count Total;
typedef Count Handler(Other);
void apply(Total a[4], Count (*cb)(Other), void (*notify)(Count), Handler h);
void unnamed(const Count *, Other);
""")
        self.extract()
        aliases = {a: name for a, name, *_ in self.rows("typedefs")}
        params = {s: (decl, pos, name) for s, decl, pos, _, name in self.rows("param_decls")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        self.assertCountEqual(
            [(lines[params[s][0]], *params[s][1:], aliases[a]) for s, a in self.rows("param_decl_aliases")],
            [(3, "0", "x", "Count"), (3, "1", "p", "Other"), (4, "0", "x", "Other"),
             (7, "0", "a", "Total"), (7, "1", "cb", "Count"), (7, "3", "h", "Handler"),
             (8, "0", "", "Count"), (8, "1", "", "Other")],
        )

    def test_return_aliases(self):
        self.source.write_text("""\
typedef int Count;
typedef int Other;
Count get(void);
Other get(void) { return 1; }
typedef Count Getter(void);
Getter read_value;
typedef Count Total;
const Total *next(void);
Count (*factory(void))(Other);
int (*plain(void))(Count);
void block(void) { typedef int Count; Count local(void); }
__typeof__(Count) typed(void);
Count global;
__typeof__(global) inferred(void);
""")
        self.extract()
        names = {f: name for f, name, *_ in self.rows("functions")}
        funcs = {d: names[f] for d, f, _ in self.rows("func_decls")}
        aliases = {a: name for a, name, *_ in self.rows("typedefs")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        rows = self.rows("return_aliases")
        self.assertCountEqual(
            [(lines[d], funcs[d], aliases[a]) for d, a in rows],
            [(3, "get", "Count"), (4, "get", "Other"), (6, "read_value", "Count"),
             (8, "next", "Total"), (9, "factory", "Count"), (11, "local", "Count"),
             (12, "typed", "Count")],
        )
        self.assertEqual(len({a for _, a in rows if aliases[a] == "Count"}), 2)

    def test_return_alias_wrappers(self):
        self.source.write_text("""\
typedef int Count;
typedef float Real;
_Atomic(Count) *next(void);
Real __attribute__((vector_size(16))) load(void);
Count (^make(void))(void);
Count original(void);
__typeof__(original) other;
void atomic(_Atomic(Count) *arg);
""")
        self.extract(self.command("-fblocks"))
        names = {f: name for f, name, *_ in self.rows("functions")}
        funcs = {d: names[f] for d, f, _ in self.rows("func_decls")}
        aliases = {a: name for a, name, *_ in self.rows("typedefs")}
        self.assertCountEqual(
            [(funcs[d], aliases[a]) for d, a in self.rows("return_aliases")],
            [("next", "Count"), ("load", "Real"), ("make", "Count"), ("original", "Count")],
        )

    def test_return_alias_in_typeof(self):
        self.source.write_text("""\
typedef int Count;
Count original(void);
typedef __typeof__(original) Fn;
Fn other;
typedef const Count Const;
__typeof_unqual__(Const) unqualified(void);
""")
        self.extract(self.command("-std=c23"))
        names = {a: name for a, name, *_ in self.rows("typedefs")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        self.assertCountEqual([(lines[d], names[a]) for d, a in self.rows("return_aliases")],
                              [(2, "Count"), (6, "Const")])

    def test_tag_declaration_forms(self):
        self.source.write_text("""\
struct Free { int x; };
struct WithVar { int x; } v;
typedef struct WithAlias { int y; } Alias;
typedef struct { int z; } Anonymous;
struct Later;
struct Later *ptr;
void f(void) { struct Local { int x; }; }
enum Mode { On } mode;
union U { int n; };
struct New *pointer;
int size = sizeof(struct Inline { int n; });
void use(struct Param *p);
struct Outer { union { int n; }; };
""")
        self.extract()
        tags = {d: name for d, _, name, _ in self.rows("tag_decls")}
        scope = dict(self.rows("type_decl_scopes"))
        forms = self.rows("tag_decl_forms")
        self.assertCountEqual([d for d, _ in forms], tags.keys())
        self.assertCountEqual(
            [(tags[d], scope[d], form) for d, form in forms],
            [("Free", "File", "Standalone"), ("WithVar", "File", "Embedded"),
             ("WithAlias", "Typedef", "Embedded"), ("", "Typedef", "Embedded"),
             ("Later", "File", "Standalone"), ("Local", "Function", "Standalone"),
             ("Mode", "File", "Embedded"), ("U", "File", "Standalone"),
             ("New", "File", "Embedded"), ("Inline", "File", "Embedded"),
             ("Param", "Prototype", "Embedded"), ("Outer", "File", "Standalone"),
             ("", "Record", "Standalone")],
        )

    def test_tag_form_after_qualified_reference(self):
        self.source.write_text("""\
struct A { int n; } a;
struct A const;
int size = sizeof(struct I { int n; });
struct I volatile;
#define DECLARE(tag) struct tag { int n; } variable
DECLARE(B);
struct B const;
""")
        self.extract()
        tags = {d: name for d, _, name, _ in self.rows("tag_decls")}
        self.assertCountEqual([(tags[d], form) for d, form in self.rows("tag_decl_forms")],
                              [(name, "Embedded") for name in ("A", "B", "I")])

    def test_tag_form_across_commands(self):
        self.source.write_text("""\
struct T { int n; }
#ifdef VAR
v
#endif
;
""")
        self.extract(self.command("-DVAR"), self.command("-UVAR"))
        sites = dict(self.rows("tag_decl_forms"))
        self.assertCountEqual(sites.values(), ["Standalone", "Embedded"])
        commands = {site: {u for u, n in self.membership() if n == site} for site in sites}
        self.assertTrue(all(len(units) == 1 for units in commands.values()))
        self.assertEqual(len(set.union(*commands.values())), 2)

    def test_tag_form_with_anonymous_member(self):
        self.source.write_text("""\
struct Outer { struct Inner { int n; }; };
struct Outer2 { struct Inner2 { int n; } x; };
struct Inner2 const;
struct Outer3 { const struct Qualified { int q; }; };
struct Existing { int m; };
struct Holder { struct Existing; };
struct Other { struct Named { int o; } x; struct Named const; };
struct Last { struct Both { int p; } y; struct Both; };
struct Atomic { _Atomic struct Direct { int n; }; };
struct Again { struct Repeated { int n; } x; _Atomic struct Repeated; };
""")
        self.extract(self.command("-fms-extensions"))
        tags = {d: (name, definition) for d, _, name, definition in self.rows("tag_decls")}
        forms = [(tags[d], form) for d, form in self.rows("tag_decl_forms")]
        members = {"Inner", "Inner2", "Qualified", "Existing", "Named", "Both", "Direct", "Repeated"}
        self.assertCountEqual(
            [row for row in forms if row[0][0] in members],
            [(("Inner", "1"), "Standalone"), (("Inner2", "1"), "Embedded"),
             (("Qualified", "1"), "Standalone"), (("Existing", "1"), "Standalone"),
             (("Existing", "0"), "Standalone"), (("Named", "1"), "Embedded"),
             (("Both", "1"), "Embedded"), (("Both", "0"), "Standalone"),
             (("Direct", "1"), "Standalone"), (("Repeated", "1"), "Embedded"),
             (("Repeated", "0"), "Standalone")],
        )

    def test_compilation_languages(self):
        self.source.write_text("int n;\n")
        cxx = self.command()
        cxx["arguments"][0] = "clang++"
        commands = [
            (self.command(), "C"),
            (self.command("-x", "c++"), "C++"),
            (cxx, "C++"),
            (self.command("-x", "c++", "-x", "c"), "C"),
            (self.command("-x", "c++-header"), "C++"),
        ]
        self.extract(*(command for command, _ in commands))
        args = {}
        for unit, index, value in self.rows("compilation_original_args"):
            args.setdefault(unit, {})[int(index)] = value
        self.assertTrue(all(success == "1" for *_, success in self.rows("compilations")))
        self.assertCountEqual(
            [([args[unit][i] for i in sorted(args[unit])], language)
             for unit, language in self.rows("compilation_languages")],
            [(command["arguments"], language) for command, language in commands],
        )

    def test_language_after_error(self):
        self.source.write_text("int n = ;\n")
        for partial in [False, True]:
            with self.subTest(partial=partial):
                self.extract(self.command("-x", "c++"), self.command(directory=self.root / "missing"),
                             allow_partial=partial)
                parsed, = [unit for unit, _, directory, _ in self.rows("compilations")
                           if directory == str(self.root)]
                self.assertEqual(self.rows("compilation_languages"), [[parsed, "C++"]])

    def test_padding_fields(self):
        self.source.write_text("""\
#define GAP unsigned : WIDTH, : 0
struct S { unsigned head : 3; GAP; unsigned next : 4; };
struct S pair = {1, 2};
""")
        self.extract(self.command("-DWIDTH=5"), self.command("-DWIDTH=6"))
        fields = {f: (name, int(pos)) for f, name, _, _, pos, *_ in self.rows("fields")}
        widths = {f: int(width) for f, width, _ in self.rows("bit_fields")}
        self.assertCountEqual(
            [(*field, widths[f]) for f, field in fields.items()],
            [("head", 0, 3), ("", 1, 5), ("", 1, 6), ("", 2, 0), ("next", 3, 4)],
        )
        self.assertEqual({fields[f] for _, _, f, _, _ in self.rows("field_inits")},
                         {("head", 0), ("next", 3)})

    def test_implicit_field_with_named_type(self):
        self.source.write_text("""\
struct Outer { struct Inner { int n; }; };
int value(struct Outer *p) { return p->n; }
""")
        self.extract(self.command("-fms-extensions"))
        fields = {f: name for f, name, *_ in self.rows("fields")}
        generated = set(map(tuple, self.rows("generated_nodes")))
        self.assertCountEqual(fields.values(), ["", "n"])
        self.assertCountEqual([(fields[f], (f, "Field") in generated, (expr, "Member") in generated)
                               for expr, f, _ in self.rows("member_refs")],
                              [("", True, True), ("n", False, False)])

    def test_statement_expression_values(self):
        self.source.write_text("""\
int f(int x) { return ({ x; x + 1; }); }
void g(int x) { ({ x + 2; ; }); }
int h(int x) { return ({ label: x + 3; }); }
void i(int x) { ({ x + 4; if (x) x++; }); }
void j(int x) { ({ { x + 5; } }); }
void empty(void) { ({}); ({ ; }); }
void discard(int x) { ({ (void)x; }); }
int nested(int x) { return ({ ({ x + 6; }); }); }
int read(int x) { return ({ x; }); }
""")
        self.extract(self.command("-std=gnu11"))
        exprs = {e: (kind, fn) for e, kind, fn in self.rows("exprs")}
        names = {fn: name for fn, name, *_ in self.rows("functions")}
        text = {e: value for e, value, _ in self.rows("expr_text")}
        values = self.rows("stmt_expr_values")
        self.assertCountEqual(
            [(names[exprs[e][1]], text[value]) for e, value in values],
            [("f", "x + 1"), ("h", "x + 3"), ("nested", "x + 6"),
             ("nested", "({ x + 6; })"), ("read", "x")],
        )
        self.assertTrue(all(exprs[e][0] == "StmtExpr" and value in exprs for e, value in values))

    def test_record_layouts_by_command(self):
        (self.root / "shared.h").write_text("""\
struct S { char flag; int data[LEN]; };
struct Link { struct Link *next; };
struct Forward;
""")
        self.source.write_text('#include "shared.h"\n')
        target = "--target=x86_64-linux-gnu"
        commands = [self.command(target, "-DLEN=1"), self.command(target, "-DLEN=3"),
                    self.command(target, "-DLEN=3", "-fpack-struct=1")]
        for order in [commands, commands[::-1]]:
            with self.subTest(order=order):
                self.extract(*order)
                tags = {d: name for d, _, name, _ in self.rows("tag_decls")}
                members = set(self.membership())
                layouts = {d: (size, align) for d, size, align in self.rows("record_layouts")}
                self.assertEqual(set(layouts), {d for d, name in tags.items() if name != "Forward"})
                args = self.rows("compilation_args")
                lengths = {u: a[-1] for u, _, a in args if a.startswith("-DLEN=")}
                packed = {u for u, _, a in args if a == "-fpack-struct=1"}
                types = dict(self.rows("types"))
                fields = {f: (name, types[t], off) for f, name, t, _, _, off, _ in self.rows("fields")}
                self.assertCountEqual(
                    [(lengths[u], u in packed, *layouts[d], *fields[f][1:])
                     for d, f in self.rows("record_fields") for u in lengths
                     if (u, d) in members and fields[f][0] == "data"],
                    [("1", False, "8", "4", "int[1]", "4"),
                     ("3", False, "16", "4", "int[3]", "4"),
                     ("3", True, "13", "1", "int[3]", "1")],
                )
                self.assertCountEqual(
                    [(u in packed, *layouts[d]) for d in layouts for u in lengths
                     if tags[d] == "Link" and (u, d) in members],
                    [(False, "8", "8"), (False, "8", "8"), (True, "8", "1")],
                )

    def test_equal_record_sizes_with_different_field_types(self):
        (self.root / "shared.h").write_text("struct S { T x; };\n")
        self.source.write_text('#include "shared.h"\n')
        target = "--target=x86_64-linux-gnu"
        self.extract(self.command(target, "-DT=int"), self.command(target, "-DT=float"))
        selected = {u: a.split("=", 1)[1] for u, _, a in self.rows("compilation_args")
                    if a.startswith("-DT=")}
        members = set(self.membership())
        types = dict(self.rows("types"))
        names = {f: types[t] for f, _, t, *_ in self.rows("fields")}
        self.assertCountEqual(
            [(selected[u], names[f]) for d, f in self.rows("record_fields")
             for u in selected if (u, d) in members],
            [("int", "int"), ("float", "float")],
        )
        self.assertCountEqual([(sz, align) for _, sz, align in self.rows("record_layouts")],
                              [("4", "4"), ("4", "4")])

    def test_fields_after_dependent_record(self):
        self.source.write_text("""\
template<class T> struct Box { T value; };
template<int Width> struct Flags { unsigned bits : Width; };
template<class T> struct Derived : T { int extra; };
template<class T> struct Outer { struct Inner; T value; };
template<class T> struct Outer<T>::Inner : Outer<T> { int more; };
template<int N> struct Aligned { char a; alignas(N) int b; };
template<int N> struct alignas(N) Header { char prefix; };
template<class T> struct Fixed { int x; int get() { return x; } };
template<> struct Box<int> { int count; };
struct Next { int n; };
""")
        self.extract(self.command("-x", "c++", "-std=c++11"))
        fields = {f: name for f, name, *_ in self.rows("fields")}
        self.assertCountEqual(fields.values(), ["count", "n", "x"])
        sites = {site for site, field in self.rows("member_decls") if field not in fields}
        names = {name for site, *_, name, _ in self.rows("decl_names") if site in sites}
        self.assertTrue({"value", "bits", "extra", "more", "a", "b", "prefix"} <= names)
        self.assertEqual([(byte, bit) for _, name, _, _, _, byte, bit in self.rows("fields")
                          if name == "x"], [("0", "0")])
        layouts = {d for d, _, _ in self.rows("record_layouts")}
        self.assertEqual(len(layouts), 2)
        self.assertCountEqual(
            [fields[f] for d, f in self.rows("record_fields") if d in layouts],
            ["count", "n"],
        )
        self.assertEqual(self.rows("bit_fields"), [])

    def test_fixed_storage_in_dependent_records(self):
        self.source.write_text("""\
template<class T> struct Node { Node *next; int a; };
template<class T> struct Ref { T *p; int b; };
template<class T> struct Choice { union { int i; float f; }; int c; };
template<class T> struct Pair { T *p[2]; int d; };
template<class T, int N> struct List { T *p[N]; int suffix; };
template<class T> struct Values { T items[2]; int end; };
template<class T> struct Outer { struct Inner { int x; } in; int y; };
template<class T> struct State { enum class E : int { A } e; int n; };
template<class T> struct Callback { void (T::*fn)(); int id; };
template<class T, int N> struct Aligned { typedef T *P __attribute__((aligned(N))); P q[2]; };
template<int N> struct AlignedEnum { enum __attribute__((aligned(N))) E : int { V } e; };
template<class T> struct Forward {
    enum E : int;
    E item;
    enum __attribute__((aligned(sizeof(T)))) E : int { V };
    int after;
};
template<class T> struct Flexible { int length; T *tail[]; };
""")
        self.extract(self.command("-x", "c++", "-std=c++11", "--target=x86_64-linux-gnu"))
        self.assertCountEqual(
            [(name, offset) for _, name, _, _, _, offset, _ in self.rows("fields")],
            [("next", "0"), ("a", "8"), ("p", "0"), ("b", "8"), ("", "0"),
             ("i", "0"), ("f", "0"), ("c", "4"), ("p", "0"), ("d", "16"),
             ("in", "0"), ("x", "0"), ("y", "4"), ("e", "0"), ("n", "4"),
             ("fn", "0"), ("id", "16"), ("length", "0"), ("tail", "8")],
        )
        self.assertEqual(self.rows("record_layouts"), [])

    def test_record_traits(self):
        self.source.write_text("struct S { int n; }; union U { int n; }; struct Forward;\n")
        self.extract(self.command("-std=c11"))
        tags = {d: name for d, _, name, _ in self.rows("tag_decls")}
        self.assertCountEqual(
            [(tags[d], pod, layout) for d, pod, layout in self.rows("record_traits")],
            [("S", "1", "1"), ("U", "1", "1")],
        )
        self.source.write_text("""\
struct Mixed { int x; private: int y; };
struct Managed { ~Managed(); int n; };
template <class T> struct Wrapper { T value; };
""")
        self.extract(self.command("-x", "c++", "-std=c++11"))
        tags = {d: name for d, _, name, _ in self.rows("tag_decls")}
        self.assertCountEqual(
            [(tags[d], pod, layout) for d, pod, layout in self.rows("record_traits")],
            [("Mixed", "0", "0"), ("Managed", "0", "1")],
        )

    def test_record_traits_by_standard(self):
        self.source.write_text("class S { int n; };\n")
        self.extract(*(self.command("-x", "c++", "-std=" + mode) for mode in ["c++98", "c++11"]))
        modes = {u: a for u, _, a in self.rows("compilation_args") if a.startswith("-std=")}
        members = set(self.membership())
        self.assertCountEqual(
            [(modes[u], pod, layout) for d, pod, layout in self.rows("record_traits")
             for u in modes if (u, d) in members],
            [("-std=c++98", "0", "1"), ("-std=c++11", "1", "1")],
        )

    def test_header_entry_order(self):
        (self.root / "a.h").write_text('#pragma once\n#include "b.h"\n')
        (self.root / "b.h").write_text('extern int item;\n')
        (self.root / "forced.h").write_text('extern int forced;\n')
        self.source.write_text('#include "a.h"\n' * 2 + '#include "b.h"\n')
        commands = [self.command(), self.command("-include", "forced.h")]
        for order in [commands, commands[::-1]]:
            self.extract(*order)
            files = dict(self.rows("files"))
            forced = {u for u, _, arg in self.rows("compilation_args") if arg == "-include"}
            self.assertCountEqual(
                [(u in forced, int(i), Path(files[f]).name) for u, i, f in self.rows("header_entries")],
                [(False, 0, "a.h"), (False, 1, "b.h"), (False, 2, "b.h"),
                 (True, 0, "forced.h"), (True, 1, "a.h"), (True, 2, "b.h"), (True, 3, "b.h")],
            )
            self.assertEqual(sum(name == "a.h" for _, name, *_ in self.rows("includes")), 2)

    def test_header_entry_rollback(self):
        (self.root / "a.h").write_text("")
        self.source.write_text('#include "a.h"\n#ifdef FAIL\n#error stop\n#endif\n')
        good, bad = self.command(), self.command("-DFAIL")
        for partial in [False, True]:
            self.extract(good, bad, allow_partial=partial)
            status = {u: ok for u, _, _, ok in self.rows("compilations")}
            files = dict(self.rows("files"))
            self.assertCountEqual(
                [(status[u], i, Path(files[f]).name) for u, i, f in self.rows("header_entries")],
                [("1", "0", "a.h")] + ([("0", "0", "a.h")] if partial else []),
            )

    def test_header_entry_main_file(self):
        self.source.write_text('#ifndef ONCE\n#define ONCE\n#include "unit.c"\n#endif\n')
        self.extract(self.command())
        [(unit, main, _, _)] = self.rows("compilations")
        self.assertEqual(self.rows("header_entries"), [[unit, "0", main]])

    def test_header_entry_project_boundary(self):
        with tempfile.TemporaryDirectory() as external:
            Path(external, "external.h").write_text('#include "local.h"\n')
            (self.root / "local.h").write_text('#define VALUE 5\n')
            self.source.write_text('#include <external.h>\nint n = VALUE;\n')
            self.extract(self.command("-I", external, "-I", str(self.root)))
            files = dict(self.rows("files"))
            self.assertEqual([(i, Path(files[f]).name) for _, i, f in self.rows("header_entries")],
                             [("0", "local.h")])

    def test_command_environment_boundary(self):
        self.source.write_text("int value;\n")
        commands = []
        for launcher in [["icecc"], ["gomacc"], ["custom", "-n", "5"], ["cmake", "-E"]]:
            cmd = self.command()
            cmd["arguments"][:0] = [*launcher, "env", "DUMMY=discard-me"]
            commands.append(cmd)
        self.extract(*commands, self.command("-I", "env", "-D", "VALUE=1"))
        self.assertCountEqual([row[-1] for row in self.rows("compilations")], ["0"] * len(commands) + ["1"])
        for relation in ["compilation_args", "compilation_original_args", "diagnostics"]:
            self.assertNotIn("discard-me", str(self.rows(relation)))
        self.assertIn("VALUE=1", [arg for _, _, arg in self.rows("compilation_args")])

    def test_driver_without_compiler_name(self):
        self.source.write_text("int value;\n")
        for driver in ["ccache", "sccache", "distcc"]:
            for args in [["-c", str(self.source)], [str(self.source), "-c"]]:
                with self.subTest(driver=driver, args=args):
                    cmd = self.command()
                    cmd["arguments"] = [driver, *args]
                    self.extract(cmd)
                    self.assertEqual([row[-1] for row in self.rows("compilations")], ["1"])
                    self.assertEqual(len(self.rows("var_decls")), 1)

    def test_equals_in_response_file_path(self):
        self.source.write_text("int value;\n")
        (self.root / "mode=debug.rsp").write_text("-c unit.c\n")
        cmd = self.command()
        cmd["arguments"] = ["clang", "@mode=debug.rsp"]
        self.extract(cmd)
        self.assertEqual([row[-1] for row in self.rows("compilations")], ["1"])
        self.assertEqual(len(self.rows("var_decls")), 1)

    def test_equals_in_extra_input(self):
        self.source.write_text("int value;\n")
        (self.root / "mode=debug.o").touch()
        cmd = self.command()
        cmd["arguments"] = ["clang", "unit.c", "mode=debug.o", "-o", "app"]
        self.extract(cmd)
        self.assertEqual([row[-1] for row in self.rows("compilations")], ["1"])
        self.assertEqual(len(self.rows("var_decls")), 1)

    def test_command_date(self):
        self.source.write_text("const char *d = __DATE__; const char *t = __TIME__;\n")
        dates = {"0": ("Jan  1 1970", "00:00:00"), "86401": ("Jan  2 1970", "00:00:01")}
        commands = []
        for epoch in dates:
            cmd = self.command()
            cmd["arguments"][:0] = ["env", "SOURCE_DATE_EPOCH=" + epoch]
            commands.append(cmd)
        with patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "1000000000"}):
            self.extract(*commands, self.command())
        values = self.rows("const_values")
        settings = {unit: arg.split("=")[1] for unit, _, arg in self.rows("compilation_args")
                    if arg.startswith("SOURCE_DATE_EPOCH=")}
        self.assertCountEqual(settings.values(), dates.keys())
        self.assertEqual(len(self.rows("compilations")), 3)
        for unit, *_, ok in self.rows("compilations"):
            self.assertEqual(ok, "1")
            ids = {node for cmd, node in self.membership() if cmd == unit}
            expected = dates.get(settings.get(unit), ("Sep  9 2001", "01:46:40"))
            self.assertCountEqual([text for node, text, _ in values if node in ids], expected)

    def test_types_in_shared_header(self):
        self.source.write_text('#include "shared.h"\n')
        (self.root / "shared.h").write_text("""
extern long size;
extern int *p;
extern long *items[2];
long f(long x) { return x; }
""")
        targets = {"--target=i386-linux-gnu": "4", "--target=x86_64-linux-gnu": "8"}
        for order in [list(targets), list(reversed(targets))]:
            self.extract(*(self.command(t) for t in order), self.command(order[0], "-DUNUSED=1"))
            args = [(u, a) for u, _, a in self.rows("compilation_args") if a in targets]
            self.assertEqual(len(args), 3)
            sizes = {t: size for t, _, size, *_ in self.rows("builtin_types")}
            sizes.update({t: size for t, size, _ in self.rows("pointer_sizes")})
            sizes.update({t: size for t, _, size, _ in self.rows("array_sizes")})
            self.assertEqual(len([t for t, name in self.rows("types") if name == "int"]), 1)
            self.assertEqual(len(self.rows("func_decl_returns")), 2)
            for unit, flag in args:
                ids = {node for cmd, node in self.membership() if cmd == unit}
                width = targets[flag]
                for relation in ["func_decl_returns", "param_decl_types", "var_decl_types"]:
                    expected = [width]
                    if relation == "var_decl_types":
                        expected = [width] * 3 + [str(2 * int(width))]
                    self.assertCountEqual([sizes[t] for site, t, _ in self.rows(relation) if site in ids], expected)

    def test_type_properties_per_command(self):
        self.source.write_text("char c; enum E { A } e;\n")
        self.extract(self.command("-fsigned-char", "-fno-short-enums"),
                     self.command("-funsigned-char", "-fshort-enums"))
        options = [(unit, arg) for unit, _, arg in self.rows("compilation_args")
                   if arg in ["-fsigned-char", "-funsigned-char"]]
        self.assertCountEqual([flag for _, flag in options], ["-fsigned-char", "-funsigned-char"])
        for unit, arg in options:
            ids = {node for cmd, node in self.membership() if cmd == unit}
            types = {t for d, t, _ in self.rows("var_decl_types") if d in ids}
            signed = arg == "-fsigned-char"
            self.assertEqual([sign for t, _, _, sign, _ in self.rows("builtin_types") if t in types],
                             ["Signed" if signed else "Unsigned"])
            self.assertEqual([size for t, size, _ in self.rows("user_type_sizes") if t in types],
                             ["4" if signed else "1"])

    def test_equal_pointer_sizes_with_different_targets(self):
        self.source.write_text("extern long *p; extern long &r; extern int *q; extern long (*f)(long);\n")
        self.extract(*(self.command("-x", "c++", "--target=" + target)
                       for target in ["x86_64-linux-gnu", "x86_64-pc-windows-msvc"]))
        names = dict(self.rows("types"))
        widths = {t: int(size) for t, _, size, *_ in self.rows("builtin_types")}
        sizes = {t: int(size) for t, size, _ in self.rows("pointer_sizes")}
        self.assertEqual(len([t for t, name in names.items() if name == "int *"]), 1)
        for name in ["long *", "long &"]:
            parts = [(t, part) for t, _, part in self.rows("derived_types") if names[t] == name]
            self.assertCountEqual([(sizes[t], widths[part]) for t, part in parts], [(8, 4), (8, 8)])
        self.assertEqual(len(self.rows("func_ret_types")), 2)

    def test_same_header_with_different_search_paths(self):
        self.source.write_text("#include <entry.h>\n")
        folder = self.root / "inc"
        folder.mkdir()
        (folder / "entry.h").write_text("extern int x;\n")
        self.extract(self.command("-Iinc"), self.command("-I", str(folder)))
        self.assertEqual(len(self.rows("compilations")), 2)
        self.assertEqual(len(self.rows("var_decls")), 1)

    def test_conditional_type_positions(self):
        for start, end in [("extern", "x;"), ("int f(void) { return sizeof(", "); }")]:
            self.source.write_text(f"{start}\n#if X\n int\n#else\n int\n#endif\n {end}\n")
            self.extract(self.command("-DX=1"), self.command("-DX=0"), self.command("-DX=1", "-DOTHER"))
            uses = {node for node, *_ in self.rows("type_uses")}
            lines = {node: line for node, _, line, *_ in self.rows("locations") if node in uses}
            flags = {unit: flag for unit, _, flag in self.rows("compilation_args") if flag.startswith("-DX=")}
            self.assertEqual(len(flags), 3)
            for unit, flag in flags.items():
                self.assertEqual([lines[node] for cmd, node in self.membership()
                                  if cmd == unit and lines.get(node) in {"3", "5"}],
                                 ["3" if flag == "-DX=1" else "5"])

    def test_function_name_ranges(self):
        code = "struct S { S(int); ~S(); operator bool(); }; S operator+(S, S);"
        self.source.write_text(code + "\n")
        self.extract(self.command("-x", "c++"))
        decls = {d for d, *_ in self.rows("func_decls")}
        spans = [(name, code[int(begin) - 1:int(end)]) for d, _, _, begin, _, end, name, _
                 in self.rows("decl_names") if d in decls]
        self.assertCountEqual(spans, [(name, name) for name in ["S", "~S", "operator bool", "operator+"]])

    def test_destructor_macro(self):
        code = "struct S { DTOR(S, ~)(); };"
        self.source.write_text("#define DTOR(name, mark) mark name\n" + code + "\n")
        self.extract(self.command("-x", "c++"))
        spans = [(code[int(first) - 1:int(last)], macro) for _, _, _, first, _, last, name, macro
                 in self.rows("decl_names") if name == "~S"]
        self.assertEqual(spans, [("DTOR(S, ~)", "1")])

    def test_lambda_name_arrays(self):
        self.source.write_text("""void f() {
  (void)__func__;
  auto a = [n = __func__] {
    (void)__func__;
    auto inner = [] { (void)__func__; };
    (void)__func__;
  };
  auto b = [] { (void)__func__; };
  (void)__func__;
}
""")
        self.extract(self.command("-x", "c++", "-std=c++14"))
        names = {f: name for f, name, *_ in self.rows("functions")}
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        arrays = {lines[node]: (array, owner) for node, array, _, _, owner in self.rows("predefined_names")}
        self.assertEqual(set(arrays), {2, 3, 4, 5, 6, 8, 9})
        self.assertEqual(arrays[2], arrays[3])
        self.assertEqual(arrays[2], arrays[9])
        self.assertEqual(arrays[4], arrays[6])
        self.assertEqual(names[arrays[2][1]], "f")
        for line in (4, 5, 8):
            self.assertEqual(names[arrays[line][1]], "operator()")
        self.assertEqual(len({a for a, _ in arrays.values()}), 4)
        self.assertEqual(len({f for _, f in arrays.values()}), 4)

    def test_command_include_environment(self):
        for number, name in enumerate(["first", "second", "inherited"], 1):
            folder = self.root / name
            folder.mkdir()
            (folder / "chosen.h").write_text(f"#define VALUE {number}\n")
        self.source.write_text("#include <chosen.h>\n_Static_assert(VALUE == EXPECTED, \"path\");\n")

        def command(number, *prefix):
            cmd = self.command(f"-DEXPECTED={number}")
            cmd["arguments"][:0] = prefix
            return cmd

        commands = [command(1, "/usr/bin/env", "C_INCLUDE_PATH=first", "UNRELATED=discard-me"),
                    command(2, "env", "-i", "CPATH=first", "CPATH=second"),
                    command(3), command(2, "env", "-u", "C_INCLUDE_PATH", "CPATH=second"),
                    command(2, "env", "-uC_INCLUDE_PATH", "CPATH=second", "ccache"),
                    command(1, "env", "CPATH=second", "env", "CPATH=first", "NESTED=discard-me")]
        with patch.dict(os.environ, {"C_INCLUDE_PATH": str(self.root / "inherited"), "CPATH": ""}):
            for order in [commands, commands[::-1]]:
                self.extract(*order)
                self.assertCountEqual([ok for *_, ok in self.rows("compilations")], ["1"] * len(commands))
                for relation in ["compilation_args", "compilation_original_args"]:
                    args = [arg for _, _, arg in self.rows(relation)]
                    self.assertIn("C_INCLUDE_PATH=first", args)
                    self.assertIn("UNRELATED=<omitted>", args)
                    self.assertIn("NESTED=<omitted>", args)
                    self.assertFalse(any("discard-me" in arg for arg in args))
                self.assertNotIn("discard-me", str(self.rows("diagnostics")))
                self.assertFalse(any(row[2] == "error" for row in self.rows("diagnostics")))

    def test_failed_command_include_environment(self):
        (self.root / "chosen.h").write_text("int ok;\n")
        self.source.write_text("#include <chosen.h>\n")
        missing = self.command()
        missing["arguments"][:0] = ["env", "-i"]
        invalid = self.command()
        invalid["arguments"][:0] = ["env", "-S", "clang"]
        with patch.dict(os.environ, {"CPATH": str(self.root)}):
            self.extract(missing, invalid, self.command())
        self.assertCountEqual([ok for *_, ok in self.rows("compilations")], ["0", "0", "1"])
        self.assertEqual([name for _, name, *_ in self.rows("variables")], ["ok"])

    def test_command_cl_header_paths(self):
        (self.root / "local").mkdir()
        (self.root / "local" / "chosen.h").write_text("int selected;\n")
        self.source.write_text("#include <chosen.h>\n")
        for variable in ["INCLUDE", "EXTERNAL_INCLUDE"]:
            with self.subTest(variable=variable):
                cmd = self.command()
                cmd["arguments"] = ["env", "-i", variable + "=local", "clang-cl", "/c", str(self.source)]
                self.extract(cmd)
                self.assertEqual([ok for *_, ok in self.rows("compilations")], ["1"])
                self.assertIn("selected", [name for _, name, *_ in self.rows("variables")])

    def test_command_sdk_header(self):
        sdk = self.root / "sdk"
        folder = sdk / "usr" / "include"
        folder.mkdir(parents=True)
        (folder / "chosen.h").write_text("int from_sdk;\n")
        self.source.write_text("#include <chosen.h>\n")
        cmd = self.command("--target=arm64-apple-macos13")
        cmd["arguments"][:0] = ["env", "-i", "SDKROOT=" + str(sdk)]
        self.extract(cmd)
        self.assertEqual([ok for *_, ok in self.rows("compilations")], ["1"])
        self.assertIn("from_sdk", [name for _, name, *_ in self.rows("variables")])

    def test_offset_fields(self):
        self.source.write_text("""\
struct Cell { int id; };
struct Table { union { struct Cell rows[4]; }; };
int offset = __builtin_offsetof(struct Table, rows[2].id);
int lookup(struct Cell *p) {
    return __builtin_offsetof(struct Table, rows[p->id].id);
}
""")
        self.extract()
        fields = {node: name for node, name, *_ in self.rows("fields")}
        locations = {node: (int(line), int(col)) for node, _, line, col, *_ in self.rows("locations")}
        offsets = {e for e, kind, _ in self.rows("exprs") if kind == "OffsetOfExpr"}
        refs = self.rows("offset_fields")
        self.assertEqual({e for e, *_ in refs}, offsets)
        source = self.source.read_text().splitlines()
        self.assertCountEqual([(locations[site][0], pos, fields[field], locations[site][1])
                               for e, pos, field, site in refs],
                              [(line, str(pos), name, source[line - 1].rindex(name) + 1)
                               for line in (3, 5) for pos, name in enumerate(("rows", "id"))])
        # Only the index expression evaluates a member access.
        self.assertEqual([fields[field] for _, field, _ in self.rows("member_refs")], ["id"])

    def test_offset_steps(self):
        self.source.write_text("""\
struct Row { int id[3]; };
struct Table { union { struct Row rows[3][4]; }; };
int offset(int i, int j) { return __builtin_offsetof(struct Table, rows[i][2].id[j]); }
int repeated(int i) { return __builtin_offsetof(struct Table, rows[i][i].id[1]); }
int nested(int *p) { return __builtin_offsetof(struct Table, rows[p[0]][2].id[0]); }
""")
        self.extract()
        names = {node: name for node, name, *_ in self.rows("fields")}
        sites = {(e, s): names[f] for e, _, f, s in self.rows("offset_fields")}
        children = {(e, node) for e, node, *_ in self.rows("expr_child")}
        text = {node: value for node, value, _ in self.rows("expr_text")}
        paths = {}
        for expr, pos, kind, node in self.rows("offset_steps"):
            if kind == "Field":
                value = sites[expr, node]
            else:
                self.assertEqual(kind, "Index")
                self.assertIn((expr, node), children)
                value = text[node]
            paths.setdefault(expr, []).append((int(pos), value, node))
        for steps in paths.values():
            self.assertEqual([p for p, *_ in sorted(steps)], list(range(5)))
            self.assertEqual(len({node for _, _, node in steps}), 5)
        self.assertCountEqual([[v for _, v, _ in sorted(steps)] for steps in paths.values()],
                              [["rows", "i", "2", "id", "j"],
                               ["rows", "i", "i", "id", "1"],
                               ["rows", "p[0]", "2", "id", "0"]])

    def test_offset_step_in_template(self):
        self.source = self.root / "unit.cpp"
        self.source.write_text("template<class T> int h() { return __builtin_offsetof(T, a[2].b); }\n")
        self.extract()
        # The type of `a` depends on `T`. The index still follows `a`.
        self.assertEqual([(pos, kind) for _, pos, kind, _ in self.rows("offset_steps")], [("1", "Index")])

    def test_offset_field_arguments(self):
        self.source.write_text("""\
struct Row { int id; };
struct Table { struct Row rows[3]; };
#define OFFSET(t, m) __builtin_offsetof(t, m)
#define INDIRECT(m) OFFSET(struct Table, m)
int offset = INDIRECT(rows[2].id);
#define FIXED(t) __builtin_offsetof(t, rows[0].id)
int fixed = FIXED(struct Table);
#define KEY id
int key = INDIRECT(rows[1].KEY);
int lookup(struct Row *p) { return INDIRECT(rows[p->id].id); }
#define DOUBLE(m) (INDIRECT(m) + INDIRECT(m))
int twice = DOUBLE(rows[0].id);
""")
        self.extract()
        source = self.source.read_text().splitlines()

        def ranges(name):
            return {node: source[int(line) - 1][int(col) - 1:int(end)]
                    for node, _, line, col, _, end in self.rows(name)}

        names = {node: name for node, name, *_ in self.rows("fields")}
        full = ranges("locations")
        written = ranges("macro_arg_locations")
        sites = self.rows("offset_fields")
        self.assertEqual(len({site for _, _, _, site in sites}), 12)
        self.assertCountEqual(
            [(full[site], names[field], written.get(site)) for _, _, field, site in sites],
            [(call, field, token)
             for call, first, last in [
                 ("INDIRECT(rows[2].id)", "rows", "id"),
                 ("FIXED(struct Table)", None, None),
                 ("INDIRECT(rows[1].KEY)", "rows", "KEY"),
                 ("INDIRECT(rows[p->id].id)", "rows", "id"),
                 ("DOUBLE(rows[0].id)", "rows", "id"),
                 ("DOUBLE(rows[0].id)", "rows", "id"),
             ] for field, token in [("rows", first), ("id", last)]],
        )
        # The name after the closing bracket identifies the field in the path.
        # The first `id` belongs to the expression that computes the index.
        for _, _, field, site in sites:
            if "p->id" in full[site] and names[field] == "id":
                column = next(c for node, _, _, c, *_ in self.rows("macro_arg_locations") if node == site)
                line = next(text for text in source if "p->id" in text)
                self.assertEqual(int(column), line.rindex("id") + 1)

    def test_offset_field_designators(self):
        self.source.write_text("""\
struct Inner { int a, x; };
struct Outer { struct Inner; };
struct Desc { int offset; };
struct Desc d = { .offset = __builtin_offsetof(struct Outer, x) };
struct Desc table[2] = { [1].offset = __builtin_offsetof(struct Inner, x) };
""")
        self.extract(self.command("-fms-extensions"))
        fields = {node: name for node, name, *_ in self.rows("fields")}
        sites = self.rows("offset_fields")
        self.assertCountEqual([(pos, fields[f]) for _, pos, f, _ in sites], [("0", "x")] * 2)
        self.assertEqual(len({expr for expr, *_ in sites}), 2)

    def test_offset_field_identity(self):
        self.source.write_text("""\
struct Pair { union { int left; int right; }; };
int offset = __builtin_offsetof(struct Pair, SIDE);
""")
        self.extract(self.command("-DSIDE=left"), self.command("-DSIDE=right"))
        fields = {node: name for node, name, *_ in self.rows("fields")}
        members = set(self.membership())
        refs = self.rows("offset_fields")
        self.assertCountEqual([fields[field] for _, _, field, _ in refs], ["left", "right"])
        for expr, _, _, site in refs:
            self.assertEqual({u for u, n in members if n == expr}, {u for u, n in members if n == site})

    def test_parameter_sites(self):
        self.load_fixture("parameter_sites")
        self.extract()
        rows = self.rows("param_decls")
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        sites = {site: fn for site, fn, _ in self.rows("func_decls")}
        params = {(fn, i): p for p, _, fn, i in self.rows("func_params")}
        self.assertEqual(len({s for s, *_ in rows}), 6)
        self.assertCountEqual([(lines[s], int(i), name) for s, _, i, _, name in rows],
                              [(3, 0, ""), (3, 1, "right"), (4, 0, "left"),
                               (4, 1, ""), (5, 0, "x"), (5, 1, "y")])
        for site, decl, index, param, _ in rows:
            self.assertEqual(lines[site], lines[decl])
            self.assertEqual(param, params[sites[decl], index])
        self.assertEqual(len({param for _, _, _, param, _ in rows}), 2)

    def test_parameter_identity_across_files(self):
        self.load_fixture("parameter_identity")
        definition = self.command()
        self.source = self.root / "client.c"
        self.extract(definition, self.command())
        functions = {f: name for f, name, *_ in self.rows("functions")}
        params = self.rows("func_params")
        combined = [(p, i) for p, _, f, i in params if functions[f] == "combine"]
        self.assertCountEqual([i for _, i in combined], ["0", "1"])
        names = {name: p for _, _, _, p, name in self.rows("param_decls")}
        self.assertEqual(names[""], names["left"])
        self.assertEqual(names["second"], names["right"])
        self.assertNotEqual(names["left"], names["right"])
        self.assertEqual(len({p for p, _, f, _ in params if functions[f] == "local"}), 2)
        refs = {p for _, p, _ in self.rows("decl_refs_var")}
        self.assertTrue({names["left"], names["right"]} <= refs)

    def test_parameter_identity_with_matching_basenames(self):
        self.load_fixture("parameter_identity")
        sources = []
        (self.root / "shared.h").write_text("static int local(int proto);\n")
        # Identical bytes put the local variable at the same offset in both files.
        for folder in ("left", "right"):
            target = self.root / folder / "same.c"
            target.parent.mkdir()
            target.write_text('#include "../shared.h"\n' + self.source.read_text())
            sources.append(target)
        self.relic("create-db", *sources, "--lang", "cpp", "--project-root", self.root,
                   "-o", self.db)
        owners = {f for f, name, *_ in self.rows("functions") if name == "local"}
        self.assertEqual(len(owners), 2)
        params = {p for p, _, f, _ in self.rows("func_params") if f in owners}
        self.assertEqual(len(params), 2)
        prototypes = {site: f for site, f, definition in self.rows("func_decls")
                      if f in owners and definition == "0"}
        self.assertCountEqual(prototypes.values(), owners)
        self.assertEqual({p for _, decl, _, p, _ in self.rows("param_decls")
                          if decl in prototypes}, params)
        locals_ = {v for v, name, _, _, f in self.rows("variables") if name == "copy" and f in owners}
        self.assertEqual(len(locals_), 2)

    def test_lambda_parameters_are_distinct(self):
        self.source = self.root / "unit.cpp"
        self.source.write_text("""\
inline void run() {
    auto first = [](int x) { return x; };
    auto second = [](int y) { return y; };
}
""")
        self.extract(self.command())
        params = {name: v for v, name, kind, *_ in self.rows("variables") if kind == "Parameter"}
        self.assertNotEqual(params["x"], params["y"])
        self.assertCountEqual([v for _, v, _ in self.rows("decl_refs_var")], params.values())

    def test_parameter_identity_cpp_qualifiers(self):
        self.source = self.root / "unit.cpp"
        self.source.write_text("void f(const int x); void f(int y) {}")
        other = self.root / "other.cpp"
        other.write_text("void f(int z);")
        self.relic("create-db", self.source, other, "--lang", "cpp", "--project-root", self.root,
                   "-o", self.db)
        self.assertEqual(len({p for p, *_ in self.rows("func_params")}), 1)

    def test_written_parameter_sites(self):
        self.source.write_text("""\
typedef void Callback(int a);
Callback run;
int g(int x);
int g();
void f(int n, int a[*][n]);
int old(n) int n; { return n; }
""")
        self.extract(self.command("-std=c17"))
        rows = self.rows("param_decls")
        self.assertCountEqual([name for *_, name in rows], ["x", "n", "a", "n"])
        (site,), = [(s,) for s, _, _, _, name in rows if name == "a"]
        self.assertCountEqual([(i, k) for s, i, _, _, k in self.rows("array_dimensions") if s == site],
                              [("0", "star"), ("1", "variable")])

    def test_parameter_name_variants(self):
        self.source.write_text("void f(int NAME);")
        self.extract(self.command("-DNAME=one"), self.command("-DNAME=two"))
        members = set(self.membership())
        self.assertCountEqual([(arg, name) for unit, _, arg in self.rows("compilation_args")
                               for site, _, _, _, name in self.rows("param_decls")
                               if arg.startswith("-DNAME=") and (unit, site) in members],
                              [("-DNAME=one", "one"), ("-DNAME=two", "two")])

    def test_statement_declarations(self):
        self.load_fixture("statement_declarations")
        self.extract()
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        sites = self.rows("decl_stmt_decls")
        self.assertCountEqual([(lines[s], int(i), lines[d]) for s, i, d in sites],
                              [(5, 0, 5), (6, 0, 6), (7, 0, 7), (7, 1, 7),
                               (8, 0, 8), (9, 0, 9), (10, 0, 10)])
        self.assertEqual(len({d for _, _, d in sites}), 7)
        variables = {d: v for d, v, _ in self.rows("var_decls")}
        self.assertEqual(len({variables[d] for _, _, d in sites if lines[d] in (5, 6, 8)}), 1)
        self.assertCountEqual([(s, i, variables[d]) for s, i, d in sites if d in variables],
                              [(s, i, v) for s, i, v, _ in self.rows("decl_stmt_vars")])
        self.assertEqual({d for _, _, d in sites if lines[d] == 9}, set(dict(self.rows("typedef_decls"))))
        self.assertTrue(any(lines[d] == 10 for d, _, _ in self.rows("func_decls")))

    def test_statement_tag_index(self):
        self.source.write_text("void f(void) { struct S { int x; } a, b; _Static_assert(1, \"ok\"); }")
        self.extract()
        variables = {d for d, *_ in self.rows("var_decls")}
        sites = self.rows("decl_stmt_decls")
        self.assertCountEqual([i for _, i, d in sites if d in variables], ["1", "2"])
        tags = {d for d, *_ in self.rows("tag_decls")}
        assertions = {d for d, *_ in self.rows("static_asserts")}
        self.assertCountEqual([i for _, i, d in sites if d not in variables], ["0", "0"])
        self.assertEqual({d for _, _, d in sites if d not in variables}, tags | assertions)
        tag_stmt, = [s for s, _, d in sites if d in tags]
        self.assertEqual({s for s, _, d in sites if d in variables}, {tag_stmt})

    def test_statement_tag_sites(self):
        self.source.write_text("""\
void f(void) {
    struct S;
    struct S { int n; };
    typedef enum { READY } State;
    union { int n; } u;
    struct S s;
}
""")
        self.extract()
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        tags = {d: name for d, _, name, _ in self.rows("tag_decls")}
        sites = self.rows("decl_stmt_decls")
        self.assertCountEqual([(lines[s], i, tags[d], lines[d]) for s, i, d in sites if d in tags],
                              [(2, "0", "S", 2), (3, "0", "S", 3), (4, "0", "", 4), (5, "0", "", 5)])
        self.assertCountEqual([(lines[s], i) for s, i, d in sites if d not in tags],
                              [(4, "1"), (5, "1"), (6, "0")])

    def test_function_typedefs(self):
        self.load_fixture("function_typedefs")
        self.extract()
        names = {f: name for f, name, *_ in self.rows("functions")}
        funcs = {d: (names[f], kind) for d, f, kind in self.rows("func_decls")}
        aliases = {a: name for a, name, *_ in self.rows("typedefs")}
        self.assertCountEqual([(*funcs[d], aliases[a]) for d, a in self.rows("func_decl_typedefs")],
                              [("run", "0", "Handler"), ("first", "0", "Callback"),
                               ("second", "0", "Callback"), ("wrapped", "0", "Handler"),
                               ("flush", "0", "Callback"), ("stop", "0", "Task"),
                               ("finish", "0", "Task")])

    def test_function_typedef_variants(self):
        self.source.write_text("""\
typedef int First(int);
typedef int Second(int);
SELECT run __attribute__((noreturn));
__typeof__(run) other;
""")
        self.extract(self.command("-DSELECT=First"), self.command("-DSELECT=Second"))
        names = {a: name for a, name, *_ in self.rows("typedefs")}
        members = set(self.membership())
        self.assertCountEqual([(arg, names[alias]) for site, alias in self.rows("func_decl_typedefs")
                               for unit, _, arg in self.rows("compilation_args")
                               if arg.startswith("-DSELECT") and (unit, site) in members],
                              [("-DSELECT=First", "First"), ("-DSELECT=Second", "Second")])

    def test_attributed_function_typedefs(self):
        self.source.write_text("""\
typedef void Task(int);
Task stop __attribute__((noreturn));
typedef void Task(int);
Task (finish) __attribute__((noreturn));
Task tick __attribute__((nonblocking));
typedef void Legacy();
void halt(int);
Legacy halt __attribute__((noreturn));
__typeof__(Task) again;
typedef int Count;
Count size(int) __attribute__((noreturn));
""")
        self.extract()
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        aliases = {a: lines[d] for d, a in self.rows("typedef_decls")}
        self.assertCountEqual([(lines[d], aliases[a]) for d, a in self.rows("func_decl_typedefs")],
                              [(2, 1), (4, 3), (5, 3), (8, 6)])

    def test_expression_reuse(self):
        self.load_fixture("expression_reuse")
        self.extract()
        names = {f: name for f, name, *_ in self.rows("functions")}
        exprs = {e: (kind, names[f]) for e, kind, f in self.rows("exprs")}
        pairs = self.rows("expr_reuse")
        self.assertCountEqual([exprs[source] for _, source in pairs], [
            ("CallExpr", "first"), ("CallExpr", "nested"), ("CallExpr", "nested"),
            ("ImplicitCastExpr", "converted"), ("ImplicitCastExpr", "pointer"),
            ("ImplicitCastExpr", "promoted"), ("ParenExpr", "parens"), ("ParenExpr", "sum")])
        self.assertCountEqual([names[caller] for _, caller, *_ in self.rows("calls")],
                              ["first", "nested", "nested", "ordinary", "ordinary",
                               "promoted", "parens", "sum"])
        edges = {(p, i): c for p, c, i, _ in self.rows("expr_child")}
        for use, source in pairs:
            self.assertEqual(exprs[use], ("OpaqueValueExpr", exprs[source][1]))
            (op,) = [p for (p, i), c in edges.items() if i == "0" and c == source
                     and exprs[p][0] == "BinaryConditionalOperator"]
            self.assertEqual(edges[op, "1"], use)
            self.assertNotIn((use, "0"), edges)
            arm = edges[op, "2"]
            self.assertEqual(arm if arm == use else edges[arm, "0"], use)

    def test_macro_bindings(self):
        self.load_fixture("macro_bindings")
        self.extract()
        names = {u: n for u, n, _, k in self.rows("macro_uses") if k == "expansion"}
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        generated = dict(self.rows("macro_generated_by"))
        adds = [(lines[e], generated.get(e)) for e, k, _ in self.rows("exprs") if k == "Add"]
        self.assertCountEqual([(line, names.get(u)) for line, u in adds],
                              [(6, "PAIR"), (7, "TWICE"), (8, None)] +
                              [(line, "INC") for line in (6, 7, 8) for _ in range(2)])
        self.assertEqual(len({u for _, u in adds if u}), 8)
        parents = dict(self.rows("macro_parents"))
        for line, u in adds:
            if names.get(u) == "INC" and line != 8:
                self.assertEqual(names[parents[u]], "PAIR" if line == 6 else "TWICE")

    def test_macro_bindings_by_command(self):
        self.source.write_text("""\
#define ONE 1
#define OTHER 1
#define ID(x) x
int v = ID(SELECT);
""")
        self.extract(self.command("-DSELECT=ONE"), self.command("-DSELECT=OTHER"))
        members = set(self.membership())
        names = {u: name for u, name, _, _ in self.rows("macro_uses")}
        generated = dict(self.rows("macro_generated_by"))
        for unit, _, flag in self.rows("compilation_args"):
            if flag.startswith("-DSELECT="):
                (e,) = [node for node, k, _ in self.rows("exprs")
                        if k == "IntegerLiteral" and (unit, node) in members]
                self.assertEqual(names[generated[e]], flag.split("=")[1])
                self.assertIn((unit, generated[e]), members)

    def test_macro_operator_bindings(self):
        self.source.write_text("""\
#define FLAG 1
#define PICK(c) c ? 2 : 3
#define BUF storage
#define AT(b,i) b[i]
#define FN test
#define CALL(f) f()
int test(void);
int storage[1];
int f(void) { return PICK(FLAG) + AT(BUF, 0) + CALL(FN); }
#define ID(x) x
#define WRAP(x) x
int v = WRAP(ID(1 + 2));
#define CAT(a,b) a##b
int w = ID(CAT(1,2));
#define FORWARD(x) ID(x)
int z = FORWARD(2 + 3);
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        exprs = {e: k for e, k, _ in self.rows("exprs")}
        pairs = [(exprs[e], names[u]) for e, u in self.rows("macro_generated_by") if e in exprs]
        self.assertIn(("ConditionalOperator", "PICK"), pairs)
        self.assertIn(("CallExpr", "CALL"), pairs)
        self.assertIn(("ArraySubscriptExpr", "AT"), pairs)
        self.assertIn(("IntegerLiteral", "CAT"), pairs)
        self.assertEqual([name for k, name in pairs if k == "Add"], ["ID", "ID"])

    def test_generated_conversion_and_member(self):
        self.source.write_text("""\
#define ONE 1
#define ADD(a,b) a + b
long v = ADD(ONE, 2);
#define NAME field
#define GET(p,f) p->f
struct S { int field; };
int read(struct S *p) {return GET(p, NAME);}
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        generated = dict(self.rows("macro_generated_by"))
        self.assertCountEqual([(kind, names[generated[e]]) for e, kind, f in self.rows("exprs")
                               if kind == "MemberExpr" or (kind == "ImplicitCastExpr" and f == "0")],
                              [("MemberExpr", "GET"), ("ImplicitCastExpr", "ADD")])

    def test_macro_effects(self):
        self.load_fixture("macro_effects")
        self.extract()
        query = self.root / "effects.dl"
        output = self.relic("query", query, "--db", self.db, "--format", "json")
        self.assertCountEqual([(r["var"], r["name"], r["uses"]) for r in json.loads(output)["result"]],
                              [("add", "LIMIT", 1), ("both", "LIMIT", 2),
                               ("nested", "COUNT", 1), ("nested", "LIMIT", 1),
                               ("op", "PLUS", 1), ("size", "WORD", 1),
                               ("cast", "WORD", 1), ("inside", "LIMIT", 1),
                               ("cast_sum", "WORD", 1), ("size_sum", "WORD", 1)])

    def test_macro_paste_inputs(self):
        self.load_fixture("macro_effects")
        self.source.write_text("""\
#define N 7
#define M 4
#define VAL_7 3
#define VAL_N 4
#define JOIN(x, y) x##y
#define CAT(x, y) JOIN(x, y)
#define BOTH(x, y) 1##x + 2##y
#define PAIR(x, y) BOTH(x, y)
int expanded = 1 + CAT(VAL_, N);
int direct = JOIN(VAL_, N);
int paired = PAIR(N, M);
int nested = CAT(3, CAT(N, M));
typedef int T7;
int width = sizeof(CAT(T, N));
""")
        self.extract()
        output = self.relic("query", self.root / "effects.dl", "--db", self.db, "--format", "json")
        uses = {(r["var"], r["name"]) for r in json.loads(output)["result"]}
        self.assertEqual({name for var, name in uses if var == "expanded"}, {"N", "CAT", "JOIN", "VAL_7"})
        self.assertEqual({name for var, name in uses if var == "direct"}, {"JOIN", "VAL_N"})
        self.assertIn(("width", "N"), uses)
        self.assertIn(("nested", "M"), uses)
        self.assertIn(("nested", "N"), uses)

        # The two pastes in `PAIR(N, M)` produce `17` and `24`. Only the
        # first number depends on `N`. Only the second depends on `M`.
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        values = {e: v for e, v, _ in self.rows("const_values")}
        links = {(values.get(e), names[u]) for e, u in self.rows("expr_macro_tokens")
                 if values.get(e) in ("17", "24") and names[u] in ("N", "M")}
        self.assertEqual(links, {("17", "N"), ("24", "M")})

    def test_stringified_macro_arguments(self):
        self.load_fixture("macro_effects")
        self.source.write_text("""\
#define STR(x) #x
#define TEXT(x) STR(x)
#define N 7
#define M 4
#define FIRST(x, y) #x
#define SELECT(x, y) FIRST(x, y)
#define OPTIONAL(x, ...) #__VA_OPT__(x)
const char *expanded = TEXT(1 + N + 2);
const char *direct = STR(1 + N + 2);
const char *adjacent = "[" TEXT(N) "]";
const char *twice = TEXT(N + N);
const char *selected = SELECT(N, M);
const char *nested = TEXT(TEXT(N));
const char *present = OPTIONAL(1 + N + 2, yes);
const char *absent = OPTIONAL(1 + N + 2);
#define QUESTION ?
#define COLON :
int condition = 1 QUESTION 2 COLON 3;
""")
        self.extract(self.command("-std=c23"))
        output = self.relic("query", self.root / "effects.dl", "--db", self.db, "--format", "json")
        uses = {(r["var"], r["name"]): r["uses"] for r in json.loads(output)["result"]}
        # `STR(N)` copies the letter `N`. Only `TEXT(N)` expands it to `7`.
        self.assertEqual({v: n for (v, name), n in uses.items() if name == "N"},
                         {"expanded": 1, "adjacent": 1, "twice": 2, "selected": 1, "nested": 1, "present": 1})
        self.assertNotIn(("selected", "M"), uses)
        self.assertIn(("direct", "STR"), uses)
        self.assertEqual(uses["nested", "STR"], 2)
        self.assertEqual({name for v, name in uses if v == "condition"}, {"QUESTION", "COLON"})

    def test_pasted_operators_and_optional_arguments(self):
        self.load_fixture("macro_effects")
        self.source.write_text("""\
#define JOIN(a, b) a##b
#define CAT(a, b) JOIN(a, b)
#define LT <
#define GT >
int shift = 1 CAT(LT, LT) 2;
struct S { int field; };
int read(struct S *p) { return p CAT(-, GT) field; }
#define N 7
#define LEFT(x, ...) __VA_OPT__(__VA_ARGS__)##x
#define RIGHT(x, ...) x##__VA_OPT__(__VA_ARGS__)
int left = LEFT(1, N);
int right = RIGHT(2, N);
int omitted = RIGHT(3);
#define WIDE(x) L ## #x
#define TEXT(x) WIDE(x)
int width = sizeof(TEXT(1 + N + 2));
#define OPTIONAL(x, ...) L ## #__VA_OPT__(x)
int optional = sizeof(OPTIONAL(1 + N + 2, yes));
""")
        self.extract(self.command("-std=c23"))
        output = self.relic("query", self.root / "effects.dl", "--db", self.db, "--format", "json")
        uses = {(r["var"], r["name"]): r["uses"] for r in json.loads(output)["result"]}
        self.assertEqual(uses["shift", "LT"], 2)
        self.assertEqual(uses["shift", "JOIN"], 1)
        self.assertEqual({v for v, n in uses if n == "N"}, {"left", "right", "width", "optional"})
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        members = {e for e, k, _ in self.rows("exprs") if k == "MemberExpr"}
        self.assertIn("GT", {names[u] for e, u in self.rows("expr_macro_tokens") if e in members})

    def test_macro_effects_do_not_reach_siblings(self):
        self.source.write_text("#define LIMIT 8\nint a = (1 + 2) * (3 + LIMIT);\n")
        self.extract()
        query = self.root / "affected.dl"
        query.write_text("""\
#include "schema/cpp.dl"
.decl result(text:symbol)
.output result
result(t) :- macro_affected(e, _), expr_text(e, t, _).
""")
        output = self.relic("query", query, "--db", self.db, "--format", "json")
        self.assertCountEqual([row["text"] for row in json.loads(output)["result"]],
                              ["LIMIT", "3 + LIMIT", "(3 + LIMIT)", "(1 + 2) * (3 + LIMIT)"])

    def test_macro_effects_inside_types(self):
        self.load_fixture("macro_effects")
        self.source.write_text("""\
#define N 8
#define Q const
#define WORD int
int a = sizeof(int[N]);
int b = (Q int)3;
int c = (WORD){3};
int d = __builtin_types_compatible_p(WORD, int);
int e = _Generic(1, WORD: 1, default: 0);
int f = sizeof(int (*)(WORD));
int unaffected = sizeof(int);
""")
        self.extract()
        output = self.relic("query", self.root / "effects.dl", "--db", self.db, "--format", "json")
        self.assertCountEqual([(r["var"], r["name"]) for r in json.loads(output)["result"]],
                              [("a", "N"), ("b", "Q"), ("c", "WORD"), ("d", "WORD"),
                               ("e", "WORD"), ("f", "WORD")])

    def test_macro_effects_in_block_and_vector(self):
        self.source.write_text("""\
#define LIMIT 8
int f(void) { return 1 + (int)({ int x = LIMIT; x; }); }
typedef int I4 __attribute__((vector_size(16)));
typedef float F4 __attribute__((vector_size(16)));
#define VEC F4
F4 g(I4 v) { return __builtin_convertvector(v, VEC); }
int h(void) { return sizeof(({ int x = LIMIT; x; })); }
""")
        self.extract()
        query = self.root / "affected.dl"
        query.write_text("""\
#include "schema/cpp.dl"
.decl result(kind:symbol, name:symbol)
.output result
result(k, name) :- macro_affected(e, u), exprs(e, k, _), macro_uses(u, name, _, _).
""")
        output = self.relic("query", query, "--db", self.db, "--format", "json")
        self.assertCountEqual([(r["kind"], r["name"]) for r in json.loads(output)["result"]],
                              [(k, "LIMIT") for k in ("IntegerLiteral", "ImplicitCastExpr", "CStyleCastExpr",
                                                      "Add", "StmtExpr", "ParenExpr", "UnaryExprOrTypeTraitExpr")]
                              + [("ConvertVectorExpr", "VEC")])

    def test_interior_macro_dependencies(self):
        self.source.write_text("""\
#define SEP ,
#define EMPTY
#define N 1
#define PLUS +
int f(int, int);
int g(void) { return f(N SEP 2 EMPTY + 3); }
int h(void) { return f(1, 2 PLUS 3); }
int plain(void) { return f(1, 2); }
""")
        self.extract()
        names = {u: n for u, n, _, k in self.rows("macro_uses") if k == "expansion"}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        calls = {owners[f]: e for e, f, *_ in self.rows("calls")}
        deps = self.rows("macro_dependencies")
        self.assertEqual(len(deps), len({(n, u) for n, u, _ in deps}))
        links = {(n, names[u], k) for n, u, k in deps}
        self.assertFalse(any(n == calls["plain"] for n, _, _ in links))
        self.assertIn((calls["h"], "PLUS", "Partial"), links)
        self.assertNotIn(calls["g"], dict(self.rows("macro_generated_by")))
        self.assertNotIn(calls["g"], dict(self.rows("expr_macro_tokens")))
        expected = {calls["g"]}
        expected.update(s for s, _, f in self.rows("stmts") if owners[f] == "g")
        expected.update(d for d, f, _ in self.rows("func_decls") if owners[f] == "g")
        self.assertEqual({n for n, name, _ in links if name == "SEP"}, expected)
        for node in expected:
            self.assertIn((node, "SEP", "Partial"), links)
            self.assertIn((node, "N", "Partial"), links)
            self.assertIn((node, "EMPTY", "Invocation"), links)
        addition, = [e for e, kind, f in self.rows("exprs") if kind == "Add" and owners[f] == "h"]
        self.assertIn((addition, "PLUS", "Partial"), links)
        self.assertEqual(names[dict(self.rows("macro_generated_by"))[addition]], "PLUS")
        values = {e: k for e, k, f in self.rows("exprs") if owners[f] == "g"}
        self.assertCountEqual([(values[e], name, kind) for e, name, kind in links
                               if e in values and e != calls["g"]],
                              [("IntegerLiteral", "N", "Full"), ("Add", "EMPTY", "Invocation")])

    def test_reordered_calls_keep_their_own_separators(self):
        self.source.write_text("""\
#define SEP ,
#define CALL(a, b) f(a SEP b)
#define REVERSE(a, b) ((b) - (a))
#define BOTH REVERSE(CALL(1, 2), CALL(3, 4))
int f(int, int);
int same(void) { return BOTH; }
int different(void) { return REVERSE(f(1 SEP 2), f(3, 4)); }
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        parents = dict(self.rows("macro_parents"))
        owners = {f: n for f, n, *_ in self.rows("functions")}
        deps = self.rows("macro_dependencies")
        generated = dict(self.rows("macro_generated_by"))
        values = {e: v for e, v, _ in self.rows("const_values")}
        first = {c: values[e] for c, p, e, _ in self.rows("call_args") if p == "0"}
        seps = set()
        for call, owner, *_ in self.rows("calls"):
            links = [(u, k) for n, u, k in deps if n == call]
            self.assertIn(("REVERSE", "Full"), [(names[u], k) for u, k in links])
            separators = [u for u, k in links if names[u] == "SEP" and k == "Partial"]
            if owners[owner] == "same":
                sep, = separators
                seps.add(sep)
                self.assertEqual(parents[sep], generated[call])
                self.assertIn((generated[call], "Full"), links)
                self.assertIn(("BOTH", "Full"), [(names[u], k) for u, k in links])
            else:
                self.assertEqual(len(separators), int(first[call] == "1"))
        self.assertEqual(len(seps), 2)

    def test_forwarded_and_pasted_macro_dependencies(self):
        self.source.write_text("""\
#define N 7
#define ID(x) x
#define SEND(x) ID(x)
#define JOIN(a, b) a##b
#define CAT(a, b) JOIN(a, b)
int a = SEND(N);
int b = CAT(1, N);
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        values = {e: v for e, v, _ in self.rows("const_values")}
        literals = {e for e, kind, _ in self.rows("exprs") if kind == "IntegerLiteral"}
        self.assertCountEqual([(values[e], names[u], k) for e, u, k in self.rows("macro_dependencies")
                               if e in literals],
                              [("7", "SEND", "Full"), ("7", "N", "Full"), ("7", "ID", "Full"),
                               ("17", "JOIN", "Full"), ("17", "CAT", "Full"), ("17", "N", "Partial")])

    def test_macro_argument_gaps(self):
        self.source.write_text("""\
#define EMPTY
#define ID(x) x
#define CALL(a, b) f(b, a)
#define UNUSED(x) 1
#define N 1
#define DUP(x) x + x
int f(int, int);
int one(void) { return ID(1 EMPTY + 2); }
int two(void) { return CALL(1 EMPTY + 2, 3 + 4); }
int three(void) { return UNUSED(EMPTY); }
int four(void) { return DUP(N); }
int five(void) {
#if N
  return 1;
#endif
}
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        nodes = {n: (owners[f], k) for n, k, f in self.rows("exprs") + self.rows("stmts")}
        links = [(n, names[u], k) for n, u, k in self.rows("macro_dependencies") if n in nodes]
        self.assertCountEqual([(nodes[n], k) for n, name, k in links if name == "EMPTY"],
                              [((f, node), "Invocation") for f in ("one", "two")
                               for node in ("CompoundStmt", "ReturnStmt", "Add")]
                              + [(("two", "CallExpr"), "Invocation")])
        values = {e: v for e, v, _ in self.rows("const_values")}
        self.assertEqual({values[n] for n, name, _ in links if name == "EMPTY" and nodes[n][1] == "Add"},
                         {"3"})
        self.assertFalse(any(nodes[n][0] == "five" for n, _, _ in links))
        self.assertCountEqual([(name, k) for n, name, k in links if nodes[n] == ("four", "Add")],
                              [("N", "Partial"), ("DUP", "Full")])

    def test_empty_macros_at_argument_boundaries(self):
        self.source.write_text("""\
#define EMPTY
#define CALL(x) foo(x)
#define ID(x) x
#define INVOKE(x) f(1 x, 2)
#define PAIR(x) (foo(3) + foo(x))
int foo(int);
int f(int, int);
int after(void) { return CALL(1 EMPTY); }
int before(void) { return CALL(EMPTY 2); }
int nested(void) { return ID(CALL(1 EMPTY)); }
int entire(void) { return INVOKE(EMPTY); }
int sibling(void) { return PAIR(4 EMPTY); }
""")
        self.extract()
        empty = {u for u, name, *_ in self.rows("macro_uses") if name == "EMPTY"}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        nodes = {n: (owners[f], k) for n, k, f in self.rows("exprs") + self.rows("stmts")}
        links = [(n, k) for n, u, k in self.rows("macro_dependencies") if n in nodes and u in empty]
        self.assertCountEqual([(nodes[n], k) for n, k in links],
                              [((f, node), "Invocation") for f in ("after", "before", "nested", "entire", "sibling")
                               for node in ("CompoundStmt", "ReturnStmt", "CallExpr")]
                              + [(("sibling", k), "Invocation") for k in ("Add", "ParenExpr")])
        values = {e: v for e, v, _ in self.rows("const_values")}
        self.assertEqual([values[e] for c, _, e, _ in self.rows("call_args")
                          if nodes[c][0] == "sibling" and (c, "Invocation") in links], ["4"])

    def test_forwarded_empty_macro_arguments(self):
        self.source.write_text("""\
#define EMPTY
#define INNER(x) f(1 x, 2)
#define FWD(x) INNER(x)
#define ID(x) x
#define CALL(x) g(x)
#define PASS(x) CALL(x)
#define DROP(x) g(4)
int f(int, int);
int g(int);
int forward(void) { return FWD(EMPTY); }
int collapse(void) { return INNER(ID(EMPTY)); }
int outside(void) { return ID(INNER(EMPTY)); }
int trailing(void) { return PASS(1 EMPTY); }
int leading(void) { return PASS(EMPTY 2); }
int inside(void) { return CALL(ID(1 EMPTY)); }
int unused(void) { return DROP(EMPTY); }
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        nodes = {n: (owners[f], k) for n, k, f in self.rows("exprs") + self.rows("stmts")}
        links = [(nodes[n], names[u], k) for n, u, k in self.rows("macro_dependencies") if n in nodes]
        self.assertCountEqual([(node, k) for node, name, k in links if name == "EMPTY"],
                              [((f, node), "Invocation")
                               for f in ("forward", "collapse", "outside", "trailing", "leading", "inside")
                               for node in ("CompoundStmt", "ReturnStmt", "CallExpr")])
        self.assertCountEqual([(node, k) for (f, node), name, k in links if f == "collapse" and name == "ID"],
                              [(node, "Invocation") for node in ("CompoundStmt", "ReturnStmt", "CallExpr")])

    def test_nested_empty_macro_arguments(self):
        self.source.write_text("""\
#define NIL
#define MIX NIL 1
#define M2 MIX
#define POST 1 NIL
#define ARG(x) NIL x
#define APPLY(x) f(x) + g(2)
#define TWICE(x) f(x) + g(x)
#define BOTH(x,y) f(x) + g(y)
#define SWAP(x,y) f(y) + g(x)
#define INNER() APPLY(MIX)
int f(int), g(int);
int simple(void) { return APPLY(MIX); }
int before(void) { return APPLY(NIL 1); }
int plain(void) { return f(MIX) + g(2); }
int nested(void) { return APPLY(M2); }
int trailing(void) { return APPLY(POST); }
int leading(void) { return APPLY(ARG(1)); }
int twice(void) { return TWICE(M2); }
int right(void) { return BOTH(2, POST); }
int left(void) { return BOTH(ARG(1), 2); }
int reversed(void) { return SWAP(MIX, 2); }
int inner(void) { return INNER(); }
""")
        self.extract()
        empty = {u for u, name, *_ in self.rows("macro_uses") if name == "NIL"}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        nodes = {n: (owners[f], k) for n, k, f in self.rows("exprs") + self.rows("stmts")}
        nodes.update({n: (owners[f], owners[callee]) for n, f, callee, _ in self.rows("calls")})
        nodes.update({n: (name, "decl") for n, *_, name, _ in self.rows("decl_names")})
        left = ("simple", "before", "plain", "nested", "trailing", "leading", "left", "inner")
        right = ("right", "reversed")
        self.assertCountEqual([(nodes[n], k) for n, u, k in self.rows("macro_dependencies")
                               if u in empty and n in nodes],
                              [((f, node), "Invocation") for f in left + right + ("twice",)
                               for node in ("decl", "CompoundStmt", "ReturnStmt", "Add")]
                              + [((f, "f"), "Invocation") for f in left + ("twice",)]
                              + [((f, "g"), "Invocation") for f in right + ("twice",)])

    def test_empty_arguments_in_nested_receivers(self):
        self.source.write_text("""\
#define ID(x) x
#define EMPTY
int one(int);
int pragma_arg(void) { return ID(_Pragma("GCC diagnostic push") one(1 EMPTY)); }
_Pragma("GCC diagnostic pop")
#define CALL(y) f(1 y, 2)
#define FWD(x) ID(CALL(x))
int f(int, int);
int forwarded(void) { return FWD(EMPTY); }
int control(void) { return CALL(EMPTY); }
#define EARLY(x) ID(LATE(x))
#define LATE(y) f(1 y, 2)
int reversed(void) { return EARLY(EMPTY); }
#define AGAIN(x) ID(FWD(x))
int extra(void) { return AGAIN(EMPTY); }
""")
        self.extract()
        empty = {u for u, name, *_ in self.rows("macro_uses") if name == "EMPTY"}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        nodes = {n: (owners[f], k) for n, k, f in self.rows("exprs") + self.rows("stmts")}
        self.assertCountEqual([(nodes[n], k) for n, u, k in self.rows("macro_dependencies")
                               if u in empty and n in nodes],
                              [((f, node), "Invocation") for f in
                               ("pragma_arg", "control", "forwarded", "reversed", "extra")
                               for node in ("CompoundStmt", "ReturnStmt", "CallExpr")])

    def test_empty_macro_positions_in_generated_statements(self):
        self.source.write_text("""\
#define EMPTY
#define ID(x) x
#define WRAP 0 + ID(1 EMPTY)
#define PAIR(a, b) a; return b
int f(int);
int wrapped(void) { return WRAP; }
int direct(void) { return 0 + ID(1 EMPTY); }
int split(void) { PAIR(f(1 EMPTY), 2) + 3; }
""")
        self.extract()
        empty = {u for u, name, *_ in self.rows("macro_uses") if name == "EMPTY"}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        nodes = {n: (owners[f], k) for n, k, f in self.rows("exprs") + self.rows("stmts")}
        self.assertCountEqual([(nodes[n], k) for n, u, k in self.rows("macro_dependencies")
                               if n in nodes and u in empty],
                              [((f, node), "Invocation") for f in ("wrapped", "direct")
                               for node in ("CompoundStmt", "ReturnStmt", "Add")]
                              + [(("split", node), "Invocation") for node in ("CompoundStmt", "CallExpr")])

    def test_empty_macros_before_a_semicolon_or_parameter_delimiter(self):
        self.source.write_text("""\
#define EMPTY
#define PASS(x) x
#define RET return
#define SEMI ;
int named(int a EMPTY, int b EMPTY);
int unnamed(int EMPTY, int EMPTY);
void first(void) { return PASS(EMPTY); }
void second(void) { RET EMPTY; }
void third(void) { return SEMI }
""")
        self.extract()
        uses = {u: name for u, name, *_ in self.rows("macro_uses")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        deps = self.rows("macro_dependencies")
        returns = {n: owners[f] for n, k, f in self.rows("stmts") if k == "ReturnStmt"}
        self.assertCountEqual([(returns[n], uses[u], k) for n, u, k in deps if n in returns],
                              [("first", "PASS", "Invocation"), ("first", "EMPTY", "Invocation"),
                               ("second", "RET", "Full"), ("second", "EMPTY", "Invocation")])
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        params = {n: (decls[d], i) for n, d, i, *_ in self.rows("param_decls")}
        locations = {n: (int(line), int(col)) for n, _, line, col, *_ in self.rows("locations")}
        self.assertCountEqual([(params[n], uses[u], k, locations[u]) for n, u, k in deps if n in params],
                              [(("named", "0"), "EMPTY", "Invocation", (5, 17)),
                               (("named", "1"), "EMPTY", "Invocation", (5, 30)),
                               (("unnamed", "0"), "EMPTY", "Invocation", (6, 17)),
                               (("unnamed", "1"), "EMPTY", "Invocation", (6, 28))])

    def test_empty_macros_before_generated_delimiters(self):
        self.source.write_text("""\
#define E
#define RET(x) return x;
#define DECL(x, y) int x y;
#define PARAM(x, y) int x(int a y, int b y)
#define PAIR(x) int c x, d;
#define RETURN(x) return x
#define VARIABLE(x, y) int x y
DECL(value, E)
VARIABLE(other, E);
PARAM(p, E);
PAIR(E)
int left E, right;
void generated(void) { RET(E) }
void caller(void) { RETURN(E); }
int trailing(void) { return 1 E; }
void conditional(int x) { if (x) return E; }
""")
        self.extract()
        empty = {u for u, name, *_ in self.rows("macro_uses") if name == "E"}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        nodes = {n: (owners[f], k) for n, k, f in self.rows("exprs") + self.rows("stmts")}
        links = [(n, k) for n, u, k in self.rows("macro_dependencies") if u in empty]
        self.assertCountEqual([(decls[n], k) for n, k in links if n in decls],
                              [(name, "Invocation") for name in ("value", "other", "p", "a", "b", "c", "left",
                                                                  "generated", "caller", "trailing", "conditional")])
        self.assertCountEqual([(nodes[n], k) for n, k in links if n in nodes],
                              [((f, node), "Invocation") for f in ("generated", "caller", "trailing", "conditional")
                               for node in ("CompoundStmt", "ReturnStmt")]
                              + [(("conditional", "IfStmt"), "Invocation")])

    def test_empty_macro_on_either_side_of_a_generated_delimiter(self):
        self.source.write_text("""\
#define E
#define COMMA(x) x ,
#define NEXT(x) , x
int a COMMA(E) b;
int c E, d;
int x NEXT(E) y;
int q, E r;
#define DEF(attr,name) attr int name
#define AFTER(x) ; x
#define BEFORE(x) x ;
DEF(E,value) = 3;
DEF(E,plain);
DEF(E,func(void)) { return 0; }
void after(void) { int n AFTER(E) }
void before(void) { int m BEFORE(E) }
#define WRAP(x) x
void wrapped(void) {
    int first WRAP(AFTER(E))
    int last WRAP(BEFORE(E))
}
void direct(void) {
    int left; E
    int right E;
}
""")
        self.extract()
        empty = {u for u, name, *_ in self.rows("macro_uses") if name == "E"}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        stmts = {n: (owners[f], k) for n, k, f in self.rows("stmts")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        links = [(n, lines[u], k) for n, u, k in self.rows("macro_dependencies") if u in empty]
        self.assertCountEqual([(decls[n], line, k) for n, line, k in links if n in decls],
                              [(name, line, "Invocation") for name, line in
                               [("a", 4), ("c", 5), ("y", 6), ("r", 7), ("after", 14), ("before", 15), ("m", 15),
                                ("wrapped", 18), ("wrapped", 19), ("last", 19),
                                ("direct", 22), ("direct", 23), ("right", 23)]])
        self.assertCountEqual([(stmts[n], line, k) for n, line, k in links if n in stmts],
                              [(("after", "CompoundStmt"), 14, "Invocation"),
                               (("before", "CompoundStmt"), 15, "Invocation"),
                               (("before", "DeclStmt"), 15, "Invocation")]
                              + [((f, kind), line, "Invocation") for f, start in [("wrapped", 18), ("direct", 22)]
                                 for kind, line in [("CompoundStmt", start), ("CompoundStmt", start + 1),
                                                    ("DeclStmt", start + 1)]])

    def test_empty_macro_on_either_side_of_a_declaration(self):
        self.source.write_text("""\
#define API
API int prefix(void);
int suffix(void) API;
int before;
API
int after;
#define EXPORTED extern
EXPORTED int visible(void);
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        self.assertCountEqual([lines[u] for u, name in names.items() if name == "API"], [2, 3, 5])
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        self.assertCountEqual([(decls[n], names[u], lines[u], k) for n, u, k in self.rows("macro_dependencies")
                               if n in decls],
                              [("suffix", "API", 3, "Invocation"), ("visible", "EXPORTED", 8, "Partial")])

    def test_macro_name_and_argument_sources(self):
        self.source.write_text("""\
#define ADD(a, b) a + b
#define ALIAS ADD
#define SECOND ALIAS
#define OUT(a,b) ALIAS(a,b)
#define WHOLE ALIAS(1,2)
#define OPEN ADD(1,
#define CALL(m,a,b) m(a,b)
#define WRAP(x,y) ADD(x,y)
int a = ALIAS(1,2);
int b = SECOND(1,2);
int c = OUT(1,2);
int d = WHOLE;
int e = OPEN 2);
int f = CALL(ALIAS,1,2);
int g = WRAP(1,2);
int h = ADD(1,2);
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        children = {n: int(pos) for _, n, pos, _ in self.rows("expr_child")}
        deps = self.rows("macro_dependencies")
        wrappers = {11: "OUT", 12: "WHOLE", 14: "CALL", 15: "WRAP"}
        self.assertCountEqual([lines[n] for n, kind, _ in self.rows("exprs") if kind == "Add"], range(9, 17))
        for n, kind, _ in self.rows("exprs"):
            line = lines[n]
            expected = [("ADD", "Full")]
            if line in wrappers:
                expected.append((wrappers[line], "Full"))
            if kind == "Add" and line <= 14:
                expected.append(("OPEN" if line == 13 else "ALIAS", "Partial"))
                if line == 10:
                    expected.append(("SECOND", "Partial"))
            if line == 13 and children.get(n) == 0:
                expected.append(("OPEN", "Full"))
            self.assertCountEqual([(names[u], role) for node, u, role in deps if node == n], expected, (line, kind))

    def test_pragma_macro_name_inputs(self):
        self.source.write_text("""\
#define ANN(x) annotate(x)
#define NAME ANN
#define TEXT "tag"
#define APPLY(x) _Pragma(x)
#define ALIAS APPLY
#define ADD(a,b) a + b
#define SUM ADD
#define Q(x) _Pragma(#x)
#define P(x) Q(x)
#pragma clang attribute push(__attribute__((NAME(TEXT))), apply_to=function)
int declared(void);
#pragma clang attribute pop
__attribute__((NAME(TEXT))) int direct(void);
ALIAS("clang attribute push(__attribute__((noinline)), apply_to=function)")
int wrapped(void);
_Pragma("clang attribute pop")
void f(void) {
    P(omp parallel num_threads(SUM(2,3)))
    {}
    #pragma omp parallel num_threads(SUM(2,3))
    {}
}
""")
        self.extract(self.command("-fopenmp"))
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        attrs = {a: (owners[f], kind) for a, f, kind, _ in self.rows("attributes")}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([(attrs[n], names[u], role) for n, u, role in deps if n in attrs],
                              [((f, "annotate"), name, role) for f in ("declared", "direct")
                               for name, role in [("ANN", "Full"), ("NAME", "Partial"), ("TEXT", "Partial")]]
                              + [(("wrapped", "noinline"), "APPLY", "Full"),
                                 (("wrapped", "noinline"), "ALIAS", "Partial")])
        exprs = {n: kind for n, kind, _ in self.rows("exprs")}
        tokens = self.rows("expr_macro_tokens")
        self.assertCountEqual([(lines[n], k) for n, k in exprs.items()],
                              [(line, k) for line in (18, 20) for k in ("Add", "IntegerLiteral", "IntegerLiteral")])
        for n, kind in exprs.items():
            quoted = lines[n] == 18
            expected = [("P", "Full"), ("Q", "Full"), ("ADD", "Partial")] if quoted else [("ADD", "Full")]
            if kind == "Add":
                expected.append(("SUM", "Partial"))
            self.assertCountEqual([(names[u], role) for node, u, role in deps if node == n], expected)
            if quoted:
                self.assertCountEqual([names[u] for node, u in tokens if node == n], [name for name, _ in expected])

    def test_pragma_quoted_token_positions(self):
        self.source.write_text("""\
#define NIL
#define LEFT 2
#define RIGHT 2
#define FIRST "x\\\\y"
#define SECOND "x\\\\y"
#define Q(x) _Pragma(#x)
#define P(x) Q(x)
#define STRING(x) #x
#define APPLY(x) _Pragma(STRING(x))
#define PAIR(x,y) P(clang attribute push(__attribute__((annotate(y),section(x))), apply_to=function))
void f(void) {
    P(omp parallel num_threads(LEFT NIL + 2) if(RIGHT))
    {}
    #pragma omp parallel num_threads(LEFT NIL + 2) if(RIGHT)
    {}
    APPLY(omp parallel num_threads(LEFT NIL + 2) if(RIGHT))
    {}
    APPLY(clang attribute push(__attribute__((annotate(NIL FIRST),section(SECOND))), apply_to=function))
    extern int nested(void);
    _Pragma("clang attribute pop")
}
PAIR(SECOND NIL,FIRST)
int reversed(void);
_Pragma("clang attribute pop")
#define GAP(x) P(clang attribute push(__attribute__((annotate(x FIRST),section(SECOND))), apply_to=function))
GAP(NIL)
int leading(void);
_Pragma("clang attribute pop")
""")
        self.extract(self.command("-fopenmp"))
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        attrs = {a: (owners[f], kind) for a, f, kind, _ in self.rows("attributes")}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([(attrs[n], names[u], role) for n, u, role in deps if n in attrs],
                              [((f, kind), name, "Full") for f, wrappers in
                               [("nested", ("APPLY", "STRING")), ("reversed", ("PAIR", "P", "Q")),
                                ("leading", ("GAP", "P", "Q"))]
                               for kind in ("annotate", "section") for name in wrappers]
                              + [((f, kind), name, "Partial") for f in ("nested", "reversed", "leading")
                                 for kind, name in [("annotate", "FIRST"), ("section", "SECOND")]]
                              + [(("nested", "annotate"), "NIL", "Invocation"),
                                 (("leading", "annotate"), "NIL", "Invocation"),
                                 (("reversed", "section"), "NIL", "Invocation")])
        blocks = {n for n, kind, _ in self.rows("stmts") if kind == "CompoundStmt"}
        decls = {n for n, *_, name, _ in self.rows("decl_names") if name == "f"}
        self.assertFalse(any(n in blocks or n in decls for n, _, _ in deps))
        exprs = {n: kind for n, kind, _ in self.rows("exprs")}
        children = {child: int(pos) for parent, child, pos, _ in self.rows("expr_child") if exprs.get(parent) == "Add"}
        tokens = self.rows("expr_macro_tokens")
        wrappers = {12: ("P", "Q"), 16: ("APPLY", "STRING")}
        self.assertCountEqual([(lines[n], k) for n, k in exprs.items()],
                              [(line, k) for line in (12, 14, 16) for k in ["Add"] + ["IntegerLiteral"] * 3])
        for n, kind in exprs.items():
            quoted = lines[n] in wrappers
            expected = [(name, "Full") for name in wrappers.get(lines[n], ())]
            if kind == "Add":
                expected += [("LEFT", "Partial"), ("NIL", "Invocation")]
            elif children.get(n) != 1:
                expected.append(("LEFT" if n in children else "RIGHT", "Partial" if quoted else "Full"))
            self.assertCountEqual([(names[u], role) for node, u, role in deps if node == n], expected)
            self.assertCountEqual([names[u] for node, u in tokens if node == n],
                                  [name for name, role in expected if role != "Invocation"])
        self.assertEqual(len(deps), len({(n, u) for n, u, _ in deps}))

    def test_pragma_loop_macro_dependencies(self):
        self.source.write_text("""\
#define LOOP _Pragma("clang loop unroll_count(4)")
#define DISABLE _Pragma("clang loop vectorize(disable)")
#define COUNT 4
#define TEXT "clang loop unroll_count(4)"
#define BODY p[i] = i
#define BOTH LOOP for (int i = 0; i < 10; ++i) BODY
void f(int *p) {
    LOOP
    for (int i = 0; i < 10; ++i) p[i] = 0;
    _Pragma(TEXT)
    for (int i = 0; i < 10; ++i) p[i] = 1;
    DISABLE
    #pragma clang loop unroll_count(COUNT)
    for (int i = 0; i < 10; ++i) BODY;
    BOTH;
    for (int i = 0; i < 10; ++i) p[i] = 3;
}
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        nodes = {n: (kind, lines[n]) for n, kind, _ in self.rows("stmts")}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([line for kind, line in nodes.values() if kind == "ForStmt"], [9, 11, 14, 15, 16])
        self.assertCountEqual([(nodes[n], names[u], role) for n, u, role in deps
                               if n in nodes and nodes[n][0] in ("AttributedStmt", "ForStmt")],
                              [(("AttributedStmt", line), name, "Partial") for line, name in
                               [(8, "LOOP"), (10, "TEXT"), (12, "DISABLE"), (12, "COUNT"), (12, "BODY"),
                                (15, "LOOP"), (15, "BODY")]]
                              + [((kind, 15), "BOTH", "Full") for kind in ("AttributedStmt", "ForStmt")]
                              + [(("ForStmt", line), "BODY", "Partial") for line in (14, 15)])
        self.assertTrue(all(nodes.get(n, ("",))[0] == "AttributedStmt" for n, u, _ in deps
                            if names[u] in ("LOOP", "TEXT", "DISABLE", "COUNT")))
        self.assertEqual(len(deps), len({(n, u) for n, u, _ in deps}))

    def test_pragma_clause_macro_dependencies(self):
        self.source.write_text("""\
#define NIL
#define EMPTY NIL
#define ID(x) x
#define NUM 4
#define OMP _Pragma("omp parallel num_threads(2 + 3)")
#define OMP_TEXT "omp parallel num_threads(2 + 3)"
#define APPLY(x) _Pragma(x)
void f(void) {
    #pragma omp parallel num_threads(2 EMPTY + 3)
    {}
    #pragma omp parallel num_threads(ID(2 EMPTY + NUM))
    {}
    #pragma omp parallel num_threads(NUM + 3)
    {}
    #pragma omp parallel num_threads(3)
    {}
    OMP
    {}
    _Pragma(OMP_TEXT)
    {}
    APPLY(EMPTY OMP_TEXT)
    {}
}
void plain(void) { int z = 2 EMPTY + 3; }
""")
        self.extract(self.command("-fopenmp"))
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        nodes = {n: kind for n, kind, _ in self.rows("stmts") + self.rows("exprs")}
        deps = self.rows("macro_dependencies")
        directive = "OMPParallelDirective"
        expected = [(line, kind, name, "Invocation") for line in (9, 11)
                    for kind in (directive, "Add") for name in ("EMPTY", "NIL")]
        expected += [(21, directive, name, "Invocation") for name in ("EMPTY", "NIL")]
        expected += [(11, directive, "ID", "Partial"), (11, "Add", "ID", "Full")]
        expected += [(line, kind, "NUM", "Partial") for line in (11, 13) for kind in (directive, "Add")]
        expected += [(line, kind, name, "Partial" if kind == directive and name == "OMP_TEXT" else "Full")
                     for line, name in [(17, "OMP"), (19, "OMP_TEXT"), (21, "APPLY"), (21, "OMP_TEXT")]
                     for kind in (directive, "Add")]
        expected += [(24, "Add", name, "Invocation") for name in ("EMPTY", "NIL")]
        self.assertCountEqual([(lines[n], nodes[n], names[u], role) for n, u, role in deps
                               if nodes.get(n) in ("Add", directive)], expected)
        literals = [(11, "NUM"), (13, "NUM")] + [
            (11, "ID"), (17, "OMP"), (19, "OMP_TEXT"), (21, "APPLY"), (21, "OMP_TEXT")
        ] * 2
        self.assertCountEqual([(lines[n], names[u], role) for n, u, role in deps if nodes.get(n) == "IntegerLiteral"],
                              [(line, name, "Full") for line, name in literals])
        self.assertTrue(all(nodes.get(n) in (directive, "Add", "IntegerLiteral") or lines[u] == 24
                            for n, u, _ in deps))
        self.assertEqual(len(deps), len({(n, u) for n, u, _ in deps}))

    def test_pragma_openmp_statement_body(self):
        self.source.write_text("""\
#define N 1
#define T 2
#define FORK _Pragma("omp parallel num_threads(T)")
void g(int);
void f(int x) {
    if (x)
        #pragma omp parallel num_threads(T + 3)
        { g(N); }
    while (x)
        #pragma omp parallel
        { g(N); }
    label:
        if (x) FORK { g(N); }
    #pragma omp taskwait
    if (x) { g(N); }
}
""")
        self.extract(self.command("-fopenmp"))
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        nodes = {n: kind for n, kind, _ in self.rows("stmts")}
        deps = self.rows("macro_dependencies")
        directive = "OMPParallelDirective"
        standalone = "OMPTaskwaitDirective"
        self.assertIn(standalone, nodes.values())
        self.assertCountEqual([(lines[n], nodes[n], names[u], lines[u], role) for n, u, role in deps
                               if nodes.get(n) in ("IfStmt", "WhileStmt", "LabelStmt", directive, standalone)],
                              [(6, "IfStmt", "N", 8, "Partial"), (7, directive, "T", 7, "Partial"),
                               (9, "WhileStmt", "N", 11, "Partial"), (12, "LabelStmt", "N", 13, "Partial"),
                               (13, "IfStmt", "N", 13, "Partial"), (13, directive, "FORK", 13, "Full"),
                               (13, directive, "T", 13, "Partial"), (15, "IfStmt", "N", 15, "Partial")])
        self.assertTrue(all(names[u] == "N" for n, u, _ in deps if nodes.get(n) == "CompoundStmt"))

    def test_pragma_macro_reuse_key(self):
        self.source.write_text('#include "directives.h"\n')
        (self.root / "directives.h").write_text("""\
#ifdef ALT
#define COUNT 4
#define EMPTY
#else
#define COUNT 4
#define EMPTY
#endif
inline void loop(int *p) {
    #pragma clang loop unroll_count(COUNT)
    for (int i = 0; i < 10; ++i) p[i] = i;
}
inline void parallel(void) {
    #pragma omp parallel num_threads(2 EMPTY + 3)
    {}
}
""")
        self.extract(self.command("-fopenmp", "-DALT"), self.command("-fopenmp", "-UALT"),
                     self.command("-fopenmp", "-DALT", "-w"))
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        definitions = {u: lines[d] for u, name, d, _ in self.rows("macro_uses") if name in ("COUNT", "EMPTY")}
        nodes = {n: kind for n, kind, _ in self.rows("stmts") + self.rows("exprs")}
        self.assertCountEqual([k for k in nodes.values() if k in ("AttributedStmt", "OMPParallelDirective", "Add")],
                              ["AttributedStmt", "OMPParallelDirective", "Add"] * 2)
        members = set(self.membership())
        deps = self.rows("macro_dependencies")
        for unit, _, flag in self.rows("compilation_args"):
            if flag in ("-DALT", "-UALT"):
                line = 2 if flag == "-DALT" else 5
                self.assertCountEqual([(nodes[n], definitions[u], role) for n, u, role in deps
                                       if u in definitions and (unit, n) in members],
                                      [("AttributedStmt", line, "Partial"),
                                       ("OMPParallelDirective", line + 1, "Invocation"), ("Add", line + 1, "Invocation")])

    def test_pragma_attribute_has_its_own_range(self):
        self.source.write_text("""\
#define N 4
#pragma clang attribute push(\\
    __attribute__((annotate("x"))), apply_to=function)
int unrelated[N];
int f(void) { return 0; }
int g(void) { return N; }
#pragma clang attribute pop
#define ATTR __attribute__((annotate("y")))
ATTR int direct(void);
#define PUSH _Pragma("clang attribute push(__attribute__((noinline)), apply_to=function)")
PUSH
int other[N];
int h(void) { return 0; }
_Pragma("clang attribute pop")
""")
        self.extract()
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        uses = {u: name for u, name, *_ in self.rows("macro_uses")}
        self.assertCountEqual([(decls[n], uses[u], lines[u], k) for n, u, k in self.rows("macro_dependencies")
                               if n in decls],
                              [("unrelated", "N", 4, "Partial"), ("g", "N", 6, "Partial"),
                               ("direct", "ATTR", 9, "Partial"), ("other", "N", 12, "Partial")])
        owners = {f: n for f, n, *_ in self.rows("functions")}
        self.assertCountEqual([(owners[f], name, lines[a]) for a, f, name, _ in self.rows("attributes")
                               if name in ("annotate", "noinline")],
                              [("f", "annotate", 3), ("g", "annotate", 3), ("direct", "annotate", 9),
                               ("h", "noinline", 11)])

    def test_pragma_attribute_macro_sources(self):
        self.source.write_text("""\
#define TEXT "tag"
#define MARK annotate(TEXT)
#define KIND annotate
#define PUSH _Pragma("clang attribute push(__attribute__((noinline)), apply_to=function)")
#pragma clang attribute push(__attribute__((MARK)), apply_to=function)
int f(void);
int g(void);
#pragma clang attribute pop
__attribute__((MARK)) int direct(void);
#pragma clang attribute push(__attribute__((KIND(TEXT))), apply_to=function)
int by_name(void);
#pragma clang attribute pop
#pragma clang attribute push(__attribute__((annotate(TEXT))), apply_to=function)
int by_arg(void);
#pragma clang attribute pop
PUSH
int v[4];
int h(void);
_Pragma("clang attribute pop")
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        attrs = {a: owners[f] for a, f, *_ in self.rows("attributes")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([(attrs[n], names[u], lines[u], k) for n, u, k in deps if n in attrs],
                              [("f", "MARK", 5, "Full"), ("f", "TEXT", 5, "Partial"),
                               ("g", "MARK", 5, "Full"), ("g", "TEXT", 5, "Partial"),
                               ("direct", "MARK", 9, "Full"), ("direct", "TEXT", 9, "Partial"),
                               ("by_name", "KIND", 10, "Partial"), ("by_name", "TEXT", 10, "Partial"),
                               ("by_arg", "TEXT", 13, "Partial"), ("h", "PUSH", 16, "Full")])
        self.assertCountEqual([(decls[n], names[u], lines[u], k) for n, u, k in deps if n in decls],
                              [("direct", "MARK", 9, "Partial"), ("direct", "TEXT", 9, "Partial")])

    def test_pragma_attribute_argument_positions(self):
        self.source.write_text("""\
#define NIL
#define A "tag"
#define B "sec"
#define PAIR(x,y) annotate(x), section(y)
#define FWD(x) PAIR(x, B)
#define BOTH(x) annotate(x "tag"), section(x "sec")
#define PASS(...) __VA_ARGS__
#define MARK(x) annotate(x "tag")
#pragma clang attribute push(__attribute__((PAIR(NIL A,B))), apply_to=function)
int first(void);
#pragma clang attribute pop
#pragma clang attribute push(__attribute__((PAIR(A,B NIL))), apply_to=function)
int second(void);
#pragma clang attribute pop
#pragma clang attribute push(__attribute__((MARK(NIL))), apply_to=function)
int empty(void);
#pragma clang attribute pop
__attribute__((MARK(NIL))) int direct(void);
#pragma clang attribute push(__attribute__((FWD(NIL A))), apply_to=function)
int nested(void);
#pragma clang attribute pop
#pragma clang attribute push(__attribute__((BOTH(NIL))), apply_to=function)
int both(void);
#pragma clang attribute pop
#pragma clang attribute push(__attribute__((PASS(annotate(NIL A), section(B)))), apply_to=function)
int list(void);
#pragma clang attribute pop
#define OUTER(...) PASS(__VA_ARGS__)
#define AN annotate
#define MK(x) AN(x "tag")
#define MIX NIL A
#pragma clang attribute push(__attribute__((OUTER(annotate(A NIL), section(B)))), apply_to=function)
int forwarded(void);
#pragma clang attribute pop
#pragma clang attribute push(__attribute__((MK(NIL))), apply_to=function)
int split(void);
#pragma clang attribute pop
#pragma clang attribute push(__attribute__((PAIR(MIX, B))), apply_to=function)
int combined(void);
#pragma clang attribute pop
__attribute__((PAIR(MIX, B))) int ordinary(void);
#define OTHER B NIL
__attribute__((PAIR(A, OTHER))) int last(void);
#pragma clang attribute push(__attribute__((PAIR(A, OTHER))), apply_to=function)
int final(void);
#pragma clang attribute pop
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        attrs = {a: (owners[f], name) for a, f, name, _ in self.rows("attributes")}
        deps = [(attrs[n], names[u], k) for n, u, k in self.rows("macro_dependencies") if n in attrs]
        self.assertCountEqual([(attr, k) for attr, macro, k in deps if macro == "NIL"],
                              [((f, "annotate"), "Invocation") for f in
                               ("first", "empty", "direct", "nested", "both", "list", "forwarded",
                                "split", "combined", "ordinary")]
                              + [((f, "section"), "Invocation") for f in ("second", "both", "last", "final")])
        self.assertCountEqual([(attr, macro, k) for attr, macro, k in deps if macro in ("A", "B")],
                              [((f, attr), macro, "Partial") for f in
                               ("first", "second", "nested", "list", "forwarded", "combined", "ordinary", "last", "final")
                               for attr, macro in (("annotate", "A"), ("section", "B"))])

    def test_optional_pragma_attribute_tokens(self):
        self.source.write_text("""\
#define NIL
#define DEBUG(...) __VA_OPT__("debug")
#define A "tag"
#define MIXED NIL A
#pragma clang attribute push(__attribute__((annotate(DEBUG() "tag"))), apply_to=function)
int omitted(void);
#pragma clang attribute pop
#pragma clang attribute push(__attribute__((annotate(DEBUG(x) "tag"))), apply_to=function)
int present(void);
#pragma clang attribute pop
#pragma clang attribute push(__attribute__((annotate(DEBUG(NIL) "tag"))), apply_to=function)
int unused(void);
#pragma clang attribute pop
#pragma clang attribute push(__attribute__((annotate(MIXED))), apply_to=function)
int mixed(void);
#pragma clang attribute pop
""")
        self.extract(self.command("-std=c23"))
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        attrs = {a: owners[f] for a, f, *_ in self.rows("attributes")}
        self.assertCountEqual([(attrs.get(n), names[u], k) for n, u, k in self.rows("macro_dependencies")],
                              [("omitted", "DEBUG", "Invocation"), ("present", "DEBUG", "Partial"),
                               ("unused", "DEBUG", "Invocation"), ("unused", "NIL", "Invocation"),
                               ("mixed", "MIXED", "Partial"), ("mixed", "A", "Partial"), ("mixed", "NIL", "Invocation")])

    def test_pragma_string_macro_sources(self):
        self.source.write_text("""\
#define TEXT "clang attribute push(__attribute__((noinline)), apply_to=function)"
#define APPLY(x) _Pragma(x)
void wrapper(void) {
    _Pragma(TEXT)
    extern int nested(void);
    _Pragma("clang attribute pop")
}
APPLY(TEXT)
int direct(void);
_Pragma("clang attribute pop")
int after(void);
#define NIL
#define ALIAS TEXT
#define FORWARD(x) APPLY(x)
APPLY(NIL TEXT)
int leading(void);
_Pragma("clang attribute pop")
FORWARD(ALIAS)
int indirect(void);
_Pragma("clang attribute pop")
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        attrs = {a: owners[f] for a, f, name, _ in self.rows("attributes") if name == "noinline"}
        self.assertCountEqual([(attrs.get(n), names[u], lines[u], k) for n, u, k in self.rows("macro_dependencies")],
                              [("nested", "TEXT", 4, "Full"), ("direct", "TEXT", 8, "Full"),
                               ("direct", "APPLY", 8, "Full"), ("leading", "APPLY", 15, "Full"),
                               ("leading", "NIL", 15, "Invocation"), ("leading", "TEXT", 15, "Full")]
                              + [("indirect", name, 18, "Full") for name in ("FORWARD", "APPLY", "ALIAS", "TEXT")])

    def test_pragma_string_inputs(self):
        self.source.write_text("""\
#define ANNO noinline
#define TEXT "tag"
#define FIELD annotate
#define STRING(x) #x
#define STR(x) STRING(x)
#define INSIDE(x) _Pragma(STRING(x))
#define QUOTE(x) _Pragma(#x)
#define SEND(x) QUOTE(x)
#define PUSH clang attribute push(__attribute__((ANNO)), apply_to=function)
#define WHOLE "clang attribute push(__attribute__((noinline)), apply_to=function)"
#define POP _Pragma("clang attribute pop")
#define ID(x) x
#define ALIAS STR(PUSH)
#define NIL
#define PICK(a,b) #a
#define FORWARD(a,b) PICK(a,b)
#define FIRST(a,b) a
#define PASS(a,b) FIRST(a,b)
INSIDE(clang attribute push(__attribute__((FIELD(TEXT))), apply_to=function))
int inside(void);
POP
SEND(clang attribute push(__attribute__((annotate(TEXT))), apply_to=function))
int sent(void);
POP
_Pragma(STR(PUSH))
int direct(void);
POP
_Pragma(ALIAS)
int alias(void);
POP
_Pragma(ID(WHOLE))
int whole(void);
POP
_Pragma(STR(NIL PUSH))
int gap(void);
POP
_Pragma(FORWARD(PUSH, TEXT))
int discarded(void);
POP
_Pragma(PASS(WHOLE, TEXT))
int selected(void);
POP
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        attrs = {a: owners[f] for a, f, *_ in self.rows("attributes")}
        expected = [
            ("inside", ("INSIDE", "STRING"), ("FIELD", "TEXT"), ()),
            ("sent", ("SEND", "QUOTE"), ("TEXT",), ()),
            ("direct", ("STR", "STRING"), ("PUSH", "ANNO"), ()),
            ("alias", ("ALIAS", "STR", "STRING"), ("PUSH", "ANNO"), ()),
            ("whole", ("ID", "WHOLE"), (), ()),
            ("gap", ("STR", "STRING"), ("PUSH", "ANNO"), ("NIL",)),
            ("discarded", ("FORWARD", "PICK"), ("PUSH", "ANNO"), ("TEXT",)),
            ("selected", ("PASS", "FIRST", "WHOLE"), (), ("TEXT",)),
        ]
        self.assertCountEqual([(attrs.get(n), names[u], k) for n, u, k in self.rows("macro_dependencies")],
                              [(f, macro, kind) for f, full, partial, empty in expected
                               for kind, group in [("Full", full), ("Partial", partial), ("Invocation", empty)]
                               for macro in group])

    def test_pragma_operand_ownership(self):
        self.source.write_text("""\
#define NIL
#define TEXT "clang attribute push(__attribute__((noinline)), apply_to=function)"
#define APPLY(x) _Pragma(x)
#define BOTH NIL TEXT
#define ANNO noinline
#define QUOTE(x) _Pragma(#x)
#define SEND(x) QUOTE(x)
void outer(void) {
    APPLY(BOTH)
    extern int nested(void);
    _Pragma("clang attribute pop")
    SEND(clang attribute push(__attribute__((ANNO)), apply_to=function))
    extern int quoted(void);
    _Pragma("clang attribute pop")
    NIL;
}
#define PREFIX(y) NIL _Pragma(y)
void separate(void) {
    PREFIX(TEXT)
    extern int next(void);
    _Pragma("clang attribute pop")
}
#define FN other
#define DECL(x,y) _Pragma(x) extern int y(void);
void last(void) {
    DECL(TEXT, FN)
    _Pragma("clang attribute pop")
}
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        attrs = {a: owners[f] for a, f, name, _ in self.rows("attributes") if name == "noinline"}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([(attrs[n], names[u], k) for n, u, k in deps if n in attrs],
                              [("nested", "NIL", "Invocation"), ("quoted", "ANNO", "Partial")]
                              + [(f, macro, "Full") for f, macros in
                                 [("nested", ("APPLY", "BOTH", "TEXT")), ("quoted", ("SEND", "QUOTE")),
                                  ("next", ("PREFIX", "TEXT")), ("other", ("DECL", "TEXT"))] for macro in macros])
        nodes = {n: owners[f] for n, kind, f in self.rows("stmts") if kind == "CompoundStmt"}
        nodes.update({n: name for n, *_, name, _ in self.rows("decl_names")})
        self.assertCountEqual([(nodes[n], names[u], lines[u], k) for n, u, k in deps
                               if nodes.get(n) in ("outer", "separate", "last")],
                              [("outer", "NIL", 15, "Invocation"), ("separate", "NIL", 19, "Invocation"),
                               ("last", "DECL", 26, "Partial"), ("last", "FN", 26, "Partial")] * 2)

    def test_empty_pragma_attribute_macros(self):
        self.source.write_text("""\
#define NIL
#define CHAIN NIL
#define TEXT "tag"
#define VALUE TEXT
#define ID(x) x
#pragma clang attribute push(__attribute__((annotate(CHAIN TEXT))), apply_to=function)
int a(void);
#pragma clang attribute pop
#pragma clang attribute push(__attribute__((annotate(ID(NIL) VALUE))), apply_to=function)
int b(void);
#pragma clang attribute pop
#pragma clang attribute push(__attribute__((annotate(ID(TEXT)))), apply_to=function)
int c(void);
#pragma clang attribute pop
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        attrs = {a: owners[f] for a, f, *_ in self.rows("attributes")}
        self.assertCountEqual([(attrs.get(n), names[u], k) for n, u, k in self.rows("macro_dependencies")],
                              [("a", "CHAIN", "Invocation"), ("a", "NIL", "Invocation"), ("a", "TEXT", "Partial"),
                               ("b", "ID", "Invocation"), ("b", "NIL", "Invocation"), ("b", "VALUE", "Partial"),
                               ("b", "TEXT", "Partial"), ("c", "ID", "Partial"), ("c", "TEXT", "Partial")])

    def test_mixed_pragma_and_attribute_macros(self):
        self.source.write_text("""\
#define A "a"
#define B "b"
#define PAIR(x,y) annotate(x), section(y)
#pragma clang attribute push(__attribute__((PAIR(A,B))), apply_to=function)
int f(void);
#pragma clang attribute pop
#define PUSH _Pragma("clang attribute push(__attribute__((noinline)), apply_to=function)")
#define MAYBE [[maybe_unused]]
#define API PUSH MAYBE
API int g(void);
int h(void);
_Pragma("clang attribute pop")
int plain(void);
""")
        self.extract(self.command("-std=c23"))
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        attrs = {a: (owners[f], name) for a, f, name, _ in self.rows("attributes")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([(attrs[n], names[u], k) for n, u, k in deps if n in attrs],
                              [(("f", "annotate"), "PAIR", "Full"), (("f", "annotate"), "A", "Partial"),
                               (("f", "section"), "PAIR", "Full"), (("f", "section"), "B", "Partial"),
                               (("g", "maybe_unused"), "API", "Full"), (("g", "maybe_unused"), "MAYBE", "Full")]
                              + [((f, "noinline"), use, "Full") for f in ("g", "h") for use in ("API", "PUSH")])
        self.assertCountEqual([(decls[n], names[u], k) for n, u, k in deps if n in decls],
                              [("g", "API", "Partial"), ("g", "MAYBE", "Partial")])

    def test_c23_leading_attribute_macros(self):
        self.source.write_text("""\
#define NR [[gnu::noreturn]]
#define STD [[maybe_unused]]
#define API _Pragma("GCC diagnostic push") [[maybe_unused]]
#define GNU __attribute__((noreturn))
#define OPEN [[
#define CLOSE ]]
NR void stop(void);
STD int y;
API int x;
GNU void second(void);
OPEN maybe_unused CLOSE int count;
int after;
NR [[deprecated]] void exit_now(void);
STD struct S *p;
int plain;
int trailing STD, other;
_Pragma("GCC diagnostic pop")
""")
        self.extract(self.command("-std=c23"))
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        owners = {f: n for f, n, *_ in self.rows("functions") + self.rows("variables")}
        attrs = {a: (owners[f], name) for a, f, name, _ in self.rows("attributes")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        deps = self.rows("macro_dependencies")
        full = [("stop", "noreturn", "NR"), ("second", "noreturn", "GNU"), ("exit_now", "noreturn", "NR"),
                ("y", "maybe_unused", "STD"), ("x", "maybe_unused", "API"), ("p", "maybe_unused", "STD"),
                ("trailing", "maybe_unused", "STD")]
        self.assertCountEqual([(attrs[n], names[u], k) for n, u, k in deps if n in attrs],
                              [((owner, attr), macro, "Full") for owner, attr, macro in full])
        self.assertCountEqual([(decls[n], names[u], k) for n, u, k in deps if n in decls],
                              [(owner, macro, "Partial") for owner, _, macro in full]
                              + [("count", "OPEN", "Partial"), ("count", "CLOSE", "Partial")])

    def test_empty_arguments_before_declarators_and_between_copies(self):
        self.source.write_text("""\
#define E
#define DECL(x) int x a, b;
int E c, d;
DECL(E)
#define NAME(x) x i
int NAME(E), j;
#define ID(x) x
#define TWICE(x) x x
const char *s = TWICE(ID("a" E));
const char *t = TWICE("a" E);
const char *u = ID("a" E);
int k E, l;
#define END(x) m x
int END(E), n;
const char *p = TWICE(ID(E "a"));
const char *q = ID(E "a");
""")
        self.extract()
        empty = {u for u, name, *_ in self.rows("macro_uses") if name == "E"}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        literals = {n for n, kind, _ in self.rows("exprs") if kind == "StringLiteral"}
        deps = [(n, lines[u], k) for n, u, k in self.rows("macro_dependencies") if u in empty]
        self.assertCountEqual([(decls[n], line, k) for n, line, k in deps if n in decls],
                              [(name, line, "Invocation") for line, names in
                               [(3, "cd"), (4, "ab"), (6, "ij"), (9, "s"), (10, "t"), (11, "u"),
                                (12, "k"), (14, "m"), (15, "p"), (16, "q")] for name in names])
        self.assertCountEqual([(lines[n], line, k) for n, line, k in deps if n in literals],
                              [(line, line, "Invocation") for line in (9, 10, 15)])

    def test_empty_argument_at_a_generated_semicolon(self):
        self.source.write_text("""\
#define E
#define END(x) x;
#define AFTER(x) ; x
int last(void) { return 1 END(E) }
int direct(void) { return 1 E; }
int next(void) { return 1 AFTER(E) }
int first END(E)
int second AFTER(E)
""")
        self.extract()
        uses = {u: name for u, name, *_ in self.rows("macro_uses")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names") if name in ("first", "second")}
        nodes = {n: (owners[f], k) for n, k, f in self.rows("exprs") + self.rows("stmts") if k != "CompoundStmt"}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([(nodes[n], uses[u], k) for n, u, k in deps if n in nodes],
                              [((f, "ReturnStmt"), "E", "Invocation") for f in ("last", "direct")])
        self.assertEqual([(decls[n], uses[u], k) for n, u, k in deps if n in decls],
                         [("first", "E", "Invocation")])

    def test_empty_macros_after_complete_statements(self):
        self.source.write_text("""\
#define TRACE()
void a(void) { int x; TRACE(); }
void b(int x) { if (x) { } TRACE(); }
void c(void) { ; TRACE(); }
int d(void) { return 0; }
TRACE();
int e(int x) { if (x) return 1 TRACE(); return 2; }
struct Pair { int x; } TRACE();
struct Pair compound(void) { return (struct Pair){1} TRACE(); }
int arr[] = {1} TRACE();
void loops(int x) {
    while (x) {} TRACE();
    for (; x;) ; TRACE();
    do {} while (0) TRACE();
    if (x) ; else {} TRACE();
    label: {} TRACE();
    switch (x) { case 1: ; } TRACE();
}
int field(struct Pair *p) { return p->x /* Keep the trailing invocation. */ TRACE(); }
int labeled(void) { label: return 1 TRACE(); }
""")
        self.extract()
        uses = {u for u, name, *_ in self.rows("macro_uses") if name == "TRACE"}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        kinds = {n: k for n, k, _ in self.rows("exprs") + self.rows("stmts")}
        locs = {n: (int(line), int(col)) for n, _, line, col, *_ in self.rows("locations")}
        links = [(n, locs[u][0]) for n, u, k in self.rows("macro_dependencies") if u in uses and k == "Invocation"]
        loops = list(range(12, 18))
        self.assertCountEqual([(decls[n], line) for n, line in links if n in decls],
                              [("a", 2), ("b", 3), ("c", 4), ("e", 7), ("Pair", 8),
                               ("compound", 9), ("arr", 10), ("field", 19), ("labeled", 20)]
                              + [("loops", line) for line in loops])
        self.assertCountEqual([(kinds[n], line) for n, line in links if n in kinds],
                              [("CompoundStmt", line) for line in [2, 3, 4, 7, 9, 19, 20] + loops]
                              + [("ReturnStmt", line) for line in (7, 9, 19, 20)]
                              + [("IfStmt", 7), ("DoStmt", 14), ("LabelStmt", 20)])
        self.assertEqual([locs[n] for n, line in links if line == 7 and kinds.get(n) == "ReturnStmt"], [(7, 23)])

    def test_duplicated_and_nested_empty_macros(self):
        self.source.write_text("""\
#define E
#define EMPTY E
#define ID(x) x
#define TWO(x) f(x) + g(x)
#define CALL(x) f(x)
int f(int), g(int);
int trailing(void) { return CALL(1 EMPTY); }
int leading(void) { return CALL(EMPTY 1); }
int plain(void) { return f(1 EMPTY); }
int after(void) { return TWO(ID(1 EMPTY)); }
int before(void) { return TWO(ID(EMPTY 1)); }
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        owners = {f: n for f, n, *_ in self.rows("functions")}
        calls = {c: owners[callee] for c, _, callee, _ in self.rows("calls")}
        nodes = {n: (owners[f], calls.get(n, k)) for n, k, f in self.rows("exprs") + self.rows("stmts")}
        expected = [(f, node) for f in ("trailing", "leading", "plain", "after", "before")
                    for node in ("CompoundStmt", "ReturnStmt", "f")]
        expected.extend((f, node) for f in ("after", "before") for node in ("g", "Add"))
        self.assertCountEqual([(nodes[n], names[u], k) for n, u, k in self.rows("macro_dependencies")
                               if n in nodes and names[u] in ("EMPTY", "E")],
                              [(node, name, "Invocation") for node in expected for name in ("EMPTY", "E")])

    def test_directive_macros_inside_a_block(self):
        (self.root / "body.inc").write_text("return N;\n")
        self.source.write_text("""\
#define FILE_NAME "body.inc"
#define HDR FILE_NAME
#define N 1
#define ENABLE 1
int f(void) {
#if ENABLE
#include HDR
#endif
}
int g(void) {
   /* Include the same body after a comment. */ #include HDR
}
""")
        self.extract()
        uses = {u: n for u, n, _, k in self.rows("macro_uses") if k == "expansion"}
        self.assertCountEqual(uses.values(), ["ENABLE"] + ["N", "HDR", "FILE_NAME"] * 2)
        self.assertEqual({uses[u] for _, u, _ in self.rows("macro_dependencies")}, {"N"})

    def test_macro_pointer_in_atomic_type(self):
        self.source.write_text("""\
#define PTR *
_Atomic(int PTR) a, b;
_Atomic int PTR c, d;
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, *_ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([(decls[n], names[u], k) for n, u, k in deps if n in decls],
                              [(name, "PTR", "Partial") for name in ("a", "b", "c")])
        self.assertCountEqual([written[n] for n, u, _ in deps if n in written and names[u] == "PTR"],
                              ["_Atomic(int *)", "int *"] * 2 + ["_Atomic(int) *"])

    def test_macro_ranges_of_atomic_specifiers(self):
        self.source.write_text("""\
#define A _Atomic
#define ATOMIC(t) _Atomic(t)
#define T int
A(int) a, b;
ATOMIC(int) c, d;
A(T) e, f;
int size(void) { return sizeof(A(int)); }
A(int) *p;
_Atomic int *q;
""")
        self.extract()
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, *_ in self.rows("type_uses")}
        locs = {n: (int(line), int(col), int(end)) for n, _, line, col, _, end in self.rows("locations")}
        uses = {u: name for u, name, *_ in self.rows("macro_uses")}
        links = [(written[n], locs[n], uses[u], k) for n, u, k in self.rows("macro_dependencies") if n in written]
        self.assertCountEqual(links,
                              [("_Atomic(int)", (4, 1, 6), "A", "Partial")] * 2
                              + [(name, (5, 1, 11), "ATOMIC", "Full") for name in ("_Atomic(int)", "int")] * 2
                              + [("_Atomic(int)", (6, 1, 4), name, "Partial") for name in ("A", "T")] * 2
                              + [("int", (6, 3, 3), "T", "Full")] * 2
                              + [("_Atomic(int)", (7, 32, 37), "A", "Partial"),
                                 ("_Atomic(int)", (8, 1, 6), "A", "Partial"),
                                 ("_Atomic(int) *", (8, 1, 8), "A", "Partial")])
        self.assertCountEqual([locs[n] for n, name in written.items() if name == "int" and locs[n][0] in (4, 8)],
                              [(4, 3, 5), (4, 3, 5), (8, 3, 5)])

    def test_macro_qualifiers_on_nested_types(self):
        self.source.write_text("""\
#define Q const
#define V volatile
#define R restrict
#define S static
#define T int *
#define TYPE const int *
typedef Q int CI;
typedef int Word;
Q S int *a, *b;
int Q *c;
V int *R d;
int *Q e;
CI *f;
Q Word *g;
Q T h;
TYPE i;
const T j;
Q V int **k;
void use(Q int *p, int *R dst) { Q int *v = p; }
""")
        self.extract()
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        locs = {n: (int(line), int(col), int(end)) for n, _, line, col, _, end in self.rows("locations")}
        deps = self.rows("macro_dependencies")
        links = [(locs[n], written[n], names[u], role) for n, u, role in deps if n in written]
        self.assertCountEqual(links,
                              [(pos, "const int *", "Q", "Partial") for pos in
                               [(9, 5, 9), (9, 5, 13), (10, 1, 7), (14, 3, 8), (15, 3, 3), (19, 12, 16), (19, 36, 40)]]
                              + [((11, 3, 7), "volatile int *", "V", "Partial")]
                              + [(pos, kind, "T", role) for pos in [(15, 3, 3), (17, 7, 7)]
                                 for kind, role in [("const int *", "Partial"), ("int", "Full")]]
                              + [((16, 1, 4), kind, "TYPE", "Full") for kind in ("int", "const int *")]
                              + [((18, 5, end), kind, name, "Partial") for name in ("Q", "V")
                                 for end, kind in [(9, "const volatile int *"), (10, "const volatile int **")]]
                              + [((19, 1, 30), "void (const int *, int *)", name, "Partial") for name in ("Q", "R")])
        self.assertCountEqual([(locs[n], kind) for n, kind in written.items() if locs[n][0] in (12, 13)],
                              [((12, 1, 5), "int *"), ((12, 1, 3), "int"),
                               ((13, 1, 4), "const int *"), ((13, 1, 2), "const int")])
        decls = {n: name for n, *_, name, _ in self.rows("decl_names") if name in ("a", "b", "d", "e", "dst")}
        self.assertCountEqual([(decls[n], names[u]) for n, u, _ in deps if n in decls],
                              [(v, name) for v in ("a", "b") for name in ("Q", "S")]
                              + [("d", "V"), ("d", "R"), ("e", "Q"), ("dst", "R")])

    def test_macro_qualifiers_with_atomic_and_alignment(self):
        for standard, alignment in [("c17", "_Alignas"), ("c23", "alignas")]:
            with self.subTest(standard=standard):
                self.source.write_text(f"""\
#define Q const
#define V volatile
#define AT _Atomic(int) *
#define COMPLETE const _Atomic(int) *
#define T int *
#define SIZE 16
#define ALIGN {alignment}(SIZE)
#define S static
Q _Atomic(int) *a;
Q _Atomic int *b;
Q int _Atomic *c;
Q AT d;
const AT e;
AT f;
COMPLETE g;
Q {alignment}(_Alignof(V int *)) T p;
Q S ALIGN __attribute__((unused)) {alignment}(16) T h;
{alignment}(16) Q T i;
Q {alignment}(16) T j;
{alignment}(16) T k;
""")
                self.extract(self.command(f"-std={standard}"))
                lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
                names = {u: name for u, name, *_ in self.rows("macro_uses")}
                types = dict(self.rows("types"))
                written = {n: types[t] for n, t, _ in self.rows("type_uses")}
                deps = self.rows("macro_dependencies")
                links = [(lines[n], written[n], names[u], role) for n, u, role in deps if n in written]
                self.assertCountEqual(
                    links,
                    [(line, "const _Atomic(int) *", "Q", "Partial") for line in (9, 10, 11, 12)]
                    + [(line, "const _Atomic(int) *", "AT", "Partial") for line in (12, 13)]
                    + [(line, kind, "AT", "Full") for line in (12, 13, 14) for kind in ("int", "_Atomic(int)")]
                    + [(14, "_Atomic(int) *", "AT", "Full")]
                    + [(15, kind, "COMPLETE", "Full") for kind in ("int", "_Atomic(int)", "const _Atomic(int) *")]
                    + [(16, "volatile int *", "V", "Partial")]
                    + [(line, "const int *", name, "Partial") for line in (16, 17, 18, 19) for name in ("Q", "T")]
                    + [(line, "int", "T", "Full") for line in (16, 17, 18, 19, 20)]
                    + [(20, "int *", "T", "Full")])
                decls = {n for n, *_, name, _ in self.rows("decl_names") if name == "h"}
                self.assertCountEqual([names[u] for n, u, _ in deps if n in decls], ["Q", "S", "ALIGN", "SIZE", "T"])

    def test_macro_qualifiers_in_type_contexts(self):
        self.source.write_text("""\
#define Q const
#define V volatile
#define AUTO auto
int x __attribute__((aligned(sizeof(V int *))));
int y [[gnu::aligned(sizeof(V int *))]];
Q __attribute__((aligned(sizeof(V int *)))) int *z;
int n;
Q auto *p = &n;
Q _Complex double *a;
Q double _Complex *b;
double _Complex *c;
auto *d = &n;
Q AUTO *s = &n;
void f(void) { Q AUTO int *k = &n; }
""")
        self.extract(self.command("-std=c23"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        locs = {n: (int(line), int(col), int(end)) for n, _, line, col, _, end in self.rows("locations")}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual(
            [(locs[n], written[n], names[u], role) for n, u, role in deps if n in written],
            [(pos, "volatile int *", "V", "Partial") for pos in [(4, 39, 43), (5, 31, 35), (6, 35, 39)]]
            + [(pos, "const int *", "Q", "Partial") for pos in [(6, 45, 49), (14, 23, 27)]]
            + [(pos, "const _Complex double *", "Q", "Partial") for pos in [(9, 12, 19), (10, 3, 19)]]
            + [((line, 3, 8), "const auto *", "Q", "Partial") for line in (8, 13)]
            + [((13, 3, 8), "const auto *", "AUTO", "Partial"), ((13, 3, 6), "auto", "AUTO", "Full")])
        self.assertCountEqual([kind for n, kind in written.items() if locs[n][0] in (11, 12)],
                              ["_Complex double", "_Complex double *", "auto", "auto *"])

    def test_macro_storage_specifiers(self):
        self.source.write_text("""\
#define S static
#define E extern
#define IN inline
#define TL _Thread_local
#define REG register
#define A auto
#define ALIAS typedef
#define C _Complex
#define D double
#define Q const
#define I int
#define U unsigned
#define L long
#define ALL int *
Q D S C *other;
Q C S D *storage;
I S *normal;
U S L *split;
S U L *start;
S ALL whole;
int E *outside;
int TL *tls;
int ALIAS *alias;
int IN fun(int a[S 4]) { int REG *reg; int A *local; return 0; }
int nested(void) { __typeof__(({ int S x; x; })) *p; return 0; }
#define P __private_extern__
U __private_extern__ int hidden;
int P *ptr;
U E int visible;
""")
        self.extract()
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        types = dict(self.rows("types"))
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        specifiers = {
            "S": ["other", "storage", "normal", "split", "start", "whole", "fun", "a", "nested", "p", "x"],
            "E": ["outside", "visible"], "P": ["ptr"], "IN": ["fun"], "TL": ["tls"], "REG": ["fun", "reg"],
            "A": ["fun", "local"], "ALIAS": ["alias"],
        }
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([(decls[n], names[u], role) for n, u, role in deps
                               if n in decls and names[u] in specifiers],
                              [(v, m, "Partial") for m, owners in specifiers.items() for v in owners])
        self.assertCountEqual([(lines[n], written[n], names[u], role) for n, u, role in deps
                               if n in written and (names[u] in specifiers or names[u] == "ALL" or
                                                    written[n] == "unsigned int")],
                              [(20, "int", "ALL", "Full"), (20, "int *", "ALL", "Full"),
                               (24, "int (int *)", "S", "Partial"), (24, "int[static 4]", "S", "Partial"),
                               (25, "int", "S", "Partial"), (25, "int *", "S", "Partial"),
                               (27, "unsigned int", "U", "Partial"), (29, "unsigned int", "U", "Partial")])

    def test_macro_inline_specifiers(self):
        cases = (("inline", ()), ("__forceinline", ("-fms-extensions",)),
                 ("_forceinline", ("-fms-extensions", "-fms-compatibility")))
        for keyword, flags in cases:
            with self.subTest(keyword=keyword):
                self.source.write_text(f"""\
#define U unsigned
#define IN {keyword}
U {keyword} int f(void) {{ return 0; }}
int IN g(void) {{ return 0; }}
""")
                self.extract(self.command("-std=c17", *flags))
                names = {u: name for u, name, *_ in self.rows("macro_uses")}
                types = dict(self.rows("types"))
                written = {n: types[t] for n, t, _ in self.rows("type_uses")}
                decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
                deps = self.rows("macro_dependencies")
                self.assertCountEqual([(decls[n], names[u], role) for n, u, role in deps if n in decls],
                                      [("f", "U", "Partial"), ("g", "IN", "Partial")])
                self.assertCountEqual([(written[n], names[u], role) for n, u, role in deps if n in written],
                                      [("unsigned int", "U", "Partial"), ("unsigned int (void)", "U", "Partial")])

    def test_macro_declaration_attribute_lists(self):
        self.source.write_text("""\
#define SIZE 16
#define FLAG __attribute__((unused))
#define A __attribute__((aligned(SIZE)))
#define K __attribute__
#define M mode(HI)
#define V vector_size(SIZE)
#define U unused
#define Q const
int A *p;
int K((aligned(SIZE))) *r;
int FLAG *x, *y;
int *Q FLAG *w;
int FLAG table[3];
int __attribute__((U, aligned(SIZE))) *z;
int __attribute__((U, V)) *v;
unsigned __attribute__((U, M)) int h;
""")
        self.extract()
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([(lines[n], written[n].endswith("*"), names[u], role)
                               for n, u, role in deps if n in written],
                              [(12, True, "Q", "Partial"), (16, False, "M", "Partial")]
                              + [(15, pointer, name, "Partial") for pointer in (False, True) for name in ("V", "SIZE")])
        expected = {"p": ["A", "SIZE"], "r": ["K", "SIZE"], "x": ["FLAG"], "y": ["FLAG"],
                    "w": ["Q", "FLAG"], "table": ["FLAG"], "z": ["U", "SIZE"],
                    "v": ["U", "V", "SIZE"], "h": ["U", "M"]}
        self.assertCountEqual([(decls[n], names[u], role) for n, u, role in deps if n in decls],
                              [(v, m, "Partial") for v, macros in expected.items() for m in macros])
        owners = {v: name for v, name, *_ in self.rows("variables")}
        attrs = {a: (owners[v], kind) for a, v, kind, _ in self.rows("attributes")}
        self.assertCountEqual([(*attrs[n], names[u], role) for n, u, role in deps if n in attrs],
                              [("p", "aligned", "A", "Full"), ("h", "mode", "M", "Full")]
                              + [(v, "aligned", "SIZE", "Partial") for v in ("p", "r", "z")]
                              + [(v, "unused", "FLAG", "Full") for v in ("x", "y", "w", "table")]
                              + [(v, "unused", "U", "Full") for v in ("z", "v", "h")])

    def test_macro_vector_type_components(self):
        self.source.write_text("""\
#define SIZE 16
#define V __attribute__((vector_size(SIZE)))
#define T int
#define U unsigned
#define EXT __attribute__((ext_vector_type(SIZE)))
#define ALL int V
#define USED __attribute__((unused))
#define M __attribute__((mode(HI)))
T V v, *p;
V T *q;
U V T r;
T a V, b;
typedef T vec V;
vec t;
typedef T tt;
V tt v1;
tt V v2;
typedef T other EXT;
ALL *s;
int f(void) { return sizeof(V T *); }
T USED plain;
T m M;
U T u V, w;
T V x[2];
""")
        self.extract()
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        vectors = {n: kind for n, kind in written.items() if "vector" in kind}
        self.assertCountEqual([lines[n] for n in vectors], [9, 9, 9, 10, 10, 11, 12, 13, 14, 16, 17, 18,
                                                          19, 19, 20, 20, 23, 24, 24])
        for n, kind in vectors.items():
            line = lines[n]
            expected = [("V", "Partial"), ("SIZE", "Partial")]
            if line == 14:
                # The attribute applies to the definition of `vec`.
                # The declaration `vec t;` uses only the typedef name.
                expected = []
            elif line == 18:
                expected = [("EXT", "Partial"), ("SIZE", "Partial"), ("T", "Partial")]
            elif line == 19:
                expected.append(("ALL", "Partial" if kind.endswith("*") else "Full"))
            elif line not in (16, 17):
                expected.append(("T", "Partial"))
                if line in (11, 23):
                    expected.append(("U", "Partial"))
            self.assertCountEqual([(names[u], k) for node, u, k in deps if node == n], expected, (line, kind))
        # A scalar element has its own use. In `T V v;`, the vector
        # depends on both macros. Only `T` supplies the element.
        elements = {c for p, c, _ in self.rows("type_use_child") if p in vectors and c not in vectors}
        self.assertCountEqual([(lines[n], names[u], role) for n, u, role in deps if n in elements],
                              [(line, "T", "Full") for line in (9, 9, 10, 12, 13, 18, 20, 24)]
                              + [(line, name, "Partial") for line in (11, 23) for name in ("U", "T")]
                              + [(19, "ALL", "Full")])
        self.assertCountEqual([(lines[n], names[u], role) for n, u, role in deps
                               if n in written and n not in vectors and n not in elements],
                              [(12, "T", "Full"), (15, "T", "Full"), (21, "T", "Full"),
                               (22, "T", "Partial"), (22, "M", "Partial"), (23, "T", "Partial"), (23, "U", "Partial")])

    def test_macro_attributes_after_nested_declarators(self):
        self.source.write_text("""\
#define T int
#define V __attribute__((vector_size(16)))
#define A __attribute__((vector_size(32)))
#define U unsigned
#define L __asm__("renamed")
#define USED __attribute__((unused))
#define NAME a
T ((NAME)) L USED V;
U T (b) V, (c) A, *d;
T (e) V, f;
T g V, h A;
T (*p) USED, *q;
T j __asm__("other") A;
T U ((k)) V, l;
""")
        self.extract()
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        locs = {n: (int(line), int(end)) for n, _, line, _, _, end in self.rows("locations")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        written = {n for n, *_ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        expected = {
            "a": ["T", "NAME", "L", "USED", "V"], "b": ["U", "T", "V"], "c": ["U", "T", "A"],
            "d": ["U", "T"], "e": ["T", "V"], "f": ["T"], "g": ["T", "V"], "h": ["T", "A"],
            "p": ["T", "USED"], "q": ["T"], "j": ["T", "A"], "k": ["T", "U", "V"], "l": ["T", "U"],
        }
        self.assertCountEqual([(decls[n], names[u], role) for n, u, role in deps if n in decls],
                              [(v, m, "Partial") for v, macros in expected.items() for m in macros])
        self.assertCountEqual([(*locs[n], names[u], role) for n, u, role in deps
                               if n in written and names[u] not in ("T", "U")],
                              [(8, 4, "V", "Partial"), (9, 5, "V", "Partial"), (9, 12, "A", "Partial"),
                               (10, 3, "V", "Partial"), (11, 1, "V", "Partial"), (11, 1, "A", "Partial"),
                               (13, 1, "A", "Partial"), (14, 6, "V", "Partial")])
        # A parenthesized vector element has the same spelling as
        # the scalar type. In `T ((NAME)) L USED V;`, only `T` supplies
        # the element. The vector also depends on `V`.
        types = dict(self.rows("types"))
        scalar = {n for n, t, _ in self.rows("type_uses") if types[t] == "int"}
        for n in written:
            line, end = locs[n]
            expected = [("T", "Full" if n in scalar and end == 1 else "Partial")]
            if line in (9, 14):
                expected.append(("U", "Partial"))
            self.assertCountEqual([(names[u], role) for node, u, role in deps
                                   if node == n and names[u] in ("T", "U")], expected, locs[n])

    def test_macro_ignored_attribute_lists(self):
        self.source.write_text("""\
#define IGN __attribute__((externally_visible))
#define E externally_visible
#define W 16
#define V vector_size(W)
#define U unused
#define M mode(HI)
int IGN *p, *q;
int __attribute__((E,V)) *v;
int __attribute__((V,E)) *reverse;
int __attribute__((E(W,2), U)) *base;
int __attribute__((E(W,2), V)) *nested;
int __attribute__((E,M)) m;
int *plain;
""")
        self.extract()
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        locs = {n: (int(line), int(col)) for n, _, line, col, *_ in self.rows("locations")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        written = {n for n, *_ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        expected = {"p": ["IGN"], "q": ["IGN"], "v": ["E", "V", "W"], "reverse": ["V", "W", "E"],
                    "base": ["E", "W", "U"], "nested": ["E", "W", "V", "W"], "m": ["E", "M"]}
        self.assertCountEqual([(decls[n], names[u], role) for n, u, role in deps if n in decls],
                              [(v, m, "Partial") for v, macros in expected.items() for m in macros])
        # In the declaration of `nested`, only the expansion of `W` inside
        # `V` supplies the vector length. The other `W` is in an ignored attribute.
        self.assertCountEqual([(locs[n][0], locs[u], names[u], role) for n, u, role in deps if n in written],
                              [(line, (line, col), name, "Partial") for line, col in ((8, 22), (9, 20), (11, 28))
                               for name in ("V", "W")] * 2 + [(12, (12, 22), "M", "Partial")])

    def test_macro_parameter_declaration_attributes(self):
        self.source.write_text("""\
#define REG register
#define UNUSED __attribute__((unused))
#define NI __attribute__((noinline))
#define NONE __attribute__(())
#define MIN static
#define V __attribute__((vector_size(16)))
#define M __attribute__((mode(HI)))
#define NR __attribute__((noreturn))
#define W 16
#define N 4
#define FLAG 1
#define PUSH "clang diagnostic push"
#define POP "clang diagnostic pop"
int NI *p;
int NONE *q;
void f(REG int n UNUSED);
void outer(void (*cb)(REG int n UNUSED));
void bound(REG int a[MIN N] UNUSED);
void lanes(REG int V a UNUSED);
void vector(void (*cb)(REG int V x UNUSED));
int M m;
void NR stop(void);
void mixed(int NR x, void NR (*fp)(int n UNUSED));
void directed(
#if FLAG
 REG int a UNUSED
#endif
);
int
_Pragma(PUSH)
UNUSED
_Pragma(POP)
*plain;
int __attribute__((noinline,unused,vector_size(W))) *v;
int nested(void) {
  __typeof__(({ int x UNUSED; x; })) *u;
  __typeof__(({ int REG y; y; })) *r;
  __typeof__(({ int z NI; z; })) *ptr;
  return 0;
}
""")
        self.extract(self.command("-std=c17"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        locs = {n: (int(line), int(col)) for n, _, line, col, *_ in self.rows("locations")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        self.assertFalse(any(names[u] in ("FLAG", "PUSH", "POP") for _, u, _ in deps))
        declarations = {
            "p": ["NI"], "q": ["NONE"], "f": ["REG", "UNUSED"], "outer": ["REG", "UNUSED"],
            "bound": ["REG", "MIN", "N", "UNUSED"], "directed": ["REG", "UNUSED"], "plain": ["UNUSED"],
            "mixed": ["NR", "NR", "UNUSED"],
        }
        self.assertCountEqual([(decls[n], names[u], role) for n, u, role in deps if decls.get(n) in declarations],
                              [(v, m, "Partial") for v, macros in declarations.items() for m in macros])
        expected = [(18, "MIN"), (18, "N"), (19, "V"), (34, "W")] * 2
        expected += [(20, "V")] * 5 + [(21, "M"), (22, "NR")] + [(23, "NR")] * 4
        expected += [(36, "UNUSED"), (37, "REG"), (38, "NI")] * 2
        self.assertCountEqual([(locs[n][0], names[u], role) for n, u, role in deps if n in written],
                              [(line, name, "Partial") for line, name in expected])
        # Clang ignores the first `NR` in the declaration of `mixed`.
        # Only the second `NR` applies to the callback.
        self.assertTrue(all(locs[u] == (23, 27) for n, u, _ in deps if n in written and locs[n][0] == 23))
        self.assertCountEqual([written[n] for n, u, _ in deps if n in written and names[u] == "MIN"],
                              ["void (int *)", "int[static 4]"])
        self.assertTrue(all(locs[n][1] == 3 for n, _, _ in deps if n in written and locs[n][0] >= 36))

    def test_macro_function_type_attributes(self):
        self.source.write_text("""\
#define NR __attribute__((noreturn))
#define ALT __attribute__((__noreturn__))
#define U __attribute__((unused))
#define N noreturn
#define X const
#define Y unused
#define FN(x) void x(void)
#define ALL(x) NR void x(void)
#define C __attribute__((const))
#define BRACKET [[gnu::noreturn]]
NR FN(a);
FN(b) NR;
U FN(control);
ALL(one);
__attribute__((Y, N)) FN(g);
FN(h) __attribute__((N, X));
void i(void (*p)(void) NR, void (*q)(void) ALT) NR;
NR void j(int NR ignored, void (*p)(void) NR);
NR void l(void),m(void);
void n(void) ALT, o(void) NR, s(void) U;
void p(int x C);
void (*f)(void) NR = 0;
NR void inherited(void);
void inherited(void);
NR void (*factory(int))(void);
void (*maker(int))(void) NR;
typedef void Callback(void) NR;
Callback z;
BRACKET FN(stop);
typedef void Task(void);
Task die NR;
typedef void (*FP)(void);
FP cb NR, next;
void take(FP action NR);
""")
        self.extract(self.command("-std=c23"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        locs = {n: (int(line), int(col), int(end)) for n, _, line, col, _, end in self.rows("locations")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        # A separate `NR` makes `FN` a partial supplier of the function
        # type. The return type still comes entirely from `FN`.
        expected = [(line, True, name, "Partial") for line, name in
                    ((11, "NR"), (12, "NR"), (14, "NR"), (15, "N"), (16, "N"), (29, "BRACKET"))]
        for line in (11, 12, 13, 14, 15, 16, 29):
            macro = "ALL" if line == 14 else "FN"
            expected += [(line, False, macro, "Full"), (line, True, macro, "Full" if line in (13, 14) else "Partial")]
        self.assertCountEqual([(locs[n][0], written[n] != "void", names[u], role) for n, u, role in deps
                               if n in written and (locs[n][0] <= 16 or locs[n][0] == 29)], expected)

        # Each callback has its own attribute. The enclosing signature
        # includes both callbacks and the attribute after the list.
        positions = {(17, 1, 47): [24, 44, 49], (17, 8, 22): [24], (17, 28, 42): [44],
                     (18, 4, 45): [1, 43], (18, 27, 41): [43], (19, 4, 15): [1], (19, 4, 23): [1],
                     (20, 1, 12): [14], (20, 1, 25): [27], (22, 1, 15): [17], (23, 4, 23): [1],
                     (25, 4, 29): [1], (26, 1, 24): [26], (27, 9, 27): [29], (31, 1, 4): [10],
                     (33, 1, 2): [7], (34, 1, 23): [21], (34, 11, 12): [21]}
        self.assertLessEqual(positions.keys(), {locs[n] for n in written if "noreturn" in written[n]})
        for n, text in written.items():
            line = locs[n][0]
            if line >= 17 and line != 29:
                columns = positions.get(locs[n], []) if "noreturn" in text else []
                self.assertCountEqual([(locs[u][:2], role) for node, u, role in deps if node == n],
                                      [((line, col), "Partial") for col in columns], (locs[n], text))
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        self.assertTrue(any(decls.get(n) == "p" and names[u] == "C" for n, u, _ in deps))
        self.assertCountEqual([decls[n] for n, u, _ in deps if n in decls and locs[n][0] >= 30 and names[u] == "NR"],
                              ["die", "cb", "action", "take"])

    def test_macro_nested_function_attributes(self):
        self.source.write_text("""\
#define OUTER __attribute__((noreturn))
#define INNER __attribute__((noreturn))
#define MID __attribute__((noreturn))
OUTER void (INNER *factory(int))(void);
void (INNER *deliver(int))(void) OUTER;
OUTER void (INNER *(MID *deep(int))(short))(void);
OUTER void ((INNER *grouped(int)))(void);
void (INNER *only_inner(int))(void);
OUTER void (*only_outer(int))(void);
void (*plain(int))(void);
OUTER void (OUTER *twice(int))(void);
""")
        self.extract(self.command("-std=c17"))
        locs = {n: (int(line), int(col)) for n, _, line, col, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        deps = self.rows("macro_dependencies")
        # List columns from the final returned function back to the
        # declared function. In `deep`, the middle pointer includes
        # the two returned functions. Only `deep` also uses `OUTER`.
        columns = {4: [13, 1], 5: [7, 34], 6: [13, 21, 1], 7: [14, 1],
                   8: [7], 9: [1], 10: [], 11: [13, 1]}
        levels = set()
        for n, t, _ in self.rows("type_uses"):
            line = locs[n][0]
            depth = types[t].count("noreturn")
            levels.add((line, depth))
            self.assertCountEqual([(locs[u], role) for node, u, role in deps if node == n],
                                  [((line, col), "Partial") for col in columns[line][:depth]], (line, types[t]))
        self.assertEqual(levels, {(line, d) for line, sites in columns.items() for d in range(len(sites) + 1)})
        functions = {f: name for f, name, *_ in self.rows("functions")}
        attrs = {a: functions[f] for a, f, kind, _ in self.rows("attributes") if kind == "noreturn"}
        expected = [("factory", (4, 1)), ("deliver", (5, 34)), ("deep", (6, 1)),
                    ("grouped", (7, 1)), ("only_outer", (9, 1)), ("twice", (11, 1))]
        self.assertCountEqual([(name, locs[a]) for a, name in attrs.items()], expected)
        self.assertCountEqual([(attrs[n], locs[u], role) for n, u, role in deps if n in attrs],
                              [(name, loc, "Full") for name, loc in expected])

    def test_macro_function_effects(self):
        self.source.write_text("""\
#if __has_attribute(nonblocking) && __has_attribute(nonallocating)
#define NB __attribute__((nonblocking))
#define NA __attribute__((nonallocating))
#define BL __attribute__((blocking))
#define AL __attribute__((allocating))
#define OFF 0
#define COND __attribute__((nonblocking(OFF)))
void f(void) NB;
void g(void) NA;
void h(void);
void raw(void (*cb)(void));
void call(void (*cb)(void) NA);
void invoke(void (*cb)(void) NB);
void (*a[3])(void) NB;
void (*b[3])(void) NA;
void (*c[3])(void);
void x(void) NB NA;
void y(void) NA NB;
void z(void) BL;
void w(void) COND;
void v(void) AL;
#else
void unsupported(void);
#endif
""")
        self.extract(self.command("-std=c17"))
        if any(name == "unsupported" for _, name, *_ in self.rows("functions")):
            self.skipTest("Clang does not support function effects")
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        # A dictionary can hide two different spellings of the same
        # type ID. Check the original rows before joining `type_uses`.
        rows = set(map(tuple, self.rows("types")))
        self.assertEqual(len({t for t, _ in rows}), len(rows), rows)
        types = dict(rows)
        deps = self.rows("macro_dependencies")
        expected = {8: ["NB"], 9: ["NA"], 10: [], 11: [], 12: ["NA"], 13: ["NB"], 14: ["NB"],
                    15: ["NA"], 16: [], 17: ["NB", "NA"], 18: ["NA", "NB"], 19: ["BL"],
                    20: ["COND", "OFF"], 21: ["AL"]}
        ids = {}
        for n, t, _ in self.rows("type_uses"):
            line = lines[n]
            if types[t] != "void":
                ids.setdefault(line, set()).add(t)
            self.assertCountEqual([(names[u], role) for node, u, role in deps if node == n],
                                  [(name, "Partial") for name in expected[line] if types[t] != "void"],
                                  (line, types[t]))
        self.assertEqual(ids.keys(), expected.keys())
        self.assertEqual(ids[17], ids[18])
        self.assertEqual(ids[19], ids[20])
        for group in ((8, 9, 10, 17, 19, 21), (11, 12, 13), (14, 15, 16)):
            self.assertEqual(len(set.union(*(ids[line] for line in group))), sum(len(ids[line]) for line in group))
        for line, effect in ((8, "nonblocking"), (9, "nonallocating"), (19, "blocking"), (21, "allocating")):
            self.assertEqual({types[t] for t in ids[line]}, {f"void (void) __attribute__(({effect}))"})

    def test_macro_callback_declarator_ends(self):
        self.source.write_text('#include "callbacks.h"\n')
        (self.root / "callbacks.h").write_text("""\
#ifdef ALT
#define ABI __attribute__((ms_abi))
#define T int
#else
#define ABI __attribute__((ms_abi))
#define T int
#endif
void (*p)(T) ABI, (*q)(void);
void mixed(void (*cb)(T) ABI);
typedef void (*FP)(T) ABI, (*GP)(void);
void (*before)(void), (*after)(T) ABI;
void (*table[3])(T) ABI, (*other[4])(void);
void (*init)(T) ABI = 0, (*last)(void);
void (*plain)(T), (*next)(void);
""")
        flags = ("-std=c17", "--target=x86_64-unknown-linux-gnu")
        self.extract(self.command(*flags, "-DALT"), self.command(*flags, "-UALT"), self.command(*flags, "-DALT", "-w"))
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        definitions = {u: lines[d] for u, name, d, _ in self.rows("macro_uses") if name in ("ABI", "T")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        deps = self.rows("macro_dependencies")
        members = set(self.membership())
        affected = ("p", "mixed", "cb", "FP", "after", "table", "init")
        for unit, _, flag in self.rows("compilation_args"):
            if flag not in ("-DALT", "-UALT"):
                continue
            abi = 2 if flag == "-DALT" else 5
            self.assertCountEqual([(decls[n], definitions[u], role) for n, u, role in deps
                                   if n in decls and (unit, n) in members],
                                  [(name, line, "Partial") for name in affected for line in (abi, abi + 1)]
                                  + [("plain", abi + 1, "Partial")])
            for n, text in written.items():
                if (unit, n) not in members:
                    continue
                wanted = []
                if text == "int":
                    wanted = [(abi + 1, "Full")]
                elif "ms_abi" in text:
                    wanted = [(abi, "Partial"), (abi + 1, "Partial")]
                elif "int" in text:
                    wanted = [(abi + 1, "Partial")]
                self.assertCountEqual([(definitions[u], role) for node, u, role in deps if node == n],
                                      wanted, (flag, lines[n], text))

    def test_macro_function_convention_ownership(self):
        self.source.write_text("""\
#define ABI __attribute__((ms_abi))
#define NR __attribute__((noreturn))
#define NB __attribute__((nonblocking))
#define FAST __attribute__((fastcall))
#define SYS __attribute__((sysv_abi))
#define DECL __attribute__((cdecl))
#define VEC vector_size(16)
#define ATTR ms_abi
#define FLAG unused
int NB *p;
int ABI *q;
int NR *control;
void f(int ABI x, int NB y);
void ABI g(void), *r;
ABI void aa(void) NR;
void bb(void) ABI NR;
NR void cc(void) ABI;
void dd(void) NR ABI;
void e(void) FAST;
void h(void) FAST NR;
void i(void) SYS NR;
void j(void) DECL NR;
void mixed(void) __attribute__((FLAG, ATTR, noreturn));
int __attribute__((ATTR, VEC)) *v;
typedef void Task(void);
typedef void (*FP)(void);
Task plain ABI;
FP ptr ABI;
FP combined ABI NR;
void use(FP cb ABI);
void takes(FP arg ABI NR);
void bad(ABI int *a, NB int *b, int c);
#if __has_attribute(preserve_none)
#define KEEP __attribute__((preserve_none))
int KEEP *ignored;
void preserve(void) KEEP NR;
#endif
""")
        self.extract(self.command("-std=c17", "--target=x86_64-unknown-linux-gnu"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        # Clang ignores these attributes on the types. The declarations
        # still contain the invocations, including the shared `ABI` on `r`.
        ignored = {"p": "NB", "q": "ABI", "control": "NR", "x": "ABI", "y": "NB", "r": "ABI", "e": "FAST"}
        self.assertCountEqual([(decls[n], names[u], role) for n, u, role in deps if decls.get(n) in ignored],
                              [(name, macro, "Partial") for name, macro in ignored.items()])
        self.assertEqual({lines[n] for n, text in written.items() if "ms_abi" in text},
                         {14, 15, 16, 17, 18, 23, 27, 28, 29, 30, 31})
        for n, text in written.items():
            line = lines[n]
            expected = []
            if "ms_abi" in text:
                expected.append("ATTR" if line == 23 else "ABI")
            if "noreturn" in text and line != 23:
                expected.append("NR")
            if "vector_size" in text:
                expected.append("VEC")
            if text != "void" and line in (21, 22, 36):
                expected.append({21: "SYS", 22: "DECL", 36: "KEEP"}[line])
            self.assertCountEqual([(names[u], role) for node, u, role in deps if node == n],
                                  [(name, "Partial") for name in expected], (line, text))

    def test_macro_inner_calling_conventions(self):
        self.source.write_text("""\
#define ABI __attribute__((ms_abi))
#define NR __attribute__((noreturn))
#define FAST __attribute__((fastcall))
typedef void (*FP)(void);
FP first NR ABI;
FP other ABI NR;
void (ABI *p)(void);
void (*q)(void) ABI;
void (*r)(void);
void (ABI *factory(int))(void);
void call(void (ABI *cb)(void));
int n = sizeof(void (ABI *)(void));
int m = sizeof(void (FAST *)(void));
void (FAST *ignored)(void);
void (ABI *table[2])(void);
void (ABI *both(int))(void) NR;
void (NR *one(int))(void) ABI;
void (ABI *wrapped(int))(short);
FP both_cb NR ABI, control;
int cast(void) { return ((void (ABI *)(void))0) == 0; }
""")
        self.extract(self.command("-std=c17", "--target=x86_64-unknown-linux-gnu"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        # Clang can give the same declarator both a plain function type
        # and a type with `ms_abi`. Only the latter should use `ABI`.
        self.assertEqual({lines[n] for n, text in written.items() if "ms_abi" in text},
                         {5, 6, 7, 8, 10, 11, 12, 15, 16, 17, 18, 19, 20})
        plain = {lines[n] for n, text in written.items() if text == "void (void)"}
        self.assertLessEqual({7, 9, 10, 11, 12, 13, 14}, plain)
        for n, text in written.items():
            expected = []
            if "ms_abi" in text:
                expected.append(("ABI", "Partial"))
            if "noreturn" in text:
                expected.append(("NR", "Partial"))
            self.assertCountEqual([(names[u], role) for node, u, role in deps if node == n],
                                  expected, (lines[n], text))

    def test_macro_leading_function_attributes_in_type_operands(self):
        self.source.write_text("""\
#define ABI __attribute__((ms_abi))
#define NR __attribute__((noreturn))
#define FAST __attribute__((fastcall))
#define FLAG __attribute__((unused))
int n = sizeof(ABI void (*)(void));
void f(void) { (void)(NR void (*)(void))0; }
int x = sizeof(void (ABI *)(void));
int y = sizeof(void ABI (*)(int));
int z = sizeof(void (*)(int));
int v = sizeof(ABI const int (*)(int));
int a = sizeof(ABI NR void (*)(void));
int b = sizeof(NR ABI void (*)(void));
int c = sizeof(FAST void (*)(void));
int d = sizeof(FLAG ABI void (*)(void));
int e = sizeof(ABI FLAG void (*)(void));
int s = sizeof(ABI void (*)(int)) + sizeof(void (*)(int));
int p = sizeof(ABI void (*)(NR void (*)(int)));
int q = sizeof(NR void (*)(ABI void (*)(int)));
int r = sizeof(ABI void (*)(void (*)(int)));
int t = sizeof(void (*)(ABI void (*)(int)));
int u = sizeof(ABI void (*(*)(int))(short));
void g(void) { (void)(ABI void (*)(int))0; }
#define Q const
int w = sizeof(ABI Q int (*)(int));
int i = sizeof(Q ABI int (*)(int));
int l = sizeof(ABI void (*)(ABI void (*)(int)));
""")
        self.extract(self.command("-std=c17", "--target=x86_64-unknown-linux-gnu"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        locs = {n: (int(line), int(col)) for n, _, line, col, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        # Clang starts the types in the first `sizeof` and the cast
        # in `f` at `void`. Each leading attribute belongs to the
        # function type even though it precedes the range in `locations`.
        self.assertIn((5, 20), {locs[n] for n, text in written.items() if "ms_abi" in text})
        self.assertIn((6, 26), {locs[n] for n, text in written.items() if "noreturn" in text})
        self.assertEqual({locs[n][0] for n, text in written.items() if "ms_abi" in text},
                         {5, 7, 8, 10, 11, 12, 14, 15, 16, 17, 18, 19, 20, 21, 22, 24, 25, 26})
        for n, text in written.items():
            line, col = locs[n]
            expected = ["ABI"] * text.count("ms_abi") + ["NR"] * text.count("noreturn")
            if line in (24, 25) and "const" in text:
                expected.append("Q")
            self.assertCountEqual([(names[u], role) for node, u, role in deps if node == n],
                                  [(name, "Partial") for name in expected], (locs[n], text))
            if line == 26 and "ms_abi" in text:
                self.assertCountEqual([locs[u][1] for node, u, _ in deps if node == n],
                                      [16, 29] if col == 20 else [29], text)

    def test_macro_array_and_block_typedef_conventions(self):
        self.source.write_text("""\
#define ABI __attribute__((ms_abi))
#define FAST __attribute__((fastcall))
#define NR __attribute__((noreturn))
typedef void (*Table[2])(void);
Table table ABI, plain;
typedef void (^Block)(void);
Block b ABI, other;
typedef Block Groups[2][3];
Groups groups ABI;
typedef Table Both[3];
Both both ABI;
typedef Both *Point;
Point pointer ABI;
Table reversed, last ABI;
Block b2 FAST;
Table ignored FAST;
typedef void (*Task)(void);
Task p ABI;
int a = sizeof(ABI Table);
int b1 = sizeof(ABI Block);
int c = sizeof(ABI Groups);
int d = sizeof(ABI Both);
int e = sizeof(Table ABI);
Block mixed ABI NR;
Block swapped NR ABI;
Table combo ABI NR;
Table reverse NR ABI;
#define NAME Table
#define ALL ABI Table
int p1 = sizeof(ABI NAME);
int p2 = sizeof(ALL);
int p3 = sizeof(FAST NAME);
ABI NAME n1;
""")
        self.extract(self.command("-std=c17", "-fblocks", "--target=x86_64-unknown-linux-gnu"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        self.assertEqual({lines[n] for n, text in written.items() if "ms_abi" in text},
                         {5, 7, 9, 11, 13, 14, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 30, 31, 33})
        for n, text in written.items():
            expected = []
            if "ms_abi" in text:
                expected.append(("ABI", "Partial"))
            if "noreturn" in text:
                expected.append(("NR", "Partial"))
            # `NAME` supplies only the typedef in `sizeof(ABI NAME)`.
            # In `sizeof(ALL)`, one expansion supplies the whole type.
            if text != "int":
                if lines[n] in (30, 32, 33):
                    expected.append(("NAME", "Partial" if "ms_abi" in text else "Full"))
                if lines[n] == 31:
                    expected.append(("ALL", "Full"))
            self.assertCountEqual([(names[u], role) for node, u, role in deps if node == n],
                                  expected, (lines[n], text))
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        controls = {"table", "plain", "b", "other", "reversed", "last"}
        self.assertCountEqual([(decls[n], names[u], role) for n, u, role in deps if decls.get(n) in controls],
                              [(name, "ABI", "Partial") for name in ("table", "b", "last")])

    def test_macro_function_attributes_before_atomic_type(self):
        self.source.write_text("""\
#define ABI __attribute__((ms_abi))
#define NR __attribute__((noreturn))
#define A _Atomic
int n = sizeof(ABI _Atomic(int) *(*)(int));
int m = sizeof(ABI int *(*)(int));
int a = sizeof(_Atomic(int) *(*)(int));
int k = sizeof(NR _Atomic(int) *(*)(int));
void cast(void) { (void)(ABI _Atomic(int) *(*)(int))0; }
void f(void) { (void)(NR _Atomic(int) *(*)(int))0; }
int l = sizeof(_Atomic(int) ABI *(*)(int));
int p = sizeof(ABI __typeof__(int) *(*)(int));
int q = sizeof(ABI __typeof__(0) *(*)(int));
int r = sizeof(ABI A(int) *(*)(int));
int s = sizeof(NR A int *(*)(int));
""")
        self.extract(self.command("-std=c17", "--target=x86_64-unknown-linux-gnu"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        self.assertEqual({lines[n] for n, text in written.items() if "ms_abi" in text}, {4, 5, 8, 10, 11, 12, 13})
        self.assertEqual({lines[n] for n, text in written.items() if "noreturn" in text}, {7, 9, 14})
        for n, text in written.items():
            expected = []
            if "ms_abi" in text:
                expected.append("ABI")
            if "noreturn" in text:
                expected.append("NR")
            if lines[n] in (13, 14) and "_Atomic" in text:
                expected.append("A")
            self.assertCountEqual([(names[u], role) for node, u, role in deps if node == n],
                                  [(name, "Partial") for name in expected], (lines[n], text))

    def test_empty_macro_between_type_components(self):
        self.source.write_text("""\
#define ABI __attribute__((ms_abi))
#define NR __attribute__((noreturn))
#define EMPTY
#define T void
#define ALL(x) ABI x T (*)(void)
#define OPEN __attribute__((
#define CLOSE ))
#define ARG(x) sizeof(ABI x void (*)(void))
int s1 = sizeof(ABI EMPTY void (*)(void));
int s2 = sizeof(void ABI EMPTY (*)(void));
int s3 = sizeof(ABI void EMPTY (*)(void));
int s4 = sizeof(ABI EMPTY NR void (*)(void));
int s5 = sizeof(ABI NR EMPTY void (*)(void));
int s6 = sizeof(EMPTY ABI void (*)(void));
int s7 = sizeof(ABI EMPTY T (*)(void));
int s8 = sizeof(ALL(EMPTY));
int s9 = ARG(EMPTY);
int s10 = sizeof(NR EMPTY void (*)(void));
ABI EMPTY void (*declaration)(void);
void ABI EMPTY (*control)(void);
void (*last)(void) EMPTY ABI;
void (*other)(void) ABI EMPTY;
typedef void (*FP)(void);
int s11 = sizeof(ABI EMPTY FP);
int s12 = sizeof(FP EMPTY ABI);
#define Q const
#define U unsigned
#define IGN __attribute__((unused))
int q1 = sizeof(Q EMPTY int *);
int q2 = sizeof(const EMPTY int *);
int q3 = sizeof(U EMPTY int *);
int q4 = sizeof(unsigned EMPTY int *);
int q5 = sizeof(ABI EMPTY IGN void (*)(void));
int q6 = sizeof(OPEN ms_abi CLOSE EMPTY void (*)(void));
void (*left)(void) EMPTY, (*right)(void) ABI;
#define WRAPPED ABI EMPTY void (*)(void)
int r1 = sizeof(WRAPPED);
#define ID(x) x
int r2 = sizeof(ABI ID(EMPTY) void (*)(void));
int r3 = sizeof(EMPTY Q int *);
int r4 = sizeof(Q EMPTY IGN int *);
int r5 = sizeof(ABI EMPTY _Atomic(int) *(*)(int));
""")
        self.extract(self.command("-std=c17", "--target=x86_64-unknown-linux-gnu"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        deps = self.rows("macro_dependencies")
        # An empty expansion counts only between tokens of the same
        # type. A separate declaration, an ignored attribute or the
        # first and last tokens of the type can bound the search.
        covered = set()
        for n, t, _ in self.rows("type_uses"):
            line, text = lines[n], types[t]
            expected = []
            if "ms_abi" in text or "noreturn" in text:
                if "ms_abi" in text:
                    expected.extend([("OPEN", "Partial"), ("CLOSE", "Partial")] if line == 34 else [("ABI", "Partial")])
                if "noreturn" in text:
                    expected.append(("NR", "Partial"))
                if line not in (14, 22, 33, 35):
                    expected.append(("EMPTY", "Invocation"))
                if line == 39:
                    expected.append(("ID", "Invocation"))
            if line in (15, 16) and "void" in text:
                expected.append(("T", "Full" if text == "void" else "Partial"))
            if line in (16, 17, 37) and "void" in text:
                expected.append(({16: "ALL", 17: "ARG", 37: "WRAPPED"}[line], "Full"))
            if "const" in text:
                if line != 30:
                    expected.append(("Q", "Partial"))
                if line in (29, 30):
                    expected.append(("EMPTY", "Invocation"))
            if "unsigned" in text:
                expected.append(("EMPTY", "Invocation"))
                if line == 31:
                    expected.append(("U", "Partial"))
            self.assertCountEqual([(names[u], role) for node, u, role in deps if node == n],
                                  expected, (line, text))
            if expected:
                covered.add(line)
        self.assertEqual(covered, set(range(9, 23)) | {24, 25} | set(range(29, 36)) | {37, 39, 40, 41, 42})

    def test_macro_builtin_type_specifiers(self):
        self.source.write_text("""\
#define U unsigned
#define I int
#define S short
#define L long
#define E
int a = sizeof(U int *);
int b = sizeof(U I *);
int c = sizeof(unsigned I *);
int d = sizeof(S int);
int e = sizeof(int S);
int f = sizeof(L double);
int g = sizeof(L L int);
int h = sizeof(int U *);
int i = sizeof(U E int *);
int j = sizeof(U E L *);
U int *p;
int U *q;
U I *r;
I U *s;
int fn(U int, U I, I U);
int p1 = sizeof(L unsigned int);
int p2 = sizeof(U long *);
int p3 = sizeof(U int L);
int p4 = sizeof(U E E int);
#define Q const
int p5 = sizeof(U Q int *);
#define STORAGE static
U STORAGE int *x;
U int *first, *second;
U Q I *third;
I Q U *fourth;
#define BUILTIN unsigned int
BUILTIN *ptr;
int p6 = sizeof(U E Q int *);
""")
        self.extract(self.command("-std=c17"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        locs = {n: (int(line), int(col)) for n, _, line, col, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        deps = self.rows("macro_dependencies")
        # The scalar and pointer share the sign and width. A qualifier
        # such as `Q` belongs only to the pointer to the qualified type.
        groups = {6: "U", 7: "UI", 8: "I", 9: "S", 10: "S", 11: "L", 12: "LL", 13: "U", 14: "UE",
                  15: "UEL", 16: "U", 17: "U", 18: "UI", 19: "IU", 21: "L", 22: "U", 23: "UL",
                  24: "UEE", 26: "U", 28: "U", 29: "U", 30: "UI", 31: "IU", 34: "U"}
        covered = set()
        for n, t, _ in self.rows("type_uses"):
            line, col = locs[n]
            text = types[t]
            expected = []
            if text != "int":
                covered.add(line)
                if line == 33:
                    expected.append(("BUILTIN", "Partial" if "*" in text else "Full"))
                else:
                    if line == 20:
                        group = {1: "UUIIU", 10: "U", 15: "UI", 20: "IU"}[col]
                    else:
                        group = groups[line]
                    if "const" in text:
                        group += "QE" if line == 34 else "Q"
                    expected.extend((name, "Invocation" if name == "E" else "Partial") for name in group)
            self.assertCountEqual([(names[u], role) for node, u, role in deps if node == n],
                                  expected, (locs[n], text))
        self.assertEqual(covered, groups.keys() | {20, 33})
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        self.assertCountEqual([(names[u], role) for n, u, role in deps if decls.get(n) == "x"],
                              [("U", "Partial"), ("STORAGE", "Partial")])

    def test_macro_parameter_lists_in_type_operands(self):
        self.source.write_text('#include "factory.h"\n')
        (self.root / "factory.h").write_text("""\
#ifdef ALT
#define ABI __attribute__((ms_abi))
#define T int
#define U short
#else
#define ABI __attribute__((ms_abi))
#define T int
#define U short
#endif
int a = sizeof(void (ABI *(*)(T))(U));
int b = sizeof(void (*(ABI *)(T))(U));
int c = sizeof(void (*(*)(T))(U));
#define E
#define SEP ,
int d = sizeof(void (*(*)(T E SEP long))(U));
int e = sizeof(void (*(*)(T))(U E SEP long));
int f(void) { return ((void (*(*)(T E SEP long))(U))0) == 0; }
int g = sizeof(ABI void (*(*)(T))(U));
""")
        flags = ("-std=c17", "--target=x86_64-unknown-linux-gnu")
        self.extract(self.command(*flags, "-DALT"), self.command(*flags, "-UALT"), self.command(*flags, "-DALT", "-w"))
        locs = {n: (int(line), int(col)) for n, _, line, col, *_ in self.rows("locations")}
        definitions = {u: locs[d][0] for u, name, d, _ in self.rows("macro_uses") if d in locs}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses") if locs[n][1] > 1}
        deps = self.rows("macro_dependencies")
        members = set(self.membership())
        variants = {}
        for unit, _, flag in self.rows("compilation_args"):
            if flag not in ("-DALT", "-UALT"):
                continue
            abi = 2 if flag == "-DALT" else 6
            nodes = {n for n in written if (unit, n) in members}
            self.assertEqual(variants.setdefault(flag, nodes), nodes)
            self.assertEqual({locs[n][0] for n in nodes if written[n] == "void (*)(short)"}, {11, 12, 15, 17, 18})
            self.assertEqual({locs[n][0] for n in nodes if "ms_abi" in written[n]}, {10, 11, 18})
            for name in ("int", "short"):
                self.assertEqual({locs[n][0] for n in nodes if written[n] == name}, {10, 11, 12, 15, 16, 17, 18})
            # The pointer returned by the function in `sizeof` on
            # line 12 spans both lists. Only `U` supplies its type.
            returned = {n for n in nodes if locs[n] == (12, 16) and written[n] == "void (*)(short)"}
            self.assertCountEqual([(definitions[u], role) for node, u, role in deps if node in returned],
                                  [(abi + 2, "Partial")])
            for n in nodes:
                text = written[n]
                expected = []
                if "ms_abi" in text:
                    expected.append((abi, "Partial"))
                if "int" in text:
                    expected.append((abi + 1, "Full" if text == "int" else "Partial"))
                if "short" in text:
                    expected.append((abi + 2, "Full" if text == "short" else "Partial"))
                # The list with a second parameter of type `long`
                # contains both `SEP` and `E`. Moving that list to the
                # returned function makes both macros part of its type.
                if ", long" in text:
                    expected.extend([(13, "Invocation"), (14, "Partial")])
                self.assertCountEqual([(definitions[u], role) for node, u, role in deps if node == n],
                                      expected, (flag, locs[n], text))
        self.assertEqual(variants.keys(), {"-DALT", "-UALT"})
        self.assertTrue(variants["-DALT"].isdisjoint(variants["-UALT"]))

    def test_macro_calling_convention_target(self):
        self.source.write_text("""\
#define ABI __attribute__((ms_abi))
#define FAST __attribute__((fastcall))
#define NR __attribute__((noreturn))
void win(void) ABI NR;
void fast(void) FAST NR;
""")
        self.extract(self.command("-std=c17", "--target=i386-unknown-linux-gnu"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        deps = self.rows("macro_dependencies")
        # On 32-bit x86 Linux Clang accepts `fastcall` and ignores
        # `ms_abi`. Both declarations still have the `noreturn` flag.
        functions = {n: lines[n] for n, t, _ in self.rows("type_uses") if types[t] != "void"}
        self.assertEqual(set(functions.values()), {4, 5})
        for n, line in functions.items():
            expected = ["NR"] if line == 4 else ["FAST", "NR"]
            self.assertCountEqual([(names[u], role) for node, u, role in deps if node == n],
                                  [(name, "Partial") for name in expected], line)

    def test_macro_factory_parameter_lists(self):
        self.source.write_text("""\
#define T int
#define U short
#define V long
#define SEP ,
#define E
#define K
#define ID(x) x
#define PARAM(empty) T empty SEP int
#define WHOLE(x) void (*whole(T x SEP int))(U)
void (*factory(T))(U);
void (*plain(T))(short);
void (*comma(T SEP int))(U);
void (*empty(int E, int))(U);
void (*forward(ID(T E), int))(U);
void (*sub(PARAM(E)))(U);
WHOLE(E);
void (*(*multi(T E SEP int))(U K SEP short))(V);
void (*cb(void (*inner)(T SEP int)))(U);
void (*other(T))(U E SEP short);
""")
        self.extract(self.command("-std=c17"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        locs = {n: (int(line), int(col)) for n, _, line, col, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([(locs[n], names[u], role) for n, u, role in deps
                               if written.get(n) in ("short", "int") and locs[n][0] <= 12],
                              [((10, 16), "T", "Full"), ((10, 20), "U", "Full"), ((11, 14), "T", "Full"),
                               ((12, 14), "T", "Full"), ((12, 26), "U", "Full")])
        # Only the complete factory type includes both parameter
        # lists. Each returned pointer and function keeps the macros
        # of its own list, including any separators and empty uses.
        outer = {10: "T", 11: "T", 12: "T SEP", 13: "E", 14: "T ID E", 15: "PARAM T E SEP",
                 16: "T E SEP", 17: "T E SEP", 18: "T SEP", 19: "T"}
        self.assertEqual({locs[n][0] for n, text in written.items() if "(int" in text}, outer.keys())
        for text in ("void (*)(short)", "void (short)"):
            self.assertEqual({locs[n][0] for n, kind in written.items() if kind == text},
                             {10, 11, 12, 13, 14, 15, 16, 18})
        for n, text in written.items():
            if "(" not in text:
                continue
            line = locs[n][0]
            wanted = outer[line].split() if "int" in text else []
            if "short" in text and line != 11:
                wanted.append("U")
                if line in (17, 19):
                    wanted.extend(["SEP", "K" if line == 17 else "E"])
            if "long" in text:
                wanted.append("V")
            if line == 17:
                self.assertCountEqual([locs[u][1] for node, u, _ in deps if node == n and names[u] == "SEP"],
                                      ([20] if "int" in text else []) + ([34] if "short" in text else []), text)
            expected = [(name, "Invocation" if name in ("E", "K") else "Partial") for name in wanted]
            if line == 16:
                expected.append(("WHOLE", "Full"))
            self.assertCountEqual([(names[u], role) for node, u, role in deps if node == n], expected, (line, text))

    def test_macro_target_function_attributes(self):
        self.source.write_text("""\
#define SAVE __attribute__((no_caller_saved_registers))
#define KEEP no_caller_saved_registers
#define COUNT 1
#define REG __attribute__((regparm(COUNT)))
#define ABI __attribute__((ms_abi))
#define IGN __attribute__((nothrow))
#define X nothrow
#define CF __attribute__((nocf_check))
#define FN(x) void x(void)
void SAVE a(void);
SAVE void b(void);
void c(void) SAVE;
void IGN d(void);
__attribute__((KEEP, X)) void e(void);
FN(g) REG;
ABI FN(h);
FN(i) ABI;
void CF j(void);
void a(void);
void f(void (*cb)(void) SAVE);
void y(void (*cb)(void) ABI);
void old(cb) void (*cb)(void) SAVE; { cb(); }
""")
        self.extract(self.command("-std=c17", "--target=x86_64-unknown-linux-gnu", "-fcf-protection=none"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        columns = {n: int(col) for n, _, _, col, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        # Clang ignores `nocf_check` when control-flow protection is
        # off. The declaration still contains the invocation of `CF`.
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        self.assertCountEqual([(decls[n], names[u]) for n, u, _ in deps if decls.get(n) in ("d", "j")],
                              [("d", "IGN"), ("j", "CF")])
        expected = {10: ["SAVE"], 11: ["SAVE"], 12: ["SAVE"], 14: ["KEEP"], 15: ["REG", "COUNT", "FN"],
                    16: ["ABI", "FN"], 17: ["ABI", "FN"], 20: ["SAVE"], 21: ["ABI"]}
        self.assertLessEqual(expected.keys(), {lines[n] for n in written if written[n] != "void"})
        for n, text in written.items():
            line = lines[n]
            if text == "void":
                wanted = [("FN", "Full")] if 15 <= line <= 17 else []
            elif line == 22:
                # The callback type follows the list of names in
                # `old(cb)`. Only the separate declaration uses `SAVE`.
                wanted = [("SAVE", "Partial")] if columns[n] == 14 else []
            else:
                wanted = [(name, "Partial") for name in expected.get(line, [])]
            self.assertCountEqual([(names[u], role) for node, u, role in deps if node == n], wanted, (line, text))

    def test_macro_gaps_beside_type_exclusions(self):
        self.source.write_text("""\
#define E
#define F
#define UNUSED __attribute__((unused))
#define NO __attribute__(())
#define ST static
#define ID(x) x
#define D(x) int __attribute__((unused)) x *pd
#define S(x) int static x *st
#define A(x) int __attribute__((aligned(x 16))) *pf
#define G(x) int x __attribute__((unused)) *pg
#define BOTH(x,y) int x UNUSED y *both
#define BETWEEN(x) int NO x UNUSED *between
#define SLOT(x,y) int x __attribute__((aligned(16 y))) *slot
D(E);
int __attribute__((unused)) E *qd;
S(E);
int static E *plain;
A(E);
G(E);
BOTH(E,F);
BETWEEN(E);
SLOT(E,F);
int ID(UNUSED E) *outside;
int ID(E UNUSED) *before;
int ID(ST E) *after;
int ID(E ST) *prior;
int __attribute__((aligned(ID(E 16)))) *inside;
""")
        self.extract()
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        attrs = {a for a, *_ in self.rows("attributes")}
        decls = {n for n, *_ in self.rows("decl_names")}
        deps = self.rows("macro_dependencies")
        wrappers = {14: "D", 16: "S", 18: "A", 19: "G", 20: "BOTH", 21: "BETWEEN", 22: "SLOT"}
        expected = [(line, kind, name, "Full") for line, name in wrappers.items() for kind in ("int", "int *")]
        expected += [(line, "int *", "E", "Invocation") for line in range(14, 27) if line != 18]
        expected.append((20, "int *", "F", "Invocation"))
        self.assertCountEqual([(lines[n], written[n], names[u], role) for n, u, role in deps if n in written], expected)
        self.assertCountEqual([(lines[n], names[u], role) for n, u, role in deps if n in attrs and names[u] in ("E", "F")],
                              [(18, "E", "Invocation"), (22, "F", "Invocation"), (27, "E", "Invocation")])
        self.assertCountEqual([(lines[n], names[u], role) for n, u, role in deps if n in decls and names[u] in ("E", "F")],
                              [(line, "E", "Invocation") for line in range(14, 28)]
                              + [(20, "F", "Invocation"), (22, "F", "Invocation")])

    def test_macro_old_style_parameter_names(self):
        self.source.write_text("""\
#define A a
#define B b
#define C c
#define R int
#define SEP ,
#define PAIR A, B
R old(A, B) int B, A; { return a + b; }
R old2(A SEP B, C) int C; int B; int A; { return c; }
R old3(PAIR) R A; R B; { return a; }
R (*factory(A, B))(R C) R B; R A; { return 0; }
R (parenthesized)(A, B) R A; R B; { return a; }
R (*modern(R A, R B))(R C);
typedef R (*maker(R A))(R B);
R proto(R A, R B[A]);
""")
        self.extract(self.command("-std=c17"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([(lines[n], names[u], role) for n, u, role in deps if n in written and names[u] != "R"],
                              [(8, "SEP", "Partial"), (9, "PAIR", "Partial")] + [(14, "A", "Partial")] * 2)
        self.assertCountEqual([(names[u], role) for n, u, role in deps if decls.get(n) == "old"],
                              [(name, "Partial") for name in ("R", "A", "B", "B", "A")])
        # The signatures of `modern` and `maker` include both
        # parameter lists. The returned pointer and function use
        # only the first `R` and the `R` in the last list.
        columns = {n: int(col) for n, _, _, col, *_ in self.rows("locations")}
        uses = {12: [1, 12, 17, 23], 13: [9, 19, 25]}
        for n, kind in written.items():
            if "(" in kind:
                seen = [(columns[u], role) for node, u, role in deps if node == n and names[u] == "R"]
                if lines[n] in uses:
                    expected = uses[lines[n]]
                    if kind in ("int (*)(int)", "int (int)"):
                        expected = [expected[0], expected[-1]]
                    self.assertCountEqual(seen, [(col, "Partial") for col in expected], (lines[n], kind))
                else:
                    count = {10: 2, 14: 3}.get(lines[n], 1)
                    self.assertCountEqual([role for _, role in seen], ["Partial"] * count, (lines[n], kind))

    def test_empty_macro_next_to_declarator_names(self):
        self.source.write_text("""\
#define E
#define F
#define N name
#define X(x) void foo(int n x)
#define Y(x) int array x [3]
#define BOTH(a,b) int a field b [5]
#define ARG(a,b) void g(int a N b)
#define OUT(x) int v[4] x
#define FIRST(x) int a x [2], b[4]
#define SECOND(x) int aa[2], bb x [4]
#define PREFIX(x) x int z[3]
X(E);
void bar(int n E);
Y(E);
int array2 E [4];
BOTH(E,F);
ARG(E,F);
OUT(E);
FIRST(E);
SECOND(E);
PREFIX(E);
int N F [2];
""")
        self.extract()
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        expected = [(line, "void (int)", "E") for line in (12, 13, 17)]
        expected += [(14, "int[3]", "E"), (15, "int[4]", "E"), (16, "int[5]", "E"), (16, "int[5]", "F"),
                     (17, "void (int)", "F"), (19, "int[2]", "E"), (20, "int[4]", "E"), (22, "int[2]", "F")]
        self.assertCountEqual([(lines[n], written[n], names[u], role) for n, u, role in deps
                               if n in written and names[u] in ("E", "F", "N")],
                              [(*row, "Invocation") for row in expected])
        wrappers = {12: "X", 14: "Y", 16: "BOTH", 17: "ARG", 18: "OUT", 19: "FIRST", 20: "SECOND", 21: "PREFIX"}
        self.assertCountEqual([(n, names[u], role) for n, u, role in deps if n in written and names[u] in wrappers.values()],
                              [(n, wrappers[lines[n]], "Full") for n in written if lines[n] in wrappers])

    def test_macro_bitint_width_and_sign(self):
        self.source.write_text("""\
#define X _BitInt
#define N 17
#define S signed
#define U unsigned
#define Q const
#define W _BitInt(24)
#define ID(x) x
#define EMPTY
#define T int
#define D signed _BitInt(N)
X(24) a;
W b;
_BitInt(N) c;
U X(N + 1) *p, *q;
X((N)) S v;
Q U _BitInt(8) *r;
D all;
ID(S X(N)) wrap;
X(N EMPTY + 1) e;
X(sizeof(U X(N)) + 8) nested;
void f(void) { (void)sizeof(S X(N) *); }
T plain;
""")
        self.extract(self.command("-std=c23"))
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        locs = {n: (int(line), int(col), int(end)) for n, _, line, col, _, end in self.rows("locations")}
        types = dict(self.rows("types"))
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        parts = {
            11: ["X"], 12: ["W"], 13: ["N"], 14: ["U", "X", "N"], 15: ["X", "N", "S"], 16: ["U"],
            17: ["D", "N"], 18: ["S", "X", "N", "ID"], 19: ["X", "N", "EMPTY"],
            20: ["X", "U", "X", "N"], 21: ["S", "X", "N"], 22: ["T"],
        }
        self.assertCountEqual([locs[n][0] for n, kind in written.items() if not kind.startswith("void")],
                              list(parts) + [14] * 3 + [16, 21])
        self.assertCountEqual([locs[n] for n in written if locs[n][0] in (11, 12, 13)],
                              [(11, 1, 1), (12, 1, 1), (13, 1, 7)])
        for n, kind in written.items():
            line = locs[n][0]
            expected = []
            if not kind.startswith("void"):
                for name in parts[line]:
                    role = "Full" if name in ("W", "D", "ID", "T") else "Partial"
                    expected.append((name, "Invocation" if name == "EMPTY" else role))
                if line == 16 and kind.endswith("*"):
                    expected.append(("Q", "Partial"))
            self.assertCountEqual([(names[u], k) for node, u, k in deps if node == n], expected, (line, kind))

    def test_macro_names_in_type_ranges(self):
        self.source.write_text("""\
#define ARR array
#define NAME field
#define FN fn
#define FP callback
#define CB thunk
#define A n
#define B b
#define C c
#define N 4
#define T int
#define P *
#define ALIAS alias
#define DECL(name) int name[N]
int ARR[N];
void FN(int A, int B[A], int (*CB)(int C));
void (*FP)(int A, int B[N], int (*CB)(int C));
struct S { int NAME[N]; };
typedef int ALIAS[N];
int (P fun)(T C);
DECL(more);
void f(T ARR[4]);
int *p, NAME[N];
""")
        self.extract()
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        locs = {n: (int(line), int(col)) for n, _, line, col, *_ in self.rows("locations")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        written = {n for n, *_ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        # Both invocations of `A` in the prototype of `fn` expand to `n`.
        # Only the second invocation supplies the array bound.
        self.assertCountEqual([locs[u] for n, u, _ in deps if n in written and names[u] == "A"], [(15, 22)] * 2)
        expected = [(line, "N", "Partial") for line in (14, 16, 16, 16, 16, 17, 18, 20, 22)]
        expected += [(15, "A", "Partial")] * 2
        expected += [(19, name, "Partial") for name in ("P", "T")] * 3
        expected += [(19, "T", "Full"), (20, "DECL", "Full"), (20, "DECL", "Full"),
                     (21, "T", "Full"), (21, "T", "Partial"), (21, "T", "Partial")]
        self.assertCountEqual([(locs[n][0], names[u], role) for n, u, role in deps if n in written], expected)
        for owner, macro in (("array", "ARR"), ("fn", "FN"), ("callback", "FP"), ("thunk", "CB"),
                             ("n", "A"), ("b", "B"), ("field", "NAME"), ("alias", "ALIAS")):
            self.assertTrue(any(decls.get(n) == owner and names[u] == macro for n, u, _ in deps), owner)

    def test_macro_written_type_reuse(self):
        self.source.write_text('#include "types.h"\n')
        (self.root / "types.h").write_text("""\
#ifdef ALT
#define SIZE 16
#define N 17
#else
#define SIZE 16
#define N 17
#endif
extern int __attribute__((vector_size(SIZE))) a, b;
extern _BitInt(N) x, *y;
extern int plain;
extern int ((v)) __attribute__((vector_size(SIZE))), sibling;
#ifdef ALT
#define E
#else
#define E
#endif
#define GAP(x) int __attribute__((unused)) x *gap
GAP(E);
#ifdef ALT
#define NR __attribute__((noreturn))
#else
#define NR __attribute__((noreturn))
#endif
void stop(void) NR;
""")
        self.extract(self.command("-std=c23", "-DALT"), self.command("-std=c23", "-UALT"),
                     self.command("-std=c23", "-DALT", "-w"))
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        definitions = {u: lines[d] for u, name, d, _ in self.rows("macro_uses")
                       if name in ("SIZE", "N", "E", "GAP", "NR")}
        written = {n for n, *_ in self.rows("type_uses")}
        # Each vector has a scalar element. The two equivalent builds
        # with `-DALT` share the element facts. The element in `((v))`
        # also has two pairs of parentheses.
        self.assertCountEqual([lines[n] for n in written], [8] * 8 + [9] * 6 + [10] + [11] * 9 + [18] * 4 + [24] * 4)
        members = set(self.membership())
        deps = self.rows("macro_dependencies")
        for unit, _, flag in self.rows("compilation_args"):
            if flag in ("-DALT", "-UALT"):
                line = 2 if flag == "-DALT" else 5
                self.assertCountEqual([(lines[n], definitions[u], role) for n, u, role in deps
                                       if n in written and (unit, n) in members],
                                      [(8, line, "Partial")] * 2 + [(9, line + 1, "Partial")] * 3
                                      + [(11, line, "Partial"), (18, 17, "Full"), (18, 17, "Full"),
                                         (18, 13 if flag == "-DALT" else 15, "Invocation"),
                                         (24, 20 if flag == "-DALT" else 22, "Partial")])

    def test_macro_complex_declarators(self):
        self.source.write_text("""\
#define C _Complex
#define Q const
#define D double
C long *a, *b;
Q C long *c, *d;
C long table[2], *tail;
C long fun(void);
C _Atomic D *x;
_Atomic C D *y;
C D _Atomic *z;
C long (*fp)(void);
""")
        self.extract()
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        types = dict(self.rows("types"))
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([lines[n] for n in written], [4, 4, 5, 5, 6, 6, 7] + [8, 9, 10, 11] * 3)
        for n, kind in written.items():
            expected = [("C", "Partial")]
            if kind.startswith("const"):
                expected.append(("Q", "Partial"))
            if "double" in kind:
                expected.append(("D", "Partial"))
            self.assertCountEqual([(names[u], k) for node, u, k in deps if node == n], expected, (lines[n], kind))

    def test_macro_modifiers_on_complex_types(self):
        self.source.write_text("""\
#define C _Complex
#define D double
#define Q const
#define CD _Complex double
#define U unsigned
#define L long
#define I int
#define ULI unsigned long int
Q C D *c;
Q D C *d;
Q CD *both;
D *real;
C long D *l;
long D C *r;
D _Complex *z;
U L I *s;
L D *v;
ULI *w;
C Q D *cq;
Q C L D *cd;
Q L D C *dc;
Q L C D *lc;
U C L I *uci;
U L L *w2;
""")
        self.extract()
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        types = dict(self.rows("types"))
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        written = {n: types[t] for n, t, _ in self.rows("type_uses")}
        deps = self.rows("macro_dependencies")
        modifiers = {
            9: ["C", "D"], 10: ["D", "C"], 11: ["CD"], 12: ["D"],
            13: ["C", "D"], 14: ["D", "C"], 15: ["D"], 16: ["U", "L", "I"],
            17: ["L", "D"], 18: ["ULI"], 19: ["C", "D"], 20: ["C", "L", "D"],
            21: ["L", "D", "C"], 22: ["L", "C", "D"], 23: ["U", "C", "L", "I"], 24: ["U", "L", "L"],
        }
        self.assertCountEqual([(lines[n], kind.endswith("*")) for n, kind in written.items()],
                              [(line, pointer) for line in modifiers for pointer in (True, False)])
        for n, kind in written.items():
            line = lines[n]
            pointer = kind.endswith("*")
            role = "Full" if not pointer and line in (11, 12, 18) else "Partial"
            expected = [(name, role) for name in modifiers[line]]
            if pointer and line in (9, 10, 11, 19, 20, 21, 22):
                expected.append(("Q", "Partial"))
            self.assertCountEqual([(names[u], k) for node, u, k in deps if node == n], expected, (line, kind))

    def test_alignment_macro_ownership(self):
        for standard, alignment in [("c17", "_Alignas"), ("c23", "alignas")]:
            with self.subTest(standard=standard):
                self.source.write_text(f"""\
#define SIZE 16
#define A {alignment}
#define FULL {alignment}(SIZE)
#define GNU aligned
#define T long
#define V volatile
#define E
{alignment}(SIZE) int a;
A(SIZE) int b;
FULL int c;
__attribute__((aligned(SIZE))) int d;
__attribute__((GNU(SIZE))) int e;
{alignment}(16) int f;
int {alignment}(SIZE E) *p, *q;
int {alignment}(T) *r;
int {alignment}(V int *) *s;
int __attribute__((aligned(sizeof(V int *)))) *u;
int {alignment}(SIZE) {alignment}(16) *w;
""")
                self.extract(self.command(f"-std={standard}"))
                names = {u: name for u, name, *_ in self.rows("macro_uses")}
                owners = {v: name for v, name, *_ in self.rows("variables")}
                attrs = {a: owners[v] for a, v, *_ in self.rows("attributes")}
                deps = self.rows("macro_dependencies")
                expected = [(v, "SIZE", "Partial") for v in ("a", "b", "c", "d", "e", "p", "q", "w")]
                expected += [("b", "A", "Partial"), ("c", "FULL", "Full"), ("e", "GNU", "Partial"),
                             ("p", "E", "Invocation"), ("q", "E", "Invocation"), ("r", "T", "Partial"),
                             ("s", "V", "Partial"), ("u", "V", "Partial")]
                self.assertCountEqual([(attrs[n], names[u], role) for n, u, role in deps if n in attrs], expected)
                decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
                self.assertCountEqual([(decls[n], names[u], role) for n, u, role in deps if n in decls],
                                      [(v, m, "Partial" if m == "FULL" else k) for v, m, k in expected])
                locs = {n: (int(line), int(col), int(end)) for n, _, line, col, _, end in self.rows("locations")}
                self.assertCountEqual([locs[a] for a, v in attrs.items() if v in ("a", "b", "c")],
                                      [(8, 1, len(alignment)), (9, 1, 1), (10, 1, 4)])
                types = dict(self.rows("types"))
                written = {n: types[t] for n, t, _ in self.rows("type_uses")}
                self.assertCountEqual([(locs[n][0], written[n], names[u], role) for n, u, role in deps if n in written],
                                      [(15, "long", "T", "Full"), (16, "volatile int *", "V", "Partial"),
                                       (17, "volatile int *", "V", "Partial")])
                args = {e: attrs[a] for a, _, e in self.rows("attribute_arg_exprs")}
                self.assertCountEqual([(args[n], names[u], role) for n, u, role in deps if n in args],
                                      [(v, "SIZE", "Full") for v in ("a", "b", "c", "d", "e", "p", "q", "w")]
                                      + [("c", "FULL", "Full"), ("u", "V", "Partial")])

    def test_macro_qualifiers_in_reused_declarations(self):
        self.source.write_text('#include "types.h"\n')
        (self.root / "types.h").write_text("""\
#ifdef ALT
#define Q const
#define SIZE 16
#else
#define Q const
#define SIZE 16
#endif
#define C _Complex
extern Q int *a, *b;
extern Q C long *l, *r;
extern Q _Alignas(SIZE) _Atomic(int) *atomic;
extern int *other;
""")
        self.extract(self.command("-DALT"), self.command("-UALT"), self.command("-DALT", "-w"))
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        definitions = {u: lines[d] for u, name, d, _ in self.rows("macro_uses") if name in ("Q", "SIZE", "C")}
        attrs = {a for a, *_ in self.rows("attributes")}
        self.assertEqual(len(attrs), 2)
        types = dict(self.rows("types"))
        pointers = {n: types[t] for n, t, _ in self.rows("type_uses") if types[t].endswith("*")}
        self.assertCountEqual(pointers.values(), ["const int *", "const _Complex long *"] * 4
                              + ["const _Atomic(int) *"] * 2 + ["int *"])
        members = set(self.membership())
        deps = self.rows("macro_dependencies")
        for unit, _, flag in self.rows("compilation_args"):
            if flag in ("-DALT", "-UALT"):
                line = 2 if flag == "-DALT" else 5
                self.assertCountEqual([(definitions[u], role) for n, u, role in deps
                                       if n in attrs and (unit, n) in members], [(line + 1, "Partial")])
                self.assertCountEqual([(pointers[n], definitions[u], role) for n, u, role in deps
                                       if n in pointers and (unit, n) in members],
                                      [("const int *", line, "Partial")] * 2
                                      + [("const _Complex long *", line, "Partial")] * 2
                                      + [("const _Complex long *", 8, "Partial")] * 2
                                      + [("const _Atomic(int) *", line, "Partial")])

    def test_macro_ranges_of_atomic_qualifiers(self):
        self.source.write_text("""\
#define A _Atomic
#define T int
A T x;
T A y;
A(T) z;
int size(void) { return sizeof(A T); }
#define AT _Atomic int
AT u;
int more(void) { return sizeof(AT); }
T * A ptr;
A T *ptr2;
A T p, *q;
A const T r;
T * const A s;
""")
        self.extract()
        types = dict(self.rows("types"))
        locs = {n: (int(line), int(col), int(end)) for n, _, line, col, _, end in self.rows("locations")}
        uses = {u: name for u, name, *_ in self.rows("macro_uses")}
        deps = self.rows("macro_dependencies")
        atomic = []
        for n, t, _ in self.rows("type_uses"):
            line, col, end = locs[n]
            if line in (6, 9) and col < 20:
                continue
            if line in (8, 9):
                expected = [("AT", "Full")]
            elif types[t] == "int":
                expected = [("T", "Full")]
            elif types[t] == "int *":
                expected = [("T", "Partial")]
            else:
                expected = [("A", "Partial"), ("T", "Partial")]
            self.assertCountEqual([(uses[u], k) for e, u, k in deps if e == n], expected, (types[t], locs[n]))
            if "_Atomic" in types[t]:
                atomic.append((line, col, end))
        self.assertCountEqual(atomic, [(3, 1, 3), (4, 1, 3), (5, 1, 4), (6, 32, 34),
                                      (8, 1, 2), (9, 32, 33), (10, 1, 5), (11, 1, 5), (11, 1, 3),
                                      (12, 1, 3), (12, 1, 3), (12, 1, 8), (13, 1, 9), (14, 1, 11)])

    def test_macro_annotations_on_tags_and_enumerators(self):
        self.source.write_text("""\
#define UNUSED __attribute__((unused))
#define EMPTY
#define PACKED __attribute__((packed))
extern struct S UNUSED x;
void f(struct B EMPTY, int);
enum E { X EMPTY };
enum F { Y EMPTY, Z };
struct S { int field; };
struct C { int member; } PACKED;
struct D { int other; } PACKED item;
struct Forward EMPTY;
enum Many { First EMPTY, Last EMPTY };
""")
        self.extract()
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        uses = {u: name for u, name, *_ in self.rows("macro_uses")}
        params = {n: i for n, _, i, *_ in self.rows("param_decls")}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([(params[n], uses[u], k) for n, u, k in deps if n in params],
                              [("0", "EMPTY", "Invocation")])
        self.assertCountEqual([(decls[n], uses[u], k) for n, u, k in deps if n in decls],
                              [("x", "UNUSED", "Partial")]
                              + [(name, "PACKED", "Partial") for name in ("C", "D", "item")]
                              + [(name, "EMPTY", "Invocation") for name in
                                 ("f", "E", "X", "F", "Y", "Forward", "Many", "Many", "First", "Last")])
        cols = {n: int(col) for n, _, _, col, *_ in self.rows("locations")}
        self.assertCountEqual([(decls[n], cols[u]) for n, u, _ in deps if decls.get(n) in ("First", "Last")],
                              [("First", 19), ("Last", 31)])

    def test_macro_forwarding_distinct_arguments_as_one(self):
        self.source.write_text("""\
#define ID(x) x
#define SUM(x, y) ID(x + y)
#define CALL(fn, args) ID(fn args)
#define MEMBER(base, name) ID(base->name)
#define STR "a"
#define COPY(x) ID(x x)
#define TWICE(x) x x
struct S { int v; };
int f(int);
int a = SUM(1, 2);
int b = ID(1 + 2);
int g(void) { return CALL(f, (1)); }
int h(struct S *p) { return MEMBER(p, v); }
const char *c = COPY(STR);
const char *d = ID(TWICE(STR));
""")
        self.extract()
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        exprs = {n for n, kind, _ in self.rows("exprs") if kind in ("Add", "CallExpr", "MemberExpr", "StringLiteral")}
        self.assertCountEqual([(lines[n], names[u], k) for n, u, k in self.rows("macro_dependencies") if n in exprs],
                              [(line, "ID", "Full") for line in range(10, 16)]
                              + [(10, "SUM", "Full"), (12, "CALL", "Full"), (13, "MEMBER", "Full"),
                                 (14, "COPY", "Full"), (14, "STR", "Partial"),
                                 (15, "TWICE", "Full"), (15, "STR", "Partial")])

    def test_macro_copies_in_joined_strings(self):
        self.source.write_text("""\
#define S "a"
#define TWICE(x) x x
#define ID(x) x
#define BOTH "a" "b"
const char *a = TWICE(S);
const char *b = ID(S);
const char *c = ID(TWICE(S));
const char *d = ID(BOTH);
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        literals = {n for n, k, _ in self.rows("exprs") if k == "StringLiteral"}
        self.assertCountEqual([(lines[n], names[u], k) for n, u, k in self.rows("macro_dependencies")
                               if n in literals],
                              [(5, "TWICE", "Full"), (5, "S", "Partial"),
                               (6, "ID", "Full"), (6, "S", "Full"),
                               (7, "ID", "Full"), (7, "TWICE", "Full"), (7, "S", "Partial"),
                               (8, "ID", "Full"), (8, "BOTH", "Full")])

    def test_macro_declarators_and_name_locations(self):
        self.source.write_text("""\
#define T int
T count;
#define N 4
#define PTR *
#define USED __attribute__((used))
int a = N, *b, c;
T PTR p, q;
int keep USED, other;
struct S { T field, array[N], last; };
typedef T Vector[N], Word;
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        declarations = {n: name for n, _, _, _, _, _, name, _ in self.rows("decl_names")}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([(declarations[n], names[u]) for n, u, _ in deps if n in declarations],
                              [("count", "T"), ("a", "N"), ("p", "T"), ("p", "PTR"), ("q", "T"),
                               ("keep", "USED"), ("S", "N"), ("S", "T"), ("field", "T"), ("array", "T"),
                               ("array", "N"), ("last", "T"), ("Vector", "T"), ("Vector", "N"), ("Word", "T")])
        attributes = {a for a, *_ in self.rows("attributes")}
        self.assertEqual([(names[u], k) for n, u, k in deps if n in attributes], [("USED", "Full")])
        types = {t for t, *_ in self.rows("type_uses")}
        self.assertIn(("T", "Full"), {(names[u], k) for n, u, k in deps if n in types})
        query = self.root / "locations.dl"
        query.write_text("""\
#include "schema/cpp.dl"
.decl result(line:number, col:number, last:number, end_col:number)
.output result
result(line, col, last, end_col) :-
    macro_locations(d, u, file, line, col, last, end_col), macro_uses(u, "T", _, "expansion"),
    decl_names(d, file, _, _, _, _, "count", _).
.decl name_range(line:number, col:number, last:number, end_col:number)
.output name_range
name_range(line, col, last, end_col) :-
    macro_locations(d, u, file, line, col, last, end_col), macro_uses(u, "T", _, "expansion"),
    decl_names(d, file, line, col, last, end_col, "count", 0).
""")
        output = self.relic("query", query, "--db", self.db, "--format", "json")
        self.assertCountEqual([(r["line"], r["col"], r["last"], r["end_col"])
                               for r in json.loads(output)["result"]], [(2, 1, 2, 7), (2, 3, 2, 7)])
        self.assertEqual([(r["line"], r["col"], r["last"], r["end_col"])
                          for r in json.loads(output)["name_range"]], [(2, 3, 2, 7)])

    def test_macro_member_name_locations(self):
        self.source.write_text("""\
struct S { int v; };
#define ID(x) x
#define P p
int f(struct S *p) { return ID(p->v); }
int g(struct S *p) { return P->v; }
#define FIELD v
int h(struct S *p) { return p->FIELD; }
#define READ(x) ((x).v)
int i(struct S s) { return READ(s); }
""")
        self.extract()
        query = self.root / "fields.dl"
        query.write_text("""\
#include "schema/cpp.dl"
.decl result(line:number, col:number, end_col:number, name:symbol, kind:symbol)
.output result
result(line, col, end_col, name, kind) :-
    field_accesses(e, file, line, _, _, _, "v", _),
    macro_locations(e, u, file, line, col, line, end_col),
    macro_dependencies(e, u, kind), macro_uses(u, name, _, "expansion").
""")
        output = self.relic("query", query, "--db", self.db, "--format", "json")
        self.assertCountEqual([(r["line"], r["col"], r["end_col"], r["name"], r["kind"])
                               for r in json.loads(output)["result"]],
                              [(4, 32, 35, "ID", "Full"), (4, 35, 35, "ID", "Full"),
                               (5, 29, 32, "P", "Partial"), (7, 29, 36, "FIELD", "Partial"),
                               (7, 32, 36, "FIELD", "Partial"),
                               (9, 28, 34, "READ", "Full")])

    def test_field_macro_tokens_keep_the_name_separate_from_the_base(self):
        self.source.write_text("""\
struct S { int v; };
#define P p
#define FIELD v
#define G (P->v)
#define BOTH (P->FIELD)
#define ACC(x) (p->x)
#define TWICE(x) ((x) + (x))
int f(struct S *p) { return P->FIELD; }
int g(struct S *p) { return P->v; }
int nested(struct S *p) { return G + BOTH + ACC(v); }
int repeated(struct S *p) { return TWICE(P->FIELD); }
int base(struct S *p) { return TWICE(P->v); }
""")
        self.extract()
        names = {u: name for u, name, *_ in self.rows("macro_uses")}
        owners = {f: name for f, name, *_ in self.rows("functions")}
        fields = {e for e, *_, name, _ in self.rows("field_accesses") if name == "v"}
        accesses = {e: owners[f] for e, _, f in self.rows("member_refs") if e in fields}
        links = self.rows("field_macro_tokens")
        self.assertCountEqual([(accesses[e], names[u]) for e, u in links],
                              [("f", "FIELD"), ("nested", "G"), ("nested", "BOTH"),
                               ("nested", "FIELD"), ("nested", "ACC")]
                              + [("repeated", "TWICE"), ("repeated", "FIELD"), ("base", "TWICE")] * 2)
        for expr, owner in accesses.items():
            if owner == "repeated":
                self.assertCountEqual([names[u] for e, u in links if e == expr], ["TWICE", "FIELD"])
        deps = {(e, u) for e, u, _ in self.rows("macro_dependencies")}
        self.assertTrue(all((e, u) in deps for e, u in links))

    def test_macro_offset_field_locations(self):
        self.source.write_text("""\
#define OFFSET(t, m) __builtin_offsetof(t, m)
#define INDIRECT(m) OFFSET(struct Table, m)
#define FIELD v
struct S { int v; };
struct Table { struct S row; };
int pos = OFFSET(struct S, v);
int path = INDIRECT(row.FIELD);
int plain = __builtin_offsetof(struct Table, row.v);
""")
        self.extract()
        self.assertEqual(len(self.rows("offset_fields")), 5)
        query = self.root / "offsets.dl"
        query.write_text("""\
#include "schema/cpp.dl"
.decl result(line:number, col:number, end_col:number, field:symbol, name:symbol, kind:symbol)
.output result
result(line, col, end_col, field, name, kind) :-
    offset_fields(_, _, id, site), fields(id, field, _, _, _, _, _),
    macro_locations(site, u, _, line, col, line, end_col),
    macro_dependencies(site, u, kind), macro_uses(u, name, _, "expansion").
""")
        output = self.relic("query", query, "--db", self.db, "--format", "json")
        self.assertCountEqual([(r["line"], r["col"], r["end_col"], r["field"], r["name"], r["kind"])
                               for r in json.loads(output)["result"]],
                              [(6, 28, 28, "v", "OFFSET", "Full")]
                              + [(7, 21, 23, "row", name, "Full") for name in ("OFFSET", "INDIRECT")]
                              + [(7, 25, 29, "v", name, "Full") for name in ("OFFSET", "INDIRECT", "FIELD")])

    def test_interior_macro_reuse_key(self):
        self.source.write_text('#include "calls.h"\n')
        (self.root / "calls.h").write_text("""\
#ifdef ALT
#define SEP ,
#else
#define SEP ,
#endif
int f(int, int);
inline int g(void) { return f(1 SEP 2); }
""")
        self.extract(self.command("-DALT"), self.command("-UALT"), self.command("-DALT", "-w"))
        lines = {n: int(line) for n, _, line, *_ in self.rows("locations")}
        uses = {u: lines[d] for u, name, d, k in self.rows("macro_uses") if name == "SEP" and k == "expansion"}
        calls = {c for c, *_ in self.rows("calls")}
        self.assertEqual(len(calls), 2)
        members = set(self.membership())
        links = [(c, u) for c, u, kind in self.rows("macro_dependencies") if c in calls and kind == "Partial"]
        self.assertEqual(len(links), 2)
        for unit, _, flag in self.rows("compilation_args"):
            if flag in ("-DALT", "-UALT"):
                use, = [u for c, u in links if (unit, c) in members]
                self.assertIn((unit, use), members)
                self.assertEqual(uses[use], 2 if flag == "-DALT" else 4)

    def test_macro_attribute_delimiters_stay_with_their_declarator(self):
        self.source.write_text("""\
#define T int
#define GROUP __attribute__((used, aligned(4)))
#define PREFIX __attribute__
#define SEP ,
#define PAIR int x GROUP, y
#define OPEN __attribute__((
#define CLOSE ))
#define REST __attribute__((used)), z
#define USED __attribute__((used))
#define LABEL asm("renamed")
T a GROUP SEP b, c;
int left PREFIX((used)), right;
PAIR;
int first OPEN used CLOSE, second;
int USED both, also;
int w REST;
int p, q USED, r;
int renamed LABEL USED, unchanged;
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        decls = {n: name for n, _, _, _, _, _, name, _ in self.rows("decl_names")}
        self.assertCountEqual([(decls[n], names[u]) for n, u, _ in self.rows("macro_dependencies") if n in decls],
                              [("a", "T"), ("a", "GROUP"), ("b", "T"), ("b", "SEP"), ("c", "T"),
                               ("left", "PREFIX"), ("x", "PAIR"), ("x", "GROUP"), ("y", "PAIR"),
                               ("first", "OPEN"), ("first", "CLOSE"), ("both", "USED"), ("also", "USED"),
                               ("w", "REST"), ("z", "REST"), ("q", "USED"), ("renamed", "LABEL"),
                               ("renamed", "USED")])

    def test_macro_declaration_boundaries(self):
        self.source.write_text("""\
#define NOINLINE __attribute__((noinline))
int first(void) { return 0; }
NOINLINE int next(void) { return 1; }
#define NIL
int left NIL, right;
#define N 4
int old(a, b) int a[N], b; { return b; }
int reversed(d, c) int c[N], d; { return d; }
""")
        self.extract(self.command("-std=c17"))
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
        deps = self.rows("macro_dependencies")
        self.assertCountEqual([(decls[n], names[u], k) for n, u, k in deps if n in decls],
                              [("next", "NOINLINE", "Partial"), ("left", "NIL", "Invocation"),
                               ("old", "N", "Partial"), ("a", "N", "Partial"),
                               ("reversed", "N", "Partial"), ("c", "N", "Partial")])

    def test_macro_unnamed_fields_and_parameters(self):
        self.source.write_text("""\
#define T unsigned
#define W 3
#define COLON :
#define R restrict
#define Q const
struct A { T :W, payload; };
struct B { T before, :W, payload; };
struct C { T spare:W, payload; };
struct D { T COLON W, :W, payload; };
int g(int *R, int *R x, T Q, Q T);
""")
        self.extract()
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        deps = self.rows("macro_dependencies")
        fields = {n: name for n, *_, name, _ in self.rows("decl_names")
                  if name in ("before", "spare", "payload")}
        self.assertCountEqual([(fields[n], names[u]) for n, u, _ in deps if n in fields],
                              [("payload", "T")] * 4 + [("before", "T"), ("spare", "T"), ("spare", "W")])
        params = {n: i for n, _, i, *_ in self.rows("param_decls")}
        self.assertCountEqual([(params[n], names[u]) for n, u, _ in deps if n in params],
                              [("0", "R"), ("1", "R"), ("2", "T"), ("2", "Q"), ("3", "T"), ("3", "Q")])

    def test_macro_reuse_excludes_earlier_declarators(self):
        self.source.write_text("""\
#define A 1
#define B 1
#define T int
T a = SELECT, *b, c[3], d;
T untouched = 0, *ptr = (int *)SELECT, more[SELECT];
""")
        commands = [self.command("-DSELECT=A"), self.command("-DSELECT=B")]
        for order in (commands, commands[::-1]):
            self.extract(*order)
            decls = {n: name for n, *_, name, _ in self.rows("decl_names")}
            self.assertCountEqual([decls[d] for d, *_ in self.rows("var_decls")],
                                  ["a", "a", "b", "c", "d", "untouched", "ptr", "ptr", "more", "more"])
            names = {u: n for u, n, *_ in self.rows("macro_uses")}
            deps = self.rows("macro_dependencies")
            members = set(self.membership())
            for unit, _, flag in self.rows("compilation_args"):
                if flag.startswith("-DSELECT="):
                    self.assertCountEqual([(decls[d], names[u]) for d, u, _ in deps
                                           if d in decls and (unit, d) in members and names[u] in ("A", "B")],
                                          [(name, flag.split("=")[1]) for name in ("a", "ptr", "more")])

    def test_cpp_keeps_existing_macro_links(self):
        self.source.write_text("#define N 1\nint a = 1 + N;\n")
        self.extract(self.command("-x", "c++"))
        self.assertFalse(self.rows("macro_dependencies"))
        self.assertTrue(self.rows("expr_macro_tokens"))
        self.assertTrue(self.rows("macro_generated_by"))

    def test_directives(self):
        self.load_fixture("directives")
        self.extract(self.command(), self.command("-w"))
        files = dict(self.rows("files"))
        for unit, *_ in self.rows("compilations"):
            rows = [r for r in self.rows("directives") if r[0] == unit]
            self.assertEqual([(int(i), int(line), kind, text, skipped)
                              for _, i, file, line, _, kind, text, skipped in rows], [
                (0, 3, "warning", "check build", "0"),
                (1, 5, "error", "inactive", "1"),
                (2, 6, "line", '51 "hidden.c"', "1"),
                (3, 9, "line", 'SOURCE_LINE "generated.c"', "0"),
                (4, 10, "warning", "after mapping", "0")])
            self.assertTrue(all(files[r[2]] == str(self.source) for r in rows))
            self.assertIn([unit, "3", "42", "generated.c"], self.rows("line_directives"))
        self.assertEqual(len(self.rows("line_directives")), 2)
        self.assertEqual(len(self.rows("diagnostics")), 2)

    def test_failed_header_directives(self):
        header = self.root / "fail.h"
        header.write_text("int partial;\n  #error don't continue\n")
        self.source.write_text('#include "fail.h"\n')
        for partial in (False, True):
            self.extract(self.command(), allow_partial=partial)
            (unit, _, file, line, col, kind, text, skip), = self.rows("directives")
            self.assertEqual((unit, line, col, kind, text, skip),
                             (self.rows("compilations")[0][0], "2", "3", "error", "don't continue", "0"))
            self.assertEqual(dict(self.rows("files"))[file], str(header))
            self.assertEqual(bool(self.rows("variables")), partial)

    def test_directive_tokens(self):
        self.source.write_text('/* #warning ignored */\nchar *s = "#error unused";\n'
                               '#warning multi' + chr(92) + '\nline\n'
                               '#line 28 "virtual.c"\n#warning physical\n')
        self.extract(self.command())
        self.assertEqual([(line, kind, text) for _, _, _, line, _, kind, text, _ in self.rows("directives")],
                         [("3", "warning", "multiline"), ("5", "line", '28 "virtual.c"'),
                          ("6", "warning", "physical")])
        self.assertIn("28", [line for _, _, _, msg, _, line, _ in self.rows("diagnostics")
                             if msg == "physical"])

    def test_line_mappings(self):
        self.source.write_text('#line 0 "zero.c"\n#line 7 "mapped.c" /* a\n#error fake\n*/\n'
                               '#if 0\n#error x /* a\n#warning fake\n*/\n#endif\n'
                               '#line 42 "last.c"')
        self.extract(self.command())
        self.assertEqual([(i, kind, skip) for _, i, _, _, _, kind, _, skip in self.rows("directives")],
                         [("0", "line", "0"), ("1", "line", "0"), ("2", "error", "1"), ("3", "line", "0")])
        self.assertEqual([row[1:] for row in self.rows("line_directives")],
                         [["0", "0", "zero.c"], ["1", "7", "mapped.c"], ["3", "42", "last.c"]])

    def test_directive_digraph(self):
        self.source.write_text("%:warning alternate\n")
        self.extract(self.command())
        self.assertEqual([r[5:] for r in self.rows("directives")], [["warning", "alternate", "0"]])

    def test_invalid_line_directive(self):
        for prefix in ("", '#line 10 "valid.c"\n'):
            self.source.write_text(prefix + "#line BAD\nint x;\n")
            self.extract(self.command())
            self.assertEqual(len(self.rows("directives")), 1 + bool(prefix))
            self.assertEqual(len(self.rows("line_directives")), int(bool(prefix)))

    def test_directives_after_elif(self):
        for condition in ("elif 1", "elifdef ON"):
            self.source.write_text("#define ON\n#if 0\n#" + condition +
                                   '\n#line 42 "live.c"\n#endif\nint x;\n')
            self.extract(self.command("-std=c23"))
            self.assertEqual(self.rows("directives")[0][-1], "0")
            self.assertEqual(self.rows("line_directives")[0][2:], ["42", "live.c"])

    def test_pragma_mark_title(self):
        self.source.write_text("#pragma mark /* section\n#warning visible\nint x;\n")
        self.extract(self.command())
        self.assertEqual([r[5:] for r in self.rows("directives")], [["warning", "visible", "0"]])

    def test_attribute_values(self):
        self.load_fixture("attribute_values")
        self.extract(self.command())
        names = {a: name for a, _, name, _ in self.rows("attributes")}
        self.assertCountEqual([(names[a], pos, val) for a, pos, val in self.rows("attribute_arg_names")],
                              [("format", "0", "printf"), ("cleanup", "0", "drop")])
        self.assertCountEqual([(names[a], pos, kind, val)
                               for a, pos, kind, val in self.rows("attribute_arg_constants")],
                              [("format", "1", "Integer", "1"), ("format", "2", "Integer", "2"),
                               ("section", "0", "String", "a,b"), ("alloc_size", "0", "Integer", "1"),
                               ("alloc_size", "1", "Integer", "2")])
        raw = [(names[a], pos, text) for a, pos, text in self.rows("attribute_args")]
        self.assertEqual([r for r in raw if r[0] == "section"], [("section", "0", '"a,b"')])
        self.assertEqual([r for r in raw if r[0] == "nonnull"],
                         [("nonnull", "0", "3"), ("nonnull", "1", "1")])
        self.assertCountEqual([(names[a], n) for a, n in self.rows("nonnull_params")],
                              [("nonnull", "1"), ("nonnull", "3")])
        (attr, pos, tid), = self.rows("attribute_arg_types")
        self.assertEqual((names[attr], pos, dict(self.rows("types"))[tid]), ("_Alignas", "0", "double"))
        (attr, pos, expr), = self.rows("attribute_arg_exprs")
        self.assertEqual((names[attr], pos), ("aligned", "0"))
        self.assertIn([expr, "sizeof(long)", "0"], self.rows("expr_text"))
        self.assertIn(expr, {e for e, *_ in self.rows("const_values")})
        self.assertIn(expr, {e for e, *_ in self.rows("exprs")})

    def test_attribute_macros(self):
        self.source.write_text("""\
#define FMT(x) __attribute__((format(__printf__, x, 2)))
int wrap(const char *fmt, ...) FMT(1);
int wrap(const char *fmt, ...) { return 0; }
""")
        self.extract(self.command())
        (attr, _, name, _), = self.rows("attributes")
        self.assertEqual(name, "format")
        self.assertEqual(self.rows("attribute_arg_names"), [[attr, "0", "printf"]])
        self.assertEqual(self.rows("attribute_arg_constants"),
                         [[attr, "1", "Integer", "1"], [attr, "2", "Integer", "2"]])

    def test_optional_attribute_arguments(self):
        self.source.write_text("""\
int x __attribute__((aligned));
void f(int *p) __attribute__((nonnull));
void *allocate(unsigned n) __attribute__((alloc_size(1)));
void g(void) __attribute__((deprecated("old, use g2()")));
int target;
extern int alias __attribute__((alias("target")));
""")
        self.extract(self.command())
        names = {a: name for a, _, name, _ in self.rows("attributes")}
        self.assertFalse(self.rows("attribute_arg_exprs"))
        self.assertFalse(self.rows("nonnull_params"))
        self.assertCountEqual([(names[a], pos, kind, value)
                               for a, pos, kind, value in self.rows("attribute_arg_constants")],
                              [("alloc_size", "0", "Integer", "1"), ("alias", "0", "String", "target")])
        self.assertEqual([text for a, _, text in self.rows("attribute_args") if names[a] == "deprecated"],
                         ['"old, use g2()"'])

    def test_attribute_values_per_command(self):
        self.source.write_text("int x __attribute__((aligned(N)));\n")
        self.extract(self.command("-DN=8"), self.command("-DN=16"))
        values = {e: val for e, val, _ in self.rows("const_values")}
        for unit, *_ in self.rows("compilations"):
            nodes = {n for c, n in self.membership() if c == unit}
            args = [arg for c, _, arg in self.rows("compilation_args") if c == unit]
            (attr, pos, e), = [r for r in self.rows("attribute_arg_exprs") if r[0] in nodes]
            self.assertIn(e, nodes)
            self.assertEqual(values[e], "8" if "-DN=8" in args else "16")

    def test_attribute_macro_locations(self):
        self.source.write_text("""\
#define ATTR(x) __attribute__((x))
#define HEAD printf, 1
int first(const char *f, ...) ATTR(format(printf, 1, 2));
int second(const char *f, ...) __attribute__((format(HEAD, 2)));
""")
        self.extract(self.command())
        names = {f: name for f, name, *_ in self.rows("functions")}
        attrs = {names[f]: a for a, f, _, _ in self.rows("attributes")}
        for fn, raw in [("first", ["printf", "1", "2"]), ("second", ["HEAD", "2"])]:
            attr = attrs[fn]
            self.assertEqual([text for a, _, text in self.rows("attribute_args") if a == attr], raw)
            self.assertIn([attr, "0", "printf"], self.rows("attribute_arg_names"))
            self.assertIn([attr, "1", "Integer", "1"], self.rows("attribute_arg_constants"))
            self.assertIn([attr, "2", "Integer", "2"], self.rows("attribute_arg_constants"))

    def test_forward_alignment(self):
        self.source.write_text("struct __attribute__((aligned(16))) S;\nstruct S { int x; };\n")
        self.extract(self.command())
        (attr, owner, name, _), = self.rows("attributes")
        self.assertIn([owner, "struct S"], self.rows("types"))
        self.assertEqual(name, "aligned")
        (key, _, expr), = self.rows("attribute_arg_exprs")
        self.assertEqual(attr, key)
        self.assertIn([expr, "16", "0"], self.rows("const_values"))

    def test_ignored_nonnull_argument(self):
        self.source.write_text("void f(int *p, int i) __attribute__((nonnull(1, 2)));\n")
        self.extract(self.command())
        (attr, *_), = self.rows("attributes")
        self.assertEqual(self.rows("nonnull_params"), [[attr, "1"]])
        self.assertIn([attr, "1", "2"], self.rows("attribute_args"))

    def test_prototype_parameter_attributes(self):
        self.source.write_text("""\
void f(int *p __attribute__((nonnull)));
void f(int *q) { *q = 0; }
void g(int *p __attribute__((nonnull)));
int x __attribute__((section("a  b")));
""")
        self.extract(self.command())
        params = {p for p, *_ in self.rows("func_params")}
        self.assertEqual(len(params), 2)
        self.assertCountEqual([v for _, v, name, _ in self.rows("attributes") if name == "nonnull"], params)
        (_, ref, _), = self.rows("decl_refs_var")
        self.assertIn(ref, params)
        self.assertEqual([text for _, _, _, text in self.rows("attribute_arg_constants")], ["a  b"])

    def pch_command(self, source, *flags):
        return dict(directory=str(self.root), file=source,
                    arguments=["clang-22", *flags, source])

    def build_header(self, source="common.h", *flags):
        self.load_fixture("precompiled_headers")
        command = self.pch_command(source, "-x", "c-header", *flags)
        subprocess.run(command["arguments"], cwd=self.root, check=True, timeout=30)
        return command

    def header_events(self):
        files = {f: Path(path).relative_to(self.root).as_posix() for f, path in self.rows("files")}
        commands = {c: (files[f], ok) for c, f, _, ok in self.rows("compilations")}
        return [(*commands[c], role, files[artifact], files[header])
                for c, artifact, header, role in self.rows("precompiled_headers")]

    def test_precompiled_headers(self):
        build = self.build_header("common.h", "-ocommon.pch")
        artifact = self.root / "common.pch"
        before = artifact.read_bytes(), artifact.stat().st_mtime_ns
        # The database need not list the producer before its consumers.
        first = self.pch_command("unit.c", "-include-pch", "./common.pch", "-c")
        second = self.pch_command("second.c", "-include-pch", "common.pch", "-c")
        plain = self.pch_command("unit.c", "-include", "common.h", "-c")
        self.extract(first, second, build, plain)
        self.assertEqual((artifact.read_bytes(), artifact.stat().st_mtime_ns), before)
        self.assertEqual([ok for *_, ok in self.rows("compilations")], ["1"] * 4)
        self.assertCountEqual(self.header_events(), [
            ("common.h", "1", "build", "common.pch", "common.h"),
            ("unit.c", "1", "load", "common.pch", "common.h"),
            ("second.c", "1", "load", "common.pch", "common.h"),
        ])

    def test_precompiled_header_failures(self):
        self.build_header("common.h", "-o", "common.pch")
        missing = self.pch_command("unit.c", "-include-pch", "missing.pch", "-c")
        mismatch = self.pch_command("unit.c", "-std=c99", "-include-pch", "common.pch", "-c")
        later = self.pch_command("later.c", "-include-pch", "common.pch", "-c")
        for partial in (False, True):
            with self.subTest(allow_partial=partial):
                self.extract(missing, mismatch, later, allow_partial=partial)
                self.assertEqual([ok for *_, ok in self.rows("compilations")], ["0"] * 3)
                self.assertEqual(self.header_events(), [
                    ("later.c", "0", "load", "common.pch", "common.h"),
                ])
                self.assertEqual("before_error" in {name for _, name, *_ in self.rows("variables")}, partial)

    def test_precompiled_header_outputs(self):
        build = self.build_header()
        self.assertTrue((self.root / "common.h.pch").is_file())
        (self.root / "invalid.pch").write_text("not a PCH")
        self.extract(build, self.pch_command("common.h", "-fsyntax-only", "-o", "common.h.pch"),
                     self.pch_command("common.h", "-o", "invalid.pch"),
                     self.pch_command("common.h", "-o", "missing.pch"),
                     self.pch_command("derived.h", "-DCount=int", "-o", "common.h.pch"))
        self.assertEqual([ok for *_, ok in self.rows("compilations")], ["1"] * 5)
        self.assertEqual(self.header_events(), [
            ("common.h", "1", "build", "common.h.pch", "common.h"),
        ])
        self.assertFalse((self.root / "missing.pch").exists())
        self.assertEqual((self.root / "invalid.pch").read_text(), "not a PCH")

    def test_precompiled_header_side_outputs(self):
        self.build_header()
        outputs = ["step.json", "other.json", "step.d", "step.diag"]
        for name in outputs:
            (self.root / name).write_text("original")
        build = self.pch_command("common.h", "-MJstep.json", "-MJ", "other.json", "-MD", "-MF",
                                 "step.d", "-serialize-diagnostics", "step.diag")
        self.extract(build)
        self.assertEqual(self.header_events(), [
            ("common.h", "1", "build", "common.h.pch", "common.h"),
        ])
        self.assertEqual([arg for _, _, arg in self.rows("compilation_args")], build["arguments"])
        for name in outputs:
            self.assertEqual((self.root / name).read_bytes(), b"original", name)

    def test_implicit_precompiled_header(self):
        self.build_header()
        # With common.h.pch alongside common.h, Clang selects it for -include.
        self.extract(self.pch_command("unit.c", "-include", "common.h", "-c"))
        self.assertEqual(self.header_events(), [
            ("unit.c", "1", "load", "common.h.pch", "common.h"),
        ])

    def test_precompiled_header_variants(self):
        debug = self.build_header("common.h", "-g", "-gmodules", "-o", "debug.pch")
        release = self.pch_command("common.h", "-o", "release.pch")
        subprocess.run(release["arguments"], cwd=self.root, check=True, timeout=30)
        self.extract(debug, release,
                     self.pch_command("unit.c", "-g", "-gmodules", "-include-pch", "debug.pch", "-c"),
                     self.pch_command("second.c", "-include-pch", "release.pch", "-c"))
        self.assertCountEqual(self.header_events(), [
            ("common.h", "1", "build", "debug.pch", "common.h"),
            ("common.h", "1", "build", "release.pch", "common.h"),
            ("unit.c", "1", "load", "debug.pch", "common.h"),
            ("second.c", "1", "load", "release.pch", "common.h"),
        ])

    def test_precompiled_header_intermediate(self):
        build = self.build_header("common.h", "-save-temps", "-o", "common.pch")
        self.extract(build, self.pch_command("unit.c", "-include-pch", "common.pch", "-c"))
        # The command starts with common.h. The PCH stores the output
        # of the preprocessing step, which is also what the consumer sees.
        self.assertCountEqual(self.header_events(), [
            ("common.h", "1", "build", "common.pch", "common.i"),
            ("unit.c", "1", "load", "common.pch", "common.i"),
        ])

    def test_precompiled_header_compatible_commands(self):
        build = self.build_header()
        # The second command never ran. Clang accepts the same PCH for
        # both commands, so the file alone cannot identify the last writer.
        self.extract(build, self.pch_command("common.h", "-DEXTRA=1"),
                     self.pch_command("common.h", "-std=c99"))
        self.assertEqual(self.header_events(), [
            ("common.h", "1", "build", "common.h.pch", "common.h"),
        ] * 2)

    def test_precompiled_header_driver_outputs(self):
        self.load_fixture("precompiled_headers")
        (self.root / "flags.cfg").write_text("-MJ config.json\n-DVALUE=1\n")
        for name in ("config.json", "cl.json", "common.stats"):
            (self.root / name).write_bytes(b"original")
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        self.extract(self.pch_command("common.h", "--config=./flags.cfg", "-save-stats"),
                     self.pch_command("include.c", "--driver-mode=cl", "/clang:-MJcl.json", "/c"))
        self.assertEqual([ok for *_, ok in self.rows("compilations")], ["1", "1"])
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()
                          if p != self.db and p.name != "compile_commands.json"}, before)

    def test_precompiled_header_symlink_parent(self):
        self.load_fixture("precompiled_headers")
        (self.root / "out" / "sub").mkdir(parents=True)
        (self.root / "link").symlink_to("out/sub")
        build = self.pch_command("common.h", "-o", "out/common.pch")
        subprocess.run(build["arguments"], cwd=self.root, check=True, timeout=30)
        self.extract(build, self.pch_command("unit.c", "-include-pch", "link/../common.pch", "-c"))
        self.assertCountEqual(self.header_events(), [
            ("common.h", "1", "build", "out/common.pch", "common.h"),
            ("unit.c", "1", "load", "out/common.pch", "common.h"),
        ])

    def test_precompiled_header_module_cache(self):
        self.load_fixture("precompiled_headers")
        (self.root / "module.modulemap").write_text('module Common { header "common.h" }\n')
        self.extract(self.pch_command("include.c", "-fmodules", "-g", "-gmodules",
                                      "-fmodules-cache-path=cold", "-c"))
        self.assertEqual([ok for *_, ok in self.rows("compilations")], ["1"])
        self.assertEqual(self.header_events(), [])

    def test_precompiled_header_clang_cl(self):
        self.load_fixture("precompiled_headers")
        build = self.pch_command("include.c", "--driver-mode=cl", "/Yccommon.h", "/Fpobj.pch", "/c")
        subprocess.run(build["arguments"], cwd=self.root, check=True, timeout=30)
        self.extract(build, self.pch_command("include.c", "--driver-mode=cl", "/Yucommon.h", "/Fpobj.pch", "/c"))
        # clang-cl stores the source file that includes common.h as the input.
        self.assertCountEqual(self.header_events(), [
            ("include.c", "1", "build", "obj.pch", "include.c"),
            ("include.c", "1", "load", "obj.pch", "include.c"),
        ])

    def test_stale_precompiled_header(self):
        build = self.build_header()
        header = self.root / "common.h"
        header.write_text(header.read_text() + "typedef int Extra;\n")
        self.extract(build, self.pch_command("unit.c", "-include-pch", "common.h.pch", "-c"))
        self.assertCountEqual([ok for *_, ok in self.rows("compilations")], ["1", "0"])
        self.assertEqual(self.header_events(), [])

    def test_chained_precompiled_headers(self):
        self.build_header()
        build = self.pch_command("derived.h", "-include-pch", "common.h.pch", "-o", "derived.pch")
        subprocess.run(build["arguments"], cwd=self.root, check=True, timeout=30)
        self.extract(build, self.pch_command("unit.c", "-include-pch", "derived.pch", "-c"))
        self.assertCountEqual(self.header_events(), [
            ("derived.h", "1", "load", "common.h.pch", "common.h"),
            ("derived.h", "1", "build", "derived.pch", "derived.h"),
            ("unit.c", "1", "load", "common.h.pch", "common.h"),
            ("unit.c", "1", "load", "derived.pch", "derived.h"),
        ])

    def test_response_files(self):
        self.load_fixture("response_files")
        nested = self.root / "build"
        nested.mkdir()
        (nested / "outer.rsp").write_text('@inner.rsp "-DMSG=two words"\n')
        (nested / "inner.rsp").write_text("-DFLAG=1 -DOTHER=2\n")
        flags = ["-DFLAG=1", "-DOTHER=2", "-DMSG=two words"]
        rsp = self.command("-Wall", "@outer.rsp", "-O2", directory=nested)
        plain = self.command("-Wall", *flags, "-O2", directory=nested)
        self.extract(rsp, plain, rsp)
        self.assertEqual(len(self.rows("compilations")), 2)
        for (unit, _, _, ok), cmd in zip(self.rows("compilations"), [rsp, plain]):
            self.assertEqual(ok, "1")
            for relation, args in [("compilation_args", plain["arguments"]),
                                   ("compilation_original_args", cmd["arguments"])]:
                self.assertEqual([(i, arg) for c, i, arg in self.rows(relation) if c == unit],
                                 [(str(i), arg) for i, arg in enumerate(args)])
        self.assertEqual([name for _, name, *_ in self.rows("variables")], ["enabled"])

    def test_direct_response_file(self):
        self.load_fixture("response_files")
        flag = "@tests/cpp/extractor/response_files/flags.rsp"
        self.relic("create-db", self.source, "--clang", flag, "--lang", "cpp",
                   "--project-root", self.root, "-o", self.db)
        self.assertEqual(self.rows("compilation_original_args")[1][2], flag)
        self.assertEqual([a for _, _, a in self.rows("compilation_args")][1:-1],
                         ["-DFLAG=1", "-DOTHER=2"])
        self.assertEqual([name for _, name, *_ in self.rows("variables")], ["enabled"])

    def test_response_database_search(self):
        self.load_fixture("response_files")
        db = self.root / "compile_commands.json"
        original = self.command("@flags.rsp")
        expanded = self.command("-DFLAG=1", "-DOTHER=2")
        db.write_text(json.dumps([original]))
        sub = self.root / "sub"
        sub.mkdir()
        searches = ([], ["-p", sub], ["-p", db], ["--p=" + str(self.root)])
        for index, options in enumerate(searches):
            with self.subTest(options=options):
                # Each search must produce its own facts, even if a previous one succeeded.
                work = sub / str(index)
                work.mkdir()
                self.db = work / "facts"
                subprocess.run([EXTRACTOR, *options, self.source, "--project-root", self.root],
                               cwd=work, timeout=30, check=True, capture_output=True)
                self.assertEqual([arg for _, _, arg in self.rows("compilation_original_args")],
                                 original["arguments"])
                self.assertEqual([arg for _, _, arg in self.rows("compilation_args")],
                                 expanded["arguments"])
                self.assertEqual([name for _, name, *_ in self.rows("variables")], ["enabled"])

    def test_empty_header_identity(self):
        self.load_fixture("include_files")
        header = self.root / "marker.h"
        header.write_bytes(b"")
        self.extract(self.command())
        target, = [f for f, path in self.rows("files") if path == str(header)]
        self.assertEqual([path for _, _, _, path, _ in self.rows("includes")], [str(header)] * 2)
        self.assertFalse(any(f == target for _, f, *_ in self.rows("locations")))

    def test_header_identity_after_failure(self):
        header = self.root / "blank.h"
        header.touch()
        self.source.write_text('#include "blank.h"\n#ifdef BAD\n#include "missing.h"\n#endif\n')
        self.extract(self.command("-DBAD"))
        self.assertNotIn(str(header), dict(self.rows("files")).values())
        self.extract(self.command("-DBAD"), self.command())
        self.assertEqual(list(dict(self.rows("files")).values()).count(str(header)), 1)
        self.extract(self.command("-DBAD"), allow_partial=True)
        self.assertIn(str(header), dict(self.rows("files")).values())
        self.assertIn("", [path for _, _, _, path, _ in self.rows("includes")])
        self.assertNotIn("", dict(self.rows("files")).values())

    def test_symlink_header_identity(self):
        (self.root / "empty.h").touch()
        (self.root / "link.h").symlink_to("empty.h")
        self.source.write_text('#include "link.h"\n')
        self.extract(self.command())
        (_, _, _, path, _), = self.rows("includes")
        self.assertTrue(Path(path).samefile(self.root / "empty.h"))
        self.assertIn(path, dict(self.rows("files")).values())

    def test_project_folders(self):
        self.load_fixture("folder_tree")
        self.extract(self.command())
        folders = dict(self.rows("folders"))
        files = dict(self.rows("files"))
        self.assertCountEqual(folders.values(), [str(self.root), str(self.root / "src"),
                                                 str(self.root / "src/net")])
        self.assertCountEqual([(files[f], folders[d]) for f, d in self.rows("file_folders")],
                              [(str(self.source), str(self.root)),
                               (str(self.root / "src/net/core.h"), str(self.root / "src/net"))])
        self.assertCountEqual([(folders[d], folders[p]) for d, p in self.rows("folder_parents")],
                              [(str(self.root / "src/net"), str(self.root / "src")),
                               (str(self.root / "src"), str(self.root))])

    def test_external_folders(self):
        with tempfile.TemporaryDirectory() as external:
            header = Path(external) / "external/net/api.h"
            header.parent.mkdir(parents=True)
            header.touch()
            self.source.write_text('#include "api.h"\n')
            self.extract(self.command("-I", str(header.parent)))
            self.assertCountEqual(dict(self.rows("folders")).values(), [str(self.root), str(header.parent)])
            self.assertFalse(self.rows("folder_parents"))

    def test_folder_rollback(self):
        self.load_fixture("folder_tree")
        with self.source.open("a") as out:
            out.write('#ifdef BAD\n#include "absent.h"\n#endif\n')
        self.extract(self.command("-DBAD"))
        self.assertFalse(self.rows("folder_parents"))
        self.extract(self.command("-DBAD"), self.command())
        self.assertEqual(len(self.rows("folder_parents")), 2)

    def test_normalized_project_folders(self):
        self.load_fixture("folder_tree")
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        self.source.write_text('#include "src/net/../net/core.h"\n')
        self.relic("create-db", alias / "unit.c", "--lang", "cpp", "--project-root", alias,
                   "-o", self.db)
        self.assertCountEqual(dict(self.rows("folders")).values(),
                              [str(self.root), str(self.root / "src"), str(self.root / "src/net")])
        self.assertEqual(len(self.rows("folder_parents")), 2)
        (root,), = self.rows("project_roots")
        (header,) = [f for f, path in self.rows("files") if path.endswith("/core.h")]
        parents = dict(self.rows("folder_parents"))
        folder = dict(self.rows("file_folders"))[header]
        self.assertEqual(parents[parents[folder]], root)

    def test_macro_arg_locations(self):
        self.load_fixture("macro_arg_locations")
        self.extract(self.command())
        names = {f: name for f, name, *_ in self.rows("functions")}
        calls = {c: names[target] for c, _, target, _ in self.rows("calls")}
        files = dict(self.rows("files"))
        spans = {e: tuple(map(int, coords)) for e, _, *coords in self.rows("locations")}
        written = {}
        for e, f, *coords in self.rows("macro_arg_locations"):
            self.assertEqual(files[f], str(self.source))
            self.assertNotIn(e, written)
            written[e] = tuple(map(int, coords))

        # The first `CHECK` argument contains two calls on different lines.
        # Each call must have its own range inside the same invocation.
        self.assertCountEqual([written[c] for c in calls if c in written], [
            (12, 11, 12, 18), (13, 11, 13, 18), (14, 13, 14, 20), (15, 16, 15, 23),
            (16, 16, 16, 23), (16, 16, 16, 23), (17, 15, 17, 22), (17, 25, 17, 32),
        ])
        self.assertCountEqual([spans[c] for c in calls if c in written and written[c][0] in (12, 13)],
                              [(12, 5, 13, 19)] * 2)
        self.assertEqual([written[e] for e, k, _ in self.rows("exprs") if k == "LOr"],
                         [(12, 11, 13, 18)])
        # The definitions of `TWICE` and `JOIN` supply the plus signs.
        # No argument contains the sum, so neither sum can have a row.
        self.assertFalse(any(e in written for e, k, _ in self.rows("exprs") if k == "Add"))
        self.assertTrue(all(calls[c] == "check" for c in calls if c in written))

        result = json.loads(self.relic("query", self.root / "calls.dl", "--db", self.db, "--format", "json"))
        self.assertCountEqual([(str(r["id"]), r["callee"], r["file"], r["line"], r["col"],
                                r["last_line"], r["last_col"]) for r in result["result"]],
                              [(c, name, str(self.source), *written.get(c, spans[c])) for c, name in calls.items()])

    def test_location_helpers(self):
        query = ROOT / "queries/tests/lib/locations.dl"
        if not query.is_file():
            self.skipTest(f"missing {query.relative_to(ROOT)}")
        self.load_fixture("macro_arg_locations")
        self.extract(self.command())
        data = json.loads(self.relic("query", query, "--db", self.db, "--format", "json"))
        names = {f: name for f, name, *_ in self.rows("functions")}
        calls = {c: names[target] for c, _, target, _ in self.rows("calls")}

        def spans(row):
            self.assertEqual(row["file"], str(self.source))
            self.assertEqual(row["outer_file"], str(self.source))
            return (calls[str(row["id"])],
                    (row["line"], row["col"], row["last_line"], row["last_col"]),
                    (row["outer_line"], row["outer_col"], row["outer_last_line"], row["outer_last_col"]))

        # Each row gives the callee, the written range and the expansion range.
        # The two calls in `CHECK` share only the expansion range.
        # The two copies of `check(n)` in `TWICE` share both ranges.
        self.assertCountEqual([spans(row) for row in data["result"]], [
            ("check", (12, 11, 12, 18), (12, 5, 13, 19)),
            ("check", (13, 11, 13, 18), (12, 5, 13, 19)),
            ("sink", (12, 5, 13, 19), (12, 5, 13, 19)),
            ("check", (14, 13, 14, 20), (14, 5, 14, 21)),
            ("sink", (14, 5, 14, 21), (14, 5, 14, 21)),
            ("check", (15, 16, 15, 23), (15, 5, 15, 25)),
            ("sink", (15, 5, 15, 25), (15, 5, 15, 25)),
            ("check", (16, 16, 16, 23), (16, 10, 16, 24)),
            ("check", (16, 16, 16, 23), (16, 10, 16, 24)),
            ("sink", (16, 5, 16, 25), (16, 5, 16, 25)),
            ("check", (17, 15, 17, 22), (17, 10, 17, 33)),
            ("check", (17, 25, 17, 32), (17, 10, 17, 33)),
            ("sink", (17, 5, 17, 34), (17, 5, 17, 34)),
            ("check", (18, 5, 18, 11), (18, 5, 18, 11)),
            ("sink", (18, 5, 18, 11), (18, 5, 18, 11)),
            ("check", (19, 10, 19, 17), (19, 10, 19, 17)),
            ("sink", (19, 5, 19, 18), (19, 5, 19, 18)),
        ])

    def test_nested_macro_arg_ranges(self):
        self.source.write_text("""\
#define ID(x) x
#define SUM 1 + 2
#define LIMIT 20
#define AGAIN(x) ID(x)
#define CAT(x,y) x##y
int check(int);
int f(int n) {
    return ID(SUM * 3) + (AGAIN(check(n) == LIMIT)) + ID(CAT(che,ck)(n));
}
""")
        self.extract(self.command())
        lines = self.source.read_text().splitlines()
        kinds = {e: kind for e, kind, _ in self.rows("exprs")}
        ranges = []
        for e, _, line, col, last, end in self.rows("macro_arg_locations"):
            self.assertEqual(line, last)
            ranges.append((kinds[e], lines[int(line) - 1][int(col) - 1:int(end)]))
        # The macro `SUM` changes the meaning of the multiplication.
        # Clang reads `SUM * 3` as `1 + 2 * 3`. The source has no separate
        # text for `2`, so only the full sum has a source range.
        self.assertNotIn("Mul", [kind for kind, _ in ranges])
        self.assertIn(("Add", "SUM * 3"), ranges)
        self.assertIn(("EQ", "check(n) == LIMIT"), ranges)
        self.assertIn(("IntegerLiteral", "LIMIT"), ranges)
        self.assertCountEqual([text for kind, text in ranges if kind == "CallExpr"],
                              ["check(n)", "CAT(che,ck)(n)"])

    def test_macro_arg_rescan(self):
        # The two macros differ only in the use of `##` before `__VA_ARGS__`.
        # The `##` operator can change when Clang expands `NAME`. The calls
        # to `check` in `LOG` and `LOG2` must still point to `NAME(n)`.
        self.source.write_text("""\
#define LOG(f, ...) sink(f, ##__VA_ARGS__)
#define LOG2(f, ...) sink(f, __VA_ARGS__)
#define NAME check
#define LIMIT 20
#define JOIN(a, b) a + b
#define GET(n) check(n)
#define WRAP(n) (check(n))
int check(int);
void sink(int, ...);
void f(int n) {
    LOG(n, NAME(n), check(n) == LIMIT, JOIN(n, n), GET(n), WRAP(n));
    LOG2(n, NAME(n), check(n) == LIMIT, JOIN(n, n), GET(n), WRAP(n));
}
""")
        self.extract(self.command())
        lines = self.source.read_text().splitlines()
        kinds = {e: kind for e, kind, _ in self.rows("exprs")}
        ranges = []
        for e, _, line, col, last, end in self.rows("macro_arg_locations"):
            self.assertEqual(line, last)
            if kinds[e] in ("CallExpr", "EQ", "Add", "ParenExpr"):
                ranges.append((int(line), kinds[e], lines[int(line) - 1][int(col) - 1:int(end)]))

        # `GET` expands to `check(n)`. `WRAP` adds parentheses around `check(n)`.
        # The range of `WRAP(n)` includes the parentheses. The call inside
        # the parentheses has no separate range in the argument.
        expected = [("CallExpr", "NAME(n)"), ("EQ", "check(n) == LIMIT"),
                    ("CallExpr", "check(n)"), ("Add", "JOIN(n, n)"),
                    ("CallExpr", "GET(n)"), ("ParenExpr", "WRAP(n)")]
        self.assertCountEqual(ranges, [(line, kind, text) for line in (11, 12) for kind, text in expected])

    def test_macro_arg_in_header(self):
        header = self.root / "check.h"
        header.write_text("""\
#define PASS(x) x
int check(int);
static int f(int n) { return PASS(check(n)); }
""")
        self.source.write_text('#include "check.h"\n#ifdef BAD\n#error bad\n#endif\n')
        self.extract(self.command(), self.command("-DBAD"))
        files = dict(self.rows("files"))
        calls = {c for c, *_ in self.rows("calls")}
        self.assertEqual([(files[f], *pos) for c, f, *pos in self.rows("macro_arg_locations") if c in calls],
                         [(str(header), "3", "35", "3", "42")])
        self.assertTrue({c for c, *_ in self.rows("macro_arg_locations")} <=
                        {e for e, *_ in self.rows("exprs")})

    def test_macro_token_spellings(self):
        self.load_fixture("macro_spellings")
        self.extract(self.command())
        names = {u: n for u, n, *_ in self.rows("macro_uses")}
        files = dict(self.rows("files"))
        tokens = self.rows("macro_token_spellings")
        self.assertTrue(all(files[file] == str(self.source) for *_, file, _, _, _ in tokens))
        self.assertEqual([(names[u], i, text, line, col, arg)
                          for _, u, i, text, _, line, col, arg in tokens if text in {"+", "m", "n"}],
                         [("ADD", "2", "n", "5", "27", "1"), ("ADD", "4", "+", "3", "20", "0"),
                          ("DUP", "2", "m", "6", "27", "1"), ("DUP", "4", "+", "4", "20", "0"),
                          ("DUP", "6", "m", "6", "27", "1"),
                          ("ADD", "2", "n", "7", "31", "1"), ("ADD", "4", "+", "3", "20", "0"),
                          ("DUP", "3", "+", "4", "20", "0"),
                          ("ADD", "9", "n", "7", "31", "1"), ("ADD", "11", "+", "3", "20", "0")])

    def test_generated_token_spellings(self):
        self.source.write_text("""\
#define CAT(a,b) a##b
#define STR(x) #x
int CAT(te,st) = FLAG;
char *s = STR(a);
""")
        self.extract(self.command("-DFLAG=1"), self.command("-DFLAG=2"))
        for unit, *_ in self.rows("compilations"):
            argv = [arg for c, _, arg in self.rows("compilation_args") if c == unit]
            generated = [t for c, _, _, t, file, line, col, _ in self.rows("macro_token_spellings")
                         if c == unit and (file, line, col) == ("0", "0", "0")]
            self.assertCountEqual(generated, ["test", '"a"', "1" if "-DFLAG=1" in argv else "2"])

    def test_nested_token_spellings(self):
        header = self.root / "add.h"
        header.write_text("#define ADD(x) ((x)+1)\n#define TWICE(x) ADD(ADD(x))\n")
        self.source.write_text('#include "add.h"\nint x = TWICE(3);\n')
        self.extract(self.command())
        files = dict(self.rows("files"))
        tokens = self.rows("macro_token_spellings")
        self.assertEqual(len({u for _, u, _, t, file, *_ in tokens
                              if t == "+" and files[file] == str(header)}), 2)
        self.assertIn("3", [t for _, _, _, t, file, *_ in tokens if files[file] == str(self.source)])

    def test_repeated_header_macro_tokens(self):
        (self.root / "decl.h").write_text("int NAME = ADD(1);\n")
        self.source.write_text("""\
#define ADD(x) ((x)+1)
#define NAME a
#include "decl.h"
#undef NAME
#define NAME b
#include "decl.h"
""")
        self.extract(self.command())
        plus = [(u, i) for _, u, i, t, *_ in self.rows("macro_token_spellings") if t == "+"]
        self.assertEqual(len({u for u, _ in plus}), 2)
        self.assertEqual([i for _, i in plus], ["4", "4"])

    def test_type_qualifiers(self):
        self.load_fixture("type_qualifiers")
        self.extract(self.command())
        ids = {n: t for _, n, _, t, _ in self.rows("variables")}
        pointees = {t: target for t, kind, target in self.rows("derived_types") if kind == "Pointer"}
        self.assertCountEqual(self.rows("type_qualifiers"), [
            [ids["p"], "restrict"], [pointees[ids["p"]], "const"], [pointees[ids["p"]], "volatile"],
            [ids["chain"], "volatile"], [pointees[ids["chain"]], "const"], [ids["scalar"], "const"]])

    def test_qualified_array_and_alias(self):
        self.source.write_text("""\
typedef int *IP;
const IP ptr;
const volatile int a[2][3];
volatile const int b;
""")
        self.extract(self.command())
        ids = {n: t for _, n, _, t, _ in self.rows("variables")}
        elements = {t: target for t, kind, target in self.rows("derived_types") if kind == "Array"}
        inner = elements[ids["a"]]
        self.assertEqual(elements[inner], ids["b"])
        self.assertCountEqual(self.rows("type_qualifiers"),
                              [[ids["ptr"], "const"], [ids["b"], "const"], [ids["b"], "volatile"]])

    def test_qualifiers_through_pointers(self):
        self.source.write_text("""\
const int *const *p;
const volatile int (*q)[2];
void read_a(int a[restrict static 2]) { a[0] = 4; }
""")
        self.extract(self.command())
        ids = {n: t for _, n, _, t, _ in self.rows("variables")}
        links = {(t, k): target for t, k, target in self.rows("derived_types")}
        inner = links[ids["p"], "Pointer"]
        element = links[links[ids["q"], "Pointer"], "Array"]
        self.assertCountEqual(self.rows("type_qualifiers"), [
            [inner, "const"], [links[inner, "Pointer"], "const"], [element, "const"],
            [element, "volatile"], [ids["a"], "restrict"]])

    def test_site_specifiers(self):
        self.load_fixture("site_specifiers")
        self.extract(self.command())
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        self.assertCountEqual([(lines[d], s) for d, s in self.rows("decl_site_specifiers")],
                              [(3, "extern"), (5, "static"), (5, "inline"), (8, "extern"),
                               (9, "extern"), (10, "extern")])
        self.assertEqual(len(self.rows("decl_specifiers")), 5)

    def test_noreturn_sites(self):
        self.source.write_text("""\
_Noreturn void die(void);
void die(void) { for (;;) {} }
void stop(void) __attribute__((noreturn));
void stop(void) { for (;;) {} }
""")
        self.extract(self.command())
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        self.assertCountEqual([(lines[d], s) for d, s in self.rows("decl_site_specifiers")],
                              [(1, "noreturn"), (3, "noreturn")])

    def test_noreturn_attributes(self):
        self.source.write_text("""\
#define STOP __attribute__((noreturn))
STOP void die(void);
void die(void) { for (;;) {} }
_Noreturn void done(void);
void stop(void) __attribute__((cold, __noreturn__));
typedef void Handler(void);
Handler halt __attribute__((noreturn));
void install(void (*cb)(void) __attribute__((noreturn)));
__typeof__(stop) other;
STOP void first(void), second(void);
void before(void) STOP, after(void) STOP;
STOP void execute(void (*cb)(void) STOP) { for (;;) {} }
""")
        self.extract()
        names = {node: name for node, name, *_ in self.rows("functions")}
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        self.assertCountEqual([(names[fn], lines[attr]) for attr, fn, name, _ in self.rows("attributes")
                               if name == "noreturn"],
                              [("die", 2), ("stop", 5), ("halt", 7), ("first", 10), ("second", 10),
                               ("before", 11), ("after", 11), ("execute", 12)])

    def test_noreturn_declarators(self):
        self.source.write_text("""\
#define STOP __attribute__((noreturn))
void a(void), STOP b(void);
STOP void f(a, cb) void (*cb)(void) STOP; int a; { for (;;) {} }
void (*cb)(void) STOP, g(void) STOP;
struct S { void (*cb)(void) STOP; } *h(void) STOP;
STOP void (*factory(int a))(void (*cb)(void) STOP);
""")
        self.extract(self.command("-std=gnu17"))
        names = {node: name for node, name, *_ in self.rows("functions")}
        self.assertCountEqual([names[fn] for _, fn, name, _ in self.rows("attributes")
                               if name == "noreturn"], ["b", "f", "g", "h", "factory"])

    def test_noreturn_cpp_spellings(self):
        self.source = self.root / "unit.cpp"
        self.source.write_text("""\
[[gnu::noreturn]] [[deprecated]] void stop();
__declspec(nothrow noreturn) void die();
[[__gnu__::__noreturn__]] void halt();
[[using gnu: noreturn]] void quit();
""")
        self.extract(self.command("-fdeclspec"))
        names = {node: name for node, name, *_ in self.rows("functions")}
        self.assertCountEqual([names[fn] for _, fn, name, _ in self.rows("attributes")
                               if name == "noreturn"], ["stop", "die", "halt", "quit"])

    def test_site_specifiers_by_command(self):
        self.source.write_text("STORAGE int x;\n")
        self.extract(self.command("-DSTORAGE=extern"), self.command("-DSTORAGE="))
        decls = {d: kind for d, _, kind in self.rows("var_decls")}
        self.assertCountEqual(decls.values(), ["declaration", "tentative"])
        self.assertEqual([(decls[d], spec) for d, spec in self.rows("decl_site_specifiers")],
                         [("declaration", "extern")])

    def test_noreturn_type_aliases(self):
        self.source.write_text("""\
void die(void) __attribute__((noreturn));
__typeof__(die) stop;
typedef void Task(void) __attribute__((noreturn));
Task run;
typedef void Job(void);
Job halt __attribute__((noreturn));
""")
        self.extract(self.command())
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        self.assertCountEqual([(lines[d], s) for d, s in self.rows("decl_site_specifiers")],
                              [(1, "noreturn"), (6, "noreturn")])
        self.assertEqual(len(self.rows("decl_specifiers")), 4)

    def test_trait_operands(self):
        self.load_fixture("trait_operands")
        self.extract(self.command())
        names = dict(self.rows("types"))
        texts = {node: text for node, text, _ in self.rows("expr_text")}
        children = {(parent, child) for parent, child, *_ in self.rows("expr_child")}
        rows = self.rows("type_trait_operands")
        for node, _, _, operand in rows:
            if operand != "0":
                self.assertIn((node, operand), children)
        self.assertCountEqual([(texts[node], op, names[t], texts.get(arg)) for node, op, t, arg in rows], [
            ("sizeof a", "sizeof", "int[4]", "a"),
            ("sizeof(int)", "sizeof", "int", None),
            ("sizeof x", "sizeof", "int", "x"),
            ("sizeof(*p)", "sizeof", "double", "(*p)"),
            ("_Alignof(double)", "alignof", "double", None),
            ("_Alignof(struct packet)", "alignof", "struct packet", None),
            ("sizeof(struct packet)", "sizeof", "struct packet", None),
        ])

    def test_trait_array_operands(self):
        self.source.write_text("""\
typedef int Word;
int measure(int n) {
    int a[4], vla[n];
    return sizeof a + sizeof(vla) + sizeof(int[n]) + sizeof(Word)
         + sizeof(int (*)[n]) + __alignof__(a) + _Alignof(int[n]) + _Alignof(vla);
}
""")
        self.extract(self.command())
        names = dict(self.rows("types"))
        self.assertCountEqual([(op, names[t], arg != "0")
                               for _, op, t, arg in self.rows("type_trait_operands")], [
            ("sizeof", "int[4]", True), ("sizeof", "int[n]", True),
            ("sizeof", "int[n]", False), ("sizeof", "int", False),
            ("sizeof", "int (*)[n]", False), ("__alignof", "int[4]", True),
            ("alignof", "int[n]", False), ("alignof", "int[n]", True),
        ])

    def test_generic_selections(self):
        self.load_fixture("generic_selections")
        self.extract(self.command())
        names = dict(self.rows("types"))
        names["0"] = "default"
        texts = {node: text for node, text, _ in self.rows("expr_text")}
        exprs = {node for node, *_ in self.rows("exprs")}
        for node, control, _, chosen in self.rows("generic_selections"):
            self.assertTrue({node, control, chosen} <= exprs)
        for node, _, _, value, _ in self.rows("generic_associations"):
            self.assertIn(value, exprs)
        controls = {node: texts[c] for node, c, *_ in self.rows("generic_selections")}
        self.assertCountEqual([(controls[node], names[t], texts[value])
                               for node, _, t, value in self.rows("generic_selections")],
                              [("x", "int", "2"), ("y", "double", "4"), ("z", "char", "7"),
                               ("a", "int *", "8")])
        self.assertCountEqual([(controls[node], pos, names[t], texts[value], selected)
                               for node, pos, t, value, selected in self.rows("generic_associations")], [
            ("x", "0", "default", "1", "0"), ("x", "1", "int", "2", "1"),
            ("y", "0", "int", "3", "0"), ("y", "1", "double", "4", "1"),
            ("y", "2", "default", "5", "0"),
            ("z", "0", "int", "6", "0"), ("z", "1", "default", "7", "1"),
            ("a", "0", "int *", "8", "1"), ("a", "1", "default", "9", "0"),
        ])

    def test_generic_conversions_and_nesting(self):
        self.source.write_text("""\
typedef int Word;
int choose(const int x, int *p) {
    int a[2];
    return _Generic(x, Word: 1, default: 0)
         + _Generic(a, int *: 2, default: 0)
         + _Generic(const int, const int: 3, default: 0)
         + _Generic(p, default: _Generic(x, int: 4));
}
""")
        self.extract(self.command())
        names = dict(self.rows("types"))
        texts = {node: text for node, text, _ in self.rows("expr_text")}
        texts["0"] = None
        selections = self.rows("generic_selections")
        self.assertCountEqual([(texts[c], names[t], texts[value]) for _, c, t, value in selections], [
            ("x", "int", "1"), ("a", "int *", "2"), (None, "const int", "3"),
            ("p", "int *", "_Generic(x, int: 4)"), ("x", "int", "4"),
        ])
        self.assertCountEqual([(node, value) for node, _, _, value in selections],
                              [(node, value) for node, _, _, value, chosen in self.rows("generic_associations")
                               if chosen == "1"])

    def test_extractor_build(self):
        digest = hashlib.sha256(EXTRACTOR.read_bytes()).hexdigest()
        self.load_fixture("failed_command")
        self.extract(self.command())
        (name, actual, frontend), = self.rows("extractor_builds")
        self.assertEqual((name, actual), ("relic-cpp-extractor", digest))
        self.assertIn("clang version", frontend.lower())
        self.assertFalse(self.rows("variables"))

    def test_project_root(self):
        self.source.write_bytes(b"")
        self.extract(self.command(directory=self.root / "missing"))
        (root,), = self.rows("project_roots")
        self.assertEqual(dict(self.rows("folders"))[root], str(self.root))
        self.assertFalse(self.rows("locations"))

    def test_relative_project_root(self):
        self.source.write_text("int flag;\n")
        self.db = self.root / "facts"
        for options in (["--project-root", "./"], ["--project-root", "."], ["--project-root", "sub/.."], []):
            subprocess.run([EXTRACTOR, self.source, *options, "--"], cwd=self.root,
                           timeout=30, check=True, capture_output=True)
            roots = self.rows("project_roots")
            self.assertEqual([dict(self.rows("folders"))[d] for d, in roots],
                             [str(self.root)] if options else [])
            self.assertEqual([name for _, name, *_ in self.rows("variables")], ["flag"])

    def test_compilation_timings(self):
        self.load_fixture("duplicate_source")
        self.extract(self.command(), self.command(directory=self.root / "missing"), self.command("-Dx=0"))
        first, failed, syntax = self.rows("compilations")
        self.assertEqual([first[-1], failed[-1], syntax[-1]], ["1", "0", "0"])
        rows = self.rows("compilation_timings")
        self.assertCountEqual([(unit, phase) for unit, phase, *_ in rows],
                              [(cmd[0], phase) for cmd in (first, failed, syntax)
                               for phase in ("frontend", "ast", "finish")])
        self.assertTrue(all(float(cpu) >= 0 and float(wall) >= 0 for _, _, cpu, wall in rows))
        self.assertIn([failed[0], "ast", "0", "0"], rows)
        self.assertTrue(any(float(wall) > 0 for unit, _, _, wall in rows if unit == first[0]))

    def test_type_scopes(self):
        self.load_fixture("type_scopes")
        self.extract(self.command())
        scopes = dict(self.rows("type_decl_scopes"))
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        tags = self.rows("tag_decls")
        self.assertCountEqual([(lines[d], name, defn, scopes[d]) for d, _, name, defn in tags], [
            (3, "Packet", "0", "File"), (4, "Packet", "1", "File"),
            (4, "Member", "1", "Record"), (5, "Box", "1", "Typedef"),
            (7, "Color", "1", "File"), (9, "Packet", "1", "Function"),
            (11, "U", "1", "Function"),
        ])
        self.assertEqual(len({t for _, t, name, _ in tags if name == "Packet"}), 2)
        self.assertCountEqual([(lines[d], scopes[d]) for d, _ in self.rows("typedef_decls")],
                              [(5, "File"), (6, "File"), (10, "Function")])

    def test_tag_declarators(self):
        self.source.write_text("""\
struct F;
typedef struct { int a; } A;
typedef struct Foo* FooPtr;
struct B { int a; } b;
typedef int Count;
void g(struct H *p);
void f(struct F *p);
""")
        self.extract(self.command())
        scopes = dict(self.rows("type_decl_scopes"))
        self.assertCountEqual([(name, scopes[d]) for d, _, name, _ in self.rows("tag_decls")],
                              [("F", "File"), ("", "Typedef"), ("Foo", "Typedef"),
                               ("B", "File"), ("H", "Prototype")])

    def test_embedded_tag_scopes(self):
        self.source.write_text("""\
int x = sizeof(struct S { int a; }); typedef int T;
typedef struct A *(*F)(struct B *);
void (*fp)(struct Hidden *);
void g(struct H { struct I { int n; } i; } *p);
void f(void) { void g2(struct H2 *p); }
int size(void) { return sizeof(struct Y { int n; }); }
""")
        self.extract(self.command())
        scopes = dict(self.rows("type_decl_scopes"))
        self.assertCountEqual([(name, scopes[d]) for d, _, name, _ in self.rows("tag_decls")],
                              [("S", "File"), ("A", "Typedef"), ("B", "Prototype"),
                               ("Hidden", "Prototype"), ("H", "Prototype"), ("I", "Record"),
                               ("H2", "Prototype"), ("Y", "Function")])

    def test_tags_inside_type_operands(self):
        self.source.write_text("""\
void f(int a[sizeof(struct S { int n; })]);
void g(typeof(struct P { int n; }) *p);
typedef int A[sizeof(struct T { int n; })];
typedef typeof(struct U { int n; }) V;
""")
        self.extract(self.command("-std=gnu11"))
        scopes = dict(self.rows("type_decl_scopes"))
        self.assertCountEqual([(name, scopes[d]) for d, _, name, _ in self.rows("tag_decls")],
                              [("S", "Prototype"), ("P", "Prototype"),
                               ("T", "Typedef"), ("U", "Typedef")])

    def test_typedef_forms(self):
        self.source.write_text("""\
typedef int Number, *Pointer;
typedef Number Number;
typedef struct { int a; } Record;
typedef int (*Callback)(int);
#define WORD int
WORD n;
""")
        self.extract(self.command())
        forms = dict(self.rows("typedef_forms"))
        self.assertCountEqual([(name, forms[a]) for a, name, *_ in self.rows("typedefs")],
                              [(name, "typedef") for name in
                               ("Number", "Pointer", "Number", "Record", "Callback")])
        self.assertEqual(len(forms), 5)
        self.source.write_text("typedef int Count;\nusing Size = Count;\n")
        self.extract(self.command("-x", "c++", "-std=c++17"))
        forms = dict(self.rows("typedef_forms"))
        self.assertCountEqual([(name, forms[a]) for a, name, *_ in self.rows("typedefs")],
                              [("Count", "typedef"), ("Size", "using")])

    def test_line_counts(self):
        self.load_fixture("line_counts")
        self.extract(self.command())
        sizes = {node: (int(total), int(code), int(comments))
                 for node, total, code, comments in self.rows("line_counts")}
        (file, _), = self.rows("files")
        (fn, *_), = self.rows("func_decls")
        (var, *_), = self.rows("var_decls")
        self.assertEqual(sizes[file], (10, 5, 5))
        self.assertEqual(sizes[fn], (5, 3, 3))
        self.assertEqual(sizes[var], (1, 1, 0))
        self.assertEqual([sizes[node] for node, *_ in self.rows("enum_constants")], [(1, 1, 0)] * 2)

    def test_physical_line_counts(self):
        self.source.write_bytes(b'#include "empty.h"\r\n#line 300 "mapped.c"\r\n'
                                b'char *s = "/*literal*/";\r\n#if 0\r\nint hidden;\r\n#endif\r\n'
                                b'/* first\r\n\r\nlast */\r\nint n; // no newline')
        (self.root / "empty.h").write_bytes(b"")
        self.extract(self.command())
        files = dict(self.rows("files"))
        self.assertCountEqual([(Path(files[node]).name, total, code, comments)
                               for node, total, code, comments in self.rows("line_counts") if node in files],
                              [("empty.h", "0", "0", "0"), ("unit.c", "10", "7", "4")])

    def test_line_count_tokens(self):
        (self.root / "sub").mkdir()
        (self.root / "sub/a.h").write_text("int a;\n")
        self.source.write_bytes(b'#include <sub//a.h>\n#warning text /* message\nint n = 12\\\n34;\n')
        self.extract(self.command("-I", str(self.root)))
        files = dict(self.rows("files"))
        sizes = {node: (total, code, comments) for node, total, code, comments in self.rows("line_counts")}
        source, = [f for f, path in files.items() if path == str(self.source)]
        self.assertEqual(sizes[source], ("4", "4", "0"))
        names = {v: name for v, name, *_ in self.rows("variables")}
        self.assertEqual([sizes[d] for d, v, _ in self.rows("var_decls") if names[v] == "n"],
                         [("2", "2", "0")])

    def test_line_count_skipped_diagnostic_and_header_test(self):
        self.source.write_text("#if 0\n#error text /* first\nsecond */\n#endif\n"
                               "int n;\n#if __has_include(<sys//types.h>)\n#endif\n")
        self.extract(self.command())
        (file, _), = self.rows("files")
        self.assertIn([file, "7", "6", "2"], self.rows("line_counts"))

    def test_generated_nodes(self):
        self.load_fixture("generated_nodes")
        self.extract(self.command())
        generated = dict(self.rows("generated_nodes"))
        exprs = {e: kind for e, kind, _ in self.rows("exprs")}
        for kind, reason in [("ImplicitCastExpr", "Conversion"), ("OpaqueValueExpr", "Reuse")]:
            self.assertEqual({e for e, k in exprs.items() if k == kind},
                             {e for e, r in generated.items() if r == reason})
            self.assertIn(reason, generated.values())
        self.assertIn("CStyleCastExpr", exprs.values())
        self.assertTrue(all(e not in generated for e, k in exprs.items()
                            if k in {"DeclRefExpr", "CStyleCastExpr", "ParenExpr"}))
        self.assertEqual([name for f, name, *_ in self.rows("functions")
                          if generated.get(f) == "Function"], ["__builtin_abs"])
        self.assertEqual([name for f, name, *_ in self.rows("fields")
                          if generated.get(f) == "Field"], [""])

    def test_generated_initializer(self):
        self.source.write_text("int a[1][2] = { 1, 2 }; int b[1][2] = { { 1, 2 } };")
        self.extract(self.command())
        (inner, kind), = self.rows("generated_nodes")
        self.assertEqual(kind, "Initializer")
        roots = {v: e for v, e, _ in self.rows("var_inits")}
        a, = [roots[v] for v, name, *_ in self.rows("variables") if name == "a"]
        self.assertEqual([p for p, child, *_ in self.rows("element_inits") if child == inner], [a])

    def test_generated_union_literal(self):
        self.source.write_text("""\
typedef union { int *i; float *f; } U __attribute__((transparent_union));
void g(U);
void h(int *p) { g(p); g((U){.i=p}); }
enum { N = 4 };
""")
        self.extract(self.command())
        generated = dict(self.rows("generated_nodes"))
        for kind, reason in [("CompoundLiteralExpr", "Literal"), ("InitListExpr", "Initializer"),
                             ("ConstantExpr", "Constant")]:
            self.assertCountEqual([generated.get(e) for e, k, _ in self.rows("exprs") if k == kind],
                                  [reason] if reason == "Constant" else [reason, None])

    def test_generated_member_and_function_name(self):
        self.source.write_text("""\
struct W { union { int n; }; };
int f(struct W *w) { return w->n; }
const char *name(void) { return __func__; }
const char *literal(void) { return "name"; }
""")
        self.extract(self.command())
        generated = dict(self.rows("generated_nodes"))
        exprs = {e: k for e, k, _ in self.rows("exprs")}
        self.assertCountEqual([(exprs[p], exprs[c], generated[c]) for p, c, *_ in self.rows("expr_child")
                               if generated.get(c) in {"Member", "Literal"}],
                              [("MemberExpr", "MemberExpr", "Member"),
                               ("PredefinedExpr", "StringLiteral", "Literal")])

    def test_expression_owners(self):
        self.load_fixture("expression_owners")
        self.extract(self.command())
        names = {v: n for v, n, *_ in self.rows("variables")}
        owners = {d: names[v] for d, v, _ in self.rows("var_decls")}
        owners.update({f: n for f, n, *_ in self.rows("fields") + self.rows("enum_constants")})
        owners.update({d: "alias" for d, _ in self.rows("typedef_decls")})
        owners.update({e: op for e, op, *_ in self.rows("type_trait_operands")})
        owners.update({d: "assert" for d, *_ in self.rows("static_asserts")})
        text = {e: t for e, t, _ in self.rows("expr_text")}
        exprs = {e: k for e, k, _ in self.rows("exprs")}
        rows = self.rows("expr_owners")
        self.assertCountEqual([(owners[o], role, text[e]) for e, o, role in rows], [
            ("N", "EnumValue", "3 + 1"), ("f", "Width", "N"), ("t", "Bound", "N"),
            ("alias", "Bound", "N"), ("b", "Bound", "N"), ("a", "Bound", "n"),
            ("p", "Bound", "n"), ("sizeof", "Bound", "n+1"),
            ("assert", "Condition", "N == 4"), ("assert", "Message", '"test"'),
            ("value", "Initializer", "42")])
        self.assertEqual([exprs[e] for e, _, role in rows if role == "Initializer"],
                         ["ImplicitCastExpr"])
        self.assertTrue(all(e in exprs for e, _, _ in rows))

    def test_shared_type_operand(self):
        self.source.write_text("typeof(1) x, y; _Alignas(8) int z; int a[2] = {1,2};")
        self.extract(self.command())
        rows = self.rows("expr_owners")
        uses = [(e, o) for e, o, role in rows if role == "TypeOf"]
        self.assertEqual(len({o for _, o in uses}), 2)
        self.assertEqual(len({e for e, _ in uses}), 1)
        (attr, _, expr), = self.rows("attribute_arg_exprs")
        self.assertIn([expr, attr, "Alignment"], rows)
        self.assertTrue({e for e, _, _ in rows} <= {e for e, *_ in self.rows("exprs")})

    def test_expression_owners_in_type_operands(self):
        self.source.write_text("""\
enum { N = 4 };
int (*(*fp)(void))[N];
typeof(N + 1) (*gp)(void);
void f(int n, __builtin_va_list ap) {
 (void)__builtin_va_arg(ap, int (*)[n + 1]);
 (void)_Generic(&(int[4]){0}, int (*)[3 + 1]: 1, default: 0);
 (void)__builtin_types_compatible_p(int[2 + 2], int[4]);
}
_Alignas(typeof(1 + 2)) int x;
_Atomic(typeof(3)) y;
""")
        self.extract(self.command())
        text = {e: value for e, value, _ in self.rows("expr_text")}
        owners = {e: k for e, k, _ in self.rows("exprs")}
        owners.update({d: "var" for d, *_ in self.rows("var_decls")})
        owners.update({a: name for a, _, name, _ in self.rows("attributes")})
        self.assertCountEqual([(owners[o], text[e]) for e, o, role in self.rows("expr_owners")
                               if role in {"Bound", "TypeOf"}], [
            ("var", "N"), ("var", "(N + 1)"), ("VAArgExpr", "n + 1"),
            ("CompoundLiteralExpr", "4"), ("GenericSelectionExpr", "3 + 1"),
            ("TypeTraitExpr", "2 + 2"), ("TypeTraitExpr", "4"),
            ("_Alignas", "(1 + 2)"), ("var", "(3)")])

    def test_function_and_array_declared_through_typeof(self):
        self.source.write_text("int f(void); typeof(f) g; enum { N = 4 }; typeof(int[N]) x;")
        self.extract(self.command())
        names = {node: name for node, name, *_ in self.rows("functions") + self.rows("variables")}
        owners = {d: names[node] for d, node, _ in self.rows("func_decls") + self.rows("var_decls")}
        text = {e: t for e, t, _ in self.rows("expr_text")}
        self.assertCountEqual([(owners[o], role, text[e]) for e, o, role in self.rows("expr_owners")
                               if o in owners], [("g", "TypeOf", "(f)"), ("x", "Bound", "N")])

    def test_linker_symbols_by_target(self):
        self.load_fixture("linker_symbols")
        (self.root / "shared.h").write_text("int from_header(void);")
        self.source.write_text('#include "shared.h"\n' + self.source.read_text())
        self.extract(self.command("-target", "x86_64-linux-gnu"),
                     self.command("-target", "x86_64-apple-darwin"))
        targets = {unit: arg for unit, _, arg in self.rows("compilation_args")
                   if arg.startswith("x86_64-")}
        names = {node: name for node, name, *_ in self.rows("functions") + self.rows("variables")}
        self.assertCountEqual([(targets[u], names[e], symbol, flag)
                               for u, e, symbol, flag in self.rows("linker_symbols")],
                              [(target, name, prefix + name, "0")
                               for target, prefix in [("x86_64-linux-gnu", ""), ("x86_64-apple-darwin", "_")]
                               for name in ("count", "plain", "from_header")] +
                              [(target, name, label, "1") for target in targets.values()
                               for name, label in [("renamed", "entry"), ("data", "data_slot")]])

    def test_linker_symbols_storage(self):
        self.source.write_text("""\
static int file;
int run(int a) {
    extern int shared;
    static int local;
    int x = a;
    return shared + local + x + file;
}
""")
        self.extract(self.command("-target", "x86_64-linux-gnu"))
        self.assertCountEqual([symbol for _, _, symbol, _ in self.rows("linker_symbols")],
                              ["file", "run", "shared"])

    def test_linker_symbol_extensions(self):
        self.source.write_text("""\
int choose(int n) __attribute__((overloadable));
int choose(double d) __attribute__((overloadable));
__attribute__((target("default"))) int f(void) { return 0; }
__attribute__((target("avx2"))) int f(void) { return 1; }
int g(void) { int h(void) __asm__("local_label"); return f() + h(); }
""")
        self.extract(self.command("-target", "x86_64-linux-gnu"))
        self.assertCountEqual([(symbol, label) for _, _, symbol, label in self.rows("linker_symbols")],
                              [("_Z6choosei", "0"), ("_Z6choosed", "0"), ("f", "0"),
                               ("g", "0"), ("local_label", "1")])

    def test_attribute_argument_labels(self):
        self.load_fixture("attribute_labels")
        self.extract(self.command())
        names = {a: name for a, _, name, _ in self.rows("attributes")}
        args = {(a, pos): text for a, pos, text in self.rows("attribute_args")}
        self.assertCountEqual([(names[a], pos, label, args[a, pos])
                               for a, pos, label in self.rows("attribute_arg_labels")], [
            ("availability", "1", "introduced", "introduced=10.15"),
            ("availability", "2", "deprecated", "deprecated=11.0"),
            ("availability", "4", "message", 'message="x=y"'),
            ("external_source_symbol", "0", "language", 'language="Swift"'),
            ("external_source_symbol", "1", "defined_in", 'defined_in="Test"')])
        self.assertEqual([(names[a], pos, name) for a, pos, name in self.rows("attribute_arg_names")],
                         [("format", "0", "printf")])

    def test_attribute_label_macro_name(self):
        self.source.write_text("""\
#define INTRO introduced
void f(void) __attribute__((availability(macos, INTRO=10.15)));
int check(int x) __attribute__((diagnose_if(x == 0, "test", "warning")));
""")
        self.extract(self.command())
        (attr, pos, label), = self.rows("attribute_arg_labels")
        self.assertEqual((pos, label), ("1", "INTRO"))
        self.assertIn([attr, pos, "INTRO=10.15"], self.rows("attribute_args"))

    def test_attribute_labels_follow_written_tokens(self):
        self.source.write_text("""\
#define VERSION introduced=10.12
void other(void) __attribute__((availability(macos, VERSION)));
[[clang::availability(macos, introduced /* since */ = 10.10)]] void start(void);
int data __attribute__((section("key=value")));
""")
        self.extract(self.command("-std=c23"))
        (attr, pos, label), = self.rows("attribute_arg_labels")
        self.assertEqual((pos, label), ("1", "introduced"))
        self.assertIn([attr, pos, "introduced /* since */ = 10.10"], self.rows("attribute_args"))

    def test_expression_owners_in_range_loop(self):
        self.source.write_text("""\
int total(int (&values)[3]) {
    int sum = 0;
    for (int x : values)
        sum += x;
    return sum;
}
""")
        self.extract(self.command("-x", "c++", "-std=c++17"))
        names = {v: n for v, n, *_ in self.rows("variables")}
        sites = {s: names[v] for s, v, _ in self.rows("var_decls")}
        roots = self.rows("expr_owners")
        self.assertEqual([sites[d] for _, d, role in roots if role == "Initializer"], ["sum"])
        self.assertTrue({e for e, _, _ in roots} <= {e for e, *_ in self.rows("exprs")})

    def test_nested_initializers(self):
        self.load_fixture("nested_initializers")
        self.extract(self.command())
        self.assertCountEqual(self.initializer_paths(), [
            ("outer.obj.a", "1"), ("outer.obj.b", "2"), ("outer.items[2].b", "3"),
            ("outer.items[3].a", "4"), ("outer.items[3].b", "5"), ("outer.tail", "6"),
            ("table[1].a", "7"), ("table[1].b", "8"), ("table[3].b", "9"),
            ("grid[1][0]", "10"), ("grid[1][1]", "11"),
            ("nested.obj.b", "12"), ("nested.tail", "13"),
            ("repeated.obj.a", "14"), ("repeated.obj.b", "15"), ("repeated.obj.a", "16"),
            ("mixed.items[1].a", "17"), ("mixed.items[1].b", "18"), ("choice.pair.b", "19"),
            ("flat[0].a", "20"), ("flat[0].b", "21"), ("flat[1].a", "22"), ("flat[1].b", "23"),
        ])
        # In .obj.a = 1, 2 the second value is positional inside obj.
        fields = {fid: name for fid, name, *_ in self.rows("fields")}
        rows = self.rows("field_inits")
        roots = {vid: expr for vid, expr, _ in self.rows("var_inits")}
        root, = [roots[vid] for vid, name, *_ in self.rows("variables") if name == "outer"]
        obj, = [child for parent, child, field, *_ in rows if parent == root and fields[field] == "obj"]
        spans = {expr: tuple(map(int, coords)) for expr, _, *coords in self.rows("locations")}
        self.assertEqual(spans[root], (6, 22, 6, 64))  # { .obj.a = 1, ... }
        self.assertEqual(spans[obj], (6, 28, 6, 33))   # .a = 1
        grid, = [roots[vid] for vid, name, *_ in self.rows("variables") if name == "grid"]
        row, = [child for parent, child, *_ in self.rows("element_inits") if parent == grid]
        self.assertEqual(spans[grid], (8, 18, 8, 36))  # { [1][0] = 10, 11 }
        self.assertEqual(spans[row], (8, 23, 8, 30))   # [0] = 10, through the last digit
        for agg, expected in [(root, [("obj", "0", "1"), ("items", "1", "1"), ("tail", "2", "0")]),
                              (obj, [("a", "0", "1"), ("b", "1", "0")])]:
            self.assertCountEqual([(fields[fid], pos, flag) for parent, _, fid, pos, flag in rows
                                   if parent == agg], expected)

    def test_nested_range_initializers(self):
        self.source.write_text("""\
struct Pair { int a, b; };
struct Pair table[3] = { [1 ... 2].a = 7, 8 };
struct Pair grid[2][2] = { [0 ... 1][0 ... 1].a = 9, 10 };
int simple[5] = { [1 ... 3] = 11, 12 };
struct Pair whole[3] = { [1 ... 2] = 13, 14 };
struct Pair rows[2][2] = { [0 ... 1][0] = 15, 16, 17 };
""")
        self.extract(self.command("-std=gnu11"))
        self.assertCountEqual(self.initializer_paths(), [
            ("table[1].a", "7"), ("table[2].a", "7"), ("table[2].b", "8"),
            ("grid[0][0].a", "9"), ("grid[0][1].a", "9"), ("grid[1][0].a", "9"),
            ("grid[1][1].a", "9"), ("grid[1][1].b", "10"),
            ("simple[1]", "11"), ("simple[2]", "11"), ("simple[3]", "11"), ("simple[4]", "12"),
            ("whole[1].a", "13"), ("whole[1].b", "14"), ("whole[2].a", "13"), ("whole[2].b", "14"),
            ("rows[0][0].a", "15"), ("rows[0][0].b", "16"), ("rows[1][0].a", "15"),
            ("rows[1][0].b", "16"), ("rows[1][1].a", "17"),
        ])
        text = {expr: value for expr, value, _ in self.rows("expr_text")}
        self.assertCountEqual([(index, pos, flag) for _, expr, index, pos, flag in self.rows("element_inits")
                               if text.get(expr) in {"11", "12"}],
                              [("1", "0", "1"), ("2", "0", "1"), ("3", "0", "1"), ("4", "1", "0")])

    def test_omitted_braces(self):
        self.source.write_text("""\
struct Pair { int a, b; };
struct Outer { struct Pair obj; int tail; } s = { .obj.a = 1, 2, 3 };
struct Pair p[2] = { [1] = 4, 5 };
struct Anon { int : 2; struct { struct Pair xy; }; int next; };
struct Anon anon = { .xy.b = 6, 7 };
struct Anon flat = {8, 9, 10};
struct Text { char buf[5]; int tag; } t = {"abc", 11};
void copy(struct Pair other) { struct Outer local = { other, 12 }; }
""")
        self.extract(self.command())
        self.assertCountEqual(self.initializer_paths(), [
            ("s.obj.a", "1"), ("s.obj.b", "2"), ("s.tail", "3"), ("p[1].a", "4"), ("p[1].b", "5"),
            ("anon.xy.b", "6"), ("anon.next", "7"), ("flat.xy.a", "8"), ("flat.xy.b", "9"),
            ("flat.next", "10"), ("t.buf", '"abc"'), ("t.tag", "11"),
            ("local.obj", "other"), ("local.tail", "12"),
        ])

    def test_nested_field_order_per_compilation(self):
        self.source.write_text("""\
struct Pair {
#ifdef FLIP
    int b, a;
#else
    int a, b;
#endif
};
struct Outer { struct Pair obj; } x = {1, 2};
""")
        self.extract(self.command(), self.command("-DFLIP"), self.command())
        self.assertEqual(len(self.rows("compilations")), 2)
        self.assertEqual(len(self.rows("field_inits")), 6)
        fields = {fid: name for fid, name, *_ in self.rows("fields")}
        text = {expr: value for expr, value, _ in self.rows("expr_text")}
        for unit, *_ in self.rows("compilations"):
            nodes = {node for owner, node in self.membership() if owner == unit}
            flags = [arg for owner, _, arg in self.rows("compilation_args") if owner == unit]
            actual = [(fields[field], text[child]) for agg, child, field, *_ in self.rows("field_inits")
                      if agg in nodes and fields[field] != "obj"]
            self.assertCountEqual(actual, [("b", "1"), ("a", "2")] if "-DFLIP" in flags
                                  else [("a", "1"), ("b", "2")])

    def test_braced_values_and_vectors(self):
        self.source.write_text("""\
struct Text { char buf[5]; int tag; } t = { {"abc"}, {1} };
typedef int V __attribute__((vector_size(16)));
struct S { V v; int n; } s = {2, 3, 4, 5, 6};
int excess[2] = {7, 8, 9};
""")
        self.extract(self.command())
        self.assertCountEqual(self.initializer_paths(), [
            ("t.buf", '"abc"'), ("t.tag", "1"), ("s.v[0]", "2"), ("s.v[1]", "3"),
            ("s.v[2]", "4"), ("s.v[3]", "5"), ("s.n", "6"), ("excess[0]", "7"), ("excess[1]", "8"),
        ])
        # 9 is written in the source but has no destination in the array.
        self.assertIn("9", [text for _, text, _ in self.rows("expr_text")])

    def test_embed_in_initializer(self):
        (self.root / "three.bin").write_bytes(b"abc")
        self.source.write_text("""\
struct Pair { int a, b; } p[] = {
#embed "three.bin"
,9};
int bytes[] = {
#embed "three.bin"
,10};
""")
        self.extract(self.command("-std=c23"))
        embeds = self.rows("embeds")
        self.assertEqual(len({entry for entry, *_ in embeds}), 2)
        self.assertEqual({(name, angled, Path(path).resolve()) for _, name, angled, path in embeds},
                         {("three.bin", "0", self.root / "three.bin")})
        paths = self.initializer_paths()
        self.assertCountEqual([path for path, _ in paths],
                              ["p[0].a", "p[0].b", "p[1].a", "p[1].b",
                               "bytes[0]", "bytes[1]", "bytes[2]", "bytes[3]"])
        self.assertCountEqual([(path, text) for path, text in paths if text in {"9", "10"}],
                              [("p[1].b", "9"), ("bytes[3]", "10")])

    def test_whole_object_initializers(self):
        self.source.write_text("""\
typedef int VI __attribute__((vector_size(16)));
typedef unsigned VU __attribute__((vector_size(16)));
struct S { VI v; int n; };
void f(VU u) { struct S s = {u, 7}; }
struct P { int a, b; };
void g(struct P p) {
    struct P { int a, b; };
    struct O { struct P x; int t; } o = {p, 3};
}
char str[] = {"abc"};
int scalar = {5};
""")
        self.extract(self.command("-std=c23"))
        self.assertCountEqual(self.initializer_paths(), [
            ("s.v", "u"), ("s.n", "7"), ("o.x", "p"), ("o.t", "3"), ("str", '"abc"'), ("scalar", "5"),
        ])

    def test_compound_literal_initializers(self):
        self.source.write_text("""\
struct S { int x; };
struct S s = (struct S){.x = 1};
char *p = (char[]){"abc"};
""")
        self.extract(self.command())
        literals = {expr for expr, kind, _ in self.rows("exprs") if kind == "CompoundLiteralExpr"}
        children = {child for parent, child, *_ in self.rows("expr_child") if parent in literals}
        text = {expr: value for expr, value, _ in self.rows("expr_text")}
        self.assertCountEqual([text[child] for child in children], ['{.x = 1}', '"abc"'])
        self.assertEqual([text[value] for agg, value, *_ in self.rows("field_inits") if agg in children], ["1"])

    def test_anonymous_fields_in_one_macro(self):
        self.source.write_text("""\
#define DECL struct A {union { int field; }; }; struct B {union { int other; }; };
DECL
struct A first = {.field=7};
struct B second = {.other=8};
""")
        self.extract(self.command())
        ids = {fid for fid, name, *_ in self.rows("fields") if not name}
        self.assertEqual(len(ids), 2)
        self.assertCountEqual(self.initializer_paths(), [("first.field", "7"), ("second.other", "8")])

    def test_enum_references(self):
        self.load_fixture("enum_references")
        self.extract(self.command())
        files = {fid: Path(path).name for fid, path in self.rows("files")}
        sites = {node: (files[fid], int(line), int(col)) for node, fid, line, col, *_ in self.rows("locations")}
        owners = {fid: name for fid, name, *_ in self.rows("functions")}
        owners["0"] = ""
        constants = {cid: (name, value) for cid, name, value, *_ in self.rows("enum_constants")}
        refs = self.rows("decl_refs_enum_const")
        # V and ALIAS share a value. The V inside check shadows the first V.
        self.assertCountEqual(
            [(sites[expr][1:], sites[cid], owners[fn]) for expr, cid, fn in refs],
            [((3, 27), ("unit.c", 3, 10), ""), ((4, 11), ("unit.c", 3, 10), ""),
             ((5, 13), ("unit.c", 3, 19), ""), ((10, 10), ("unit.c", 8, 12), "check"),
             ((10, 20), ("unit.c", 3, 19), "check"), ((11, 21), ("unit.c", 8, 12), "check"),
             ((15, 25), ("unit.c", 3, 10), "pair"), ((15, 29), ("unit.c", 3, 19), "pair"),
             ((20, 25), ("flags.h", 3, 18), "flag")],
        )
        text = {expr: name for expr, name, _ in self.rows("expr_text")}
        values = {expr: value for expr, value, _ in self.rows("const_values")}
        for expr, cid, fn in refs:
            self.assertEqual((text[expr], values[expr]), constants[cid])
            self.assertIn([expr, "DeclRefExpr", fn], self.rows("exprs"))
        var_refs = self.rows("decl_refs_var")
        self.assertCountEqual([(text[expr], owners[fn]) for expr, _, fn in var_refs],
                              [("x", "check"), ("V", "variable")])
        self.assertTrue(constants.keys().isdisjoint(var for _, var, _ in var_refs))

    def test_same_enum_in_two_files(self):
        other = self.root / "other.c"
        for source, name in [(self.source, "a"), (other, "b")]:
            source.write_text(f"enum E {{ V = 7 }}; int {name} = V;\n"
                              f"enum E *p{name}, list{name}[2]; void (*cb{name})(enum E);\n")
        self.relic("create-db", self.source, other, "--lang", "cpp", "--project-root", self.root,
                   "-o", self.db)
        refs = self.rows("decl_refs_enum_const")
        self.assertEqual(len({cid for _, cid, _ in refs}), 2)
        for expr, cid, _ in refs:
            locations = self.rows("locations")
            file_id, = [file for node, file, *_ in locations if node == expr]
            self.assertEqual([file for node, file, *_ in locations if node == cid], [file_id])
        enum_types = {tid for _, _, _, tid, _ in self.rows("enum_constants")}
        self.assertEqual(len(enum_types), 2)
        for relation in ("derived_types", "func_param_types"):
            edges = [(tid, base) for tid, _, base in self.rows(relation) if base in enum_types]
            self.assertEqual(len({tid for tid, _ in edges}), 4 if relation == "derived_types" else 2)
            self.assertEqual(len(edges), len({tid for tid, _ in edges}))

    def test_shared_enum_attributes(self):
        (self.root / "shared.h").write_text("enum E { V __attribute__((deprecated)) = 1 };\n")
        other = self.root / "other.c"
        self.source.write_text('#include "shared.h"\nint a = V;\n')
        other.write_text('#include "shared.h"\nint b = V;\n')
        self.relic("create-db", self.source, other, "--lang", "cpp", "--project-root", self.root,
                   "-o", self.db)
        (cid, *_), = self.rows("enum_constants")
        self.assertEqual([target for _, target, _ in self.rows("decl_refs_enum_const")], [cid, cid])
        self.assertEqual([(target, name) for _, target, name, _ in self.rows("attributes")],
                         [(cid, "deprecated")])

    def test_unchanged_enum_value_in_different_builds(self):
        # A is still 0 and its use still has type int when B is present.
        self.source.write_text("enum E { A\n#ifdef EXTRA\n, B\n#endif\n};\nint n = A;\n")
        self.extract(self.command("-std=c17"), self.command("-std=c17", "-DEXTRA"))
        constants = self.rows("enum_constants")
        for unit, *_ in self.rows("compilations"):
            nodes = {node for owner, node in self.membership() if owner == unit}
            flags = [arg for owner, _, arg in self.rows("compilation_args") if owner == unit]
            cid, = [cid for expr, cid, _ in self.rows("decl_refs_enum_const") if expr in nodes]
            tid, = [tid for key, _, _, tid, _ in constants if key == cid]
            self.assertCountEqual([name for _, name, _, enum, _ in constants if enum == tid],
                                  ["A", "B"] if "-DEXTRA" in flags else ["A"])

    def test_switch_enum_changes_with_flags(self):
        with tempfile.TemporaryDirectory() as external:
            (Path(external) / "flags.h").write_text("enum F { OFF, ON\n#ifdef EXTRA\n, MORE\n#endif\n};\n")
            self.source.write_text("""\
#include "flags.h"
void f(enum F e) { switch (e) { case OFF: case ON: break; } }
enum E { V = FLAG };
void g(enum E e) { switch (e) { case V: break; } }
""")
            self.extract(self.command("-I", external, "-DFLAG=1"),
                         self.command("-I", external, "-DFLAG=2", "-DEXTRA"))
        # Only the second compilation of f leaves a value unhandled.
        types = {expr: tid for expr, tid, *_ in self.rows("expr_types")}
        constants = self.rows("enum_constants")
        for unit, *_ in self.rows("compilations"):
            nodes = {node for owner, node in self.membership() if owner == unit}
            flags = [arg for owner, _, arg in self.rows("compilation_args") if owner == unit]
            extra = "-DEXTRA" in flags
            refs = [cid for expr, cid, _ in self.rows("decl_refs_enum_const") if expr in nodes]
            self.assertEqual(len(refs), 3)
            targets = {tid for cid, _, _, tid, _ in constants if cid in refs}
            self.assertTrue(targets.issubset({types[node] for node in nodes if node in types}))
            expected = [("OFF", "0"), ("ON", "1"), ("V", "2" if extra else "1")]
            if extra:
                expected.append(("MORE", "2"))
            self.assertCountEqual([(name, value) for _, name, value, tid, _ in constants if tid in targets],
                                  expected)

    def test_external_enum_reference(self):
        with tempfile.TemporaryDirectory() as external:
            header = Path(external) / "flags.h"
            header.write_text("enum Flag { OFF, ON, ACTIVE = ON };\nenum Other { UNUSED };\n")
            self.source.write_text('#include "flags.h"\n#ifdef WITH_A\nint a = ON;\n#endif\nint b = ON;\n')
            self.extract(self.command("-I", external, "-DWITH_A"), self.command("-I", external))
        # Seeing only ON would make a switch with one case look exhaustive.
        constants = self.rows("enum_constants")
        self.assertCountEqual([(name, value, index) for _, name, value, _, index in constants],
                              [("OFF", "0", "0"), ("ON", "1", "1"), ("ACTIVE", "1", "2")])
        cid, = [cid for cid, name, *_ in constants if name == "ON"]
        names = {vid: name for vid, name, *_ in self.rows("variables")}
        inits = {expr: names[vid] for vid, expr, _ in self.rows("var_inits")}
        self.assertCountEqual(self.rows("decl_refs_enum_const"), [[expr, cid, "0"] for expr in inits])
        for unit, *_ in self.rows("compilations"):
            flags = [arg for owner, _, arg in self.rows("compilation_args") if owner == unit]
            self.assertCountEqual([inits[node] for owner, node in self.membership()
                                   if owner == unit and node in inits],
                                  ["a", "b"] if "-DWITH_A" in flags else ["b"])
        enum_type, = {tid for _, _, _, tid, _ in constants}
        self.assertIn([enum_type, "Enum"], self.rows("user_types"))
        # The include still identifies the external file. Its declarations
        # must not acquire project source locations.
        file, = [f for f, path in self.rows("files") if path == str(header)]
        self.assertFalse(any(f == file for _, f, *_ in self.rows("locations")))

    def test_cpp_enum_references(self):
        self.source.write_text("""\
struct S { enum { value = 5 }; };
enum class State { ok, bad };
int by_object(S s) { return s.value; }
int qualified() { return S::value; }
State example() { return State::ok; }
""")
        self.extract(self.command("-x", "c++", "-std=c++17"))
        constants = {cid: name for cid, name, *_ in self.rows("enum_constants")}
        owners = {fid: name for fid, name, *_ in self.rows("functions")}
        refs = self.rows("decl_refs_enum_const")
        self.assertCountEqual([(constants[cid], owners[fn]) for _, cid, fn in refs],
                              [("value", "by_object"), ("value", "qualified"), ("ok", "example")])
        self.assertEqual(self.rows("member_refs"), [row for row in refs if owners[row[2]] == "by_object"])

    def test_instantiated_enum_references(self):
        self.source.write_text("""\
template<int N> struct S { enum { value = N }; };
int a = S<1>::value;
int b = S<2>::value;
""")
        self.extract(self.command("-x", "c++", "-std=c++17"))
        constants = {cid: value for cid, _, value, *_ in self.rows("enum_constants")}
        values = {expr: value for expr, value, _ in self.rows("const_values")}
        self.assertCountEqual([(values[expr], constants[cid]) for expr, cid, _ in self.rows("decl_refs_enum_const")],
                              [("1", "1"), ("2", "2")])

    def test_opaque_enum(self):
        for suffix, tag in [("cpp", "enum class"), ("c", "enum")]:
            with self.subTest(suffix=suffix):
                first = self.root / f"first.{suffix}"
                second = self.root / f"second.{suffix}"
                first.write_text(f"{tag} E : int; void f(enum E);\n")
                second.write_text(f"{tag} E : int {{ V }}; void f(enum E e) {{}}\n")
                self.relic("create-db", first, second, "--lang", "cpp", "--project-root", self.root,
                           "-o", self.db)
                tid, = [tid for tid, kind in self.rows("user_types") if kind == "Enum"]
                self.assertEqual([param for _, _, param in self.rows("func_param_types")], [tid])

    def test_enum_in_mixed_project(self):
        (self.root / "shared.h").write_text("enum E { V };\n")
        first = self.root / "first.c"
        second = self.root / "second.cpp"
        first.write_text('#include "shared.h"\nint f(enum E e) { return e == V; }\n')
        second.write_text('#include "shared.h"\nint g(E e) { return e == V; }\n')
        self.relic("create-db", first, second, "--lang", "cpp", "--project-root", self.root,
                   "-o", self.db)
        tid, = [tid for tid, kind in self.rows("user_types") if kind == "Enum"]
        (cid, _, _, enum, _), = self.rows("enum_constants")
        self.assertEqual(tid, enum)
        self.assertEqual([target for _, target, _ in self.rows("decl_refs_enum_const")], [cid, cid])

    def test_macro_arguments(self):
        self.load_fixture("macro_arguments")
        self.extract(self.command("-std=gnu11"))
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        uses = {node: (lines[node], name) for node, name, _, kind in self.rows("macro_uses")
                if kind == "expansion"}
        # Each pair gives a slot's text before and after expansion. A macro
        # without parameters has no slots. An empty argument still has one.
        calls = [
            (11, "ZERO", []),
            (12, "IGNORE", [("", "")]),
            (13, "SECOND", [("", ""), ("42", "42")]),
            (14, "THREE", [("1", "1"), ("", ""), ("3", "3")]),
            (15, "THREE", [("1", "1"), ("2", "2"), ("", "")]),
            (16, "THREE", [("", ""), ("", ""), ("", "")]),
            (17, "IGNORE", [("", "")]),
            # IGNORE never substitutes its argument, so EMPTY does not expand.
            (18, "IGNORE", [("EMPTY", "")]),
            (19, "OPTIONAL", [("1", "1"), ("", "")]),
            (20, "OPTIONAL", [("1", "1"), ("", "")]),
            (21, "ONLY", [("", "")]),
            (22, "OPTIONAL", [("", ""), ("", "")]),
            (34, "A", []),
            (34, "B", [("1", "1")]),
            (35, "OUTER", []),
            (35, "A", []),
            (35, "B", [("1", "1")]),
            # REF passes the name NUM to B. PASS expands NUM before B sees it.
            (36, "REF", []),
            (36, "NUM", []),
            (36, "B", [("NUM", "7")]),
            (37, "NUM", []),
            (37, "PASS", [("NUM", "7")]),
            (37, "B", [("7", "7")]),
            (38, "ADD", [("4", "4")]),
            (38, "B", [("4 + 2", "4 + 2")]),
            (39, "PAIR", []),
            (39, "B", [("1", "1")]),
            (39, "B", [("2", "2")]),
            (40, "DROP", []),
            (40, "IGNORE", [("", "")]),
        ]
        self.assertCountEqual(uses.values(), [(line, name) for line, name, _ in calls])
        for phase, relation in enumerate(("macro_args_pre", "macro_args_post")):
            self.assertCountEqual(
                [(uses[node], int(pos), text) for node, pos, text in self.rows(relation)],
                [((line, name), pos, pair[phase]) for line, name, args in calls
                 for pos, pair in enumerate(args)],
            )

    def test_macro_argument_side_effects(self):
        self.source.write_text("""\
#define STR(x) #x
#define CAT(x) v ## x
#define DROP(x) 1
#define BAD(x,y) (x + y)
#define NUM __COUNTER__
#define BOTH(x) int n ## x = (x) + (x)
const char *name = STR(NUM);
int CAT(NUM);
int ignored = DROP(BAD(1));
int count = __COUNTER__;
BOTH(NUM);
int last = __COUNTER__;
""")
        self.extract()
        uses = {node: name for node, name, _, kind in self.rows("macro_uses") if kind == "expansion"}
        self.assertCountEqual(uses.values(), ["STR", "CAT", "DROP", "BOTH", "NUM"])
        self.assertCountEqual([(uses[u], text) for u, _, text in self.rows("macro_args_post")],
                              [("STR", ""), ("CAT", ""), ("DROP", ""), ("BOTH", "1")])
        names = {v: n for v, n, *_ in self.rows("variables")}
        values = {e: text for e, text, _ in self.rows("const_values")}
        init = {names[v]: values[e] for v, e, _ in self.rows("var_inits") if e in values}
        self.assertEqual((init["count"], init["nNUM"], init["last"]), ("0", "2", "2"))

    def test_macro_argument_order(self):
        self.source.write_text("""\
#define REVERSE(x,y) (10*(y)+(x))
#define EMPTY
#define OPTIONAL(x, ...) (__VA_OPT__((x) +) 0)
#define FORWARD(x,...) ((x) + __VA_OPT__(__VA_ARGS__ +) 0)
int rev = REVERSE(__COUNTER__, __COUNTER__);
int none = OPTIONAL(__COUNTER__);
int empty = OPTIONAL(__COUNTER__, EMPTY);
int present = OPTIONAL(__COUNTER__, __COUNTER__);
int more = FORWARD(__COUNTER__, __COUNTER__);
int last = __COUNTER__;
""")
        self.extract(self.command("-std=gnu23"))
        names = {v: n for v, n, *_ in self.rows("variables")}
        values = {e: text for e, text, _ in self.rows("const_values")}
        self.assertEqual({names[v]: values[e] for v, e, _ in self.rows("var_inits")},
                         {"rev": "1", "none": "0", "empty": "0", "present": "3", "more": "9", "last": "6"})

    def test_macro_argument_rescan(self):
        self.source.write_text("""\
#define FORWARD(x,...) sink(x, ## __VA_ARGS__)
#define VALUE __COUNTER__
#define ONLY(...) (0 __VA_OPT__(+1))
#define EMPTY(...) __VA_OPT__()
void sink(int, int);
EMPTY(VALUE)
void run(void) { FORWARD(VALUE, VALUE); }
int present = ONLY(VALUE);
int last = __COUNTER__;
""")
        self.extract(self.command("-std=gnu23"))
        names = {node: name for node, name, _, kind in self.rows("macro_uses") if kind == "expansion"}
        self.assertCountEqual([(names[u], names[p]) for u, p in self.rows("macro_parents")],
                              [("VALUE", "FORWARD"), ("VALUE", "FORWARD"), ("VALUE", "ONLY")])
        self.assertCountEqual([(names[u], pos, text) for u, pos, text in self.rows("macro_args_post")],
                              [("EMPTY", "0", ""), ("FORWARD", "0", "0"),
                               ("FORWARD", "1", ""), ("ONLY", "0", "2")])
        values = {e: text for e, text, _ in self.rows("const_values")}
        self.assertCountEqual([(i, values[e]) for _, i, e, _ in self.rows("call_args")],
                              [("0", "0"), ("1", "1")])

    def test_nested_macro_tokens(self):
        self.source.write_text("""\
#define B(a) (a)
#define NEG(x) B(-x)
#define GLUE(x, y) B(x##y)
#define STR(x) B(#x)
#define SWAP(x, y) B(y - x)
#define NUM 7
#define PASS(x) B(x)
int negative = NEG(-1);
int pasted = GLUE(1, 2);
const char *string = STR(a b);
int reversed = SWAP(3, 8);
int direct = B(1  + /* comment */  2);
int mixed = PASS(1 + NUM + 2);
""")
        self.extract(self.command())
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        uses = {node for node, name, _, kind in self.rows("macro_uses")
                if name == "B" and kind == "expansion"}
        self.assertCountEqual(
            [(lines[node], text) for node, _, text in self.rows("macro_args_pre") if node in uses],
            [(8, "- -1"), (9, "12"), (10, '"a b"'), (11, "8 - 3"),
             (12, "1  + /* comment */  2"), (13, "1 + 7 + 2")],
        )

    def test_comment_boundaries(self):
        self.load_fixture("comments")
        self.extract(self.command())
        starts = {node: (int(line), int(col)) for node, _, line, col, *_ in self.rows("locations")}
        self.assertCountEqual(
            [(starts[node], text, kind) for node, text, kind in self.rows("comments")],
            [
                ((1, 1), "// Test: Keep adjacent comments separate and bind the doc comment to size.", "line"),
                ((2, 1), "// Regression: An inline comment absorbs the next token or binds to the wrong variable.", "line"),
                ((3, 1), "/* hello */", "block"),
                ((4, 1), "/* first */", "block"),
                ((4, 12), "/* second */", "block"),
                ((5, 1), "/** Size in bytes. */", "doc"),
                ((6, 14), "/* units */", "block"),
                ((7, 1), "/* two lines */", "block"),
                ((9, 1), "// trailing line", "line"),
            ],
        )
        variables = {var: name for var, name, *_ in self.rows("variables")}
        self.assertEqual([(starts[comment], variables[var]) for comment, var in self.rows("comment_binding")],
                         [((5, 1), "size")])

    def test_comments_in_inactive_code(self):
        (self.root / "comments.h").write_text("#if 0\n/* hidden */\n#endif\n")
        self.source.write_text("""\
#include "comments.h"
#include "comments.h"
#if 0
const char *s = "// not a comment";
int n; // disabled
#else
int n; // enabled
#endif
""")
        self.extract()
        self.assertCountEqual([text for _, text, _ in self.rows("comments")],
                              ["/* hidden */", "// disabled", "// enabled"])
        self.assertFalse(self.rows("comment_binding"))

    def test_member_documentation(self):
        self.source.write_text("""\
enum E {
    A, B, ///< second
    C     // ordinary
};
struct S {
    /// first line
    /// second line
    int x;
    int y; ///< last
};
""")
        self.extract()
        names = {node: name for table in ("fields", "enum_constants")
                 for node, name, *_ in self.rows(table)}
        texts = {node: text for node, text, _ in self.rows("comments")}
        self.assertCountEqual([(texts[c], names[d]) for c, d in self.rows("comment_binding")],
                              [("///< second", "B"), ("/// first line", "x"),
                               ("/// second line", "x"), ("///< last", "y")])

    def test_member_comment_ownership(self):
        self.source = self.root / "unit.cpp"
        self.source.write_text("""\
struct S {
    /// first
    int x, y; ///< second
    int z; ///< last
};
S instance;
enum E { A, B }; ///< outer enum
struct Outer {
    struct { int a; } s; ///< outer field
};
enum W {
    /// C only
    C,
    D,
    /// E1 only
    E1, E2 ///< E2 only
};
""")
        self.extract()
        names = {node: name for table in ("fields", "enum_constants")
                 for node, name, *_ in self.rows(table)}
        texts = {node: text for node, text, _ in self.rows("comments")}
        self.assertCountEqual([(texts[c], names[d]) for c, d in self.rows("comment_binding") if d in names],
                              [("/// first", "x"), ("///< second", "y"), ("///< last", "z"),
                               ("///< outer field", "s"), ("/// C only", "C"),
                               ("/// E1 only", "E1"), ("///< E2 only", "E2")])

    def test_member_comment_separators(self):
        self.source = self.root / "unit.cpp"
        self.source.write_text("""\
struct S {
    /// lead
    int x /**< X */, y;
    int m, ///< M
        n; ///< N
    /// here
    [[deprecated]] int z;
    int j __attribute__((aligned(8))); ///< J
    int v __attribute__((vector_size(16))); ///< lanes
    int w /* pixels */; ///< width
    /// height
    // NOLINTNEXTLINE
    int h;
};
enum E { A __attribute__((deprecated)), ///< A
         B };
""")
        self.extract()
        names = {node: name for table in ("fields", "enum_constants")
                 for node, name, *_ in self.rows(table)}
        texts = {node: text for node, text, _ in self.rows("comments")}
        self.assertCountEqual([(texts[c], names[d]) for c, d in self.rows("comment_binding")],
                              [("/**< X */", "x"), ("///< M", "m"), ("///< N", "n"),
                               ("/// here", "z"), ("///< J", "j"), ("///< A", "A"),
                               ("///< lanes", "v"), ("///< width", "w"), ("/// height", "h")])

    def test_member_comment_macros(self):
        self.source = self.root / "unit.cpp"
        self.source.write_text("""\
#define DEP [[deprecated]]
#define VEC(N) __attribute__((vector_size(N)))
struct S {
    /// aligned
    alignas(16) int x;
    /// old
    DEP int y;
    int v VEC(16); ///< lanes
    int w /* pixels */; ///< width
    /// height
    // NOLINTNEXTLINE
    int h;
};
""")
        for flags in ([], ["-fparse-all-comments"]):
            with self.subTest(flags=flags):
                self.extract(self.command(*flags))
                names = {node: name for node, name, *_ in self.rows("fields")}
                texts = {node: text for node, text, _ in self.rows("comments")}
                self.assertCountEqual([(texts[c], names[d]) for c, d in self.rows("comment_binding") if d in names],
                                      [("/// aligned", "x"), ("/// old", "y"), ("///< lanes", "v"),
                                       ("///< width", "w"), ("/// height", "h")])

    def test_comments_at_end_of_file(self):
        (self.root / "item.h").write_bytes(b"/* item */int item;\r\n/* end */")
        self.source.write_bytes(b'#include "item.h"\r\n// no final newline')
        self.extract(self.command())
        self.assertCountEqual([text for _, text, _ in self.rows("comments")],
                              ["/* item */", "/* end */", "// no final newline"])

    def test_statement_expression_bodies(self):
        self.load_fixture("statement_expression")
        self.extract(self.command("-std=gnu11"))
        expressions = {node: fn for node, kind, fn in self.rows("exprs") if kind == "StmtExpr"}
        blocks = {node: fn for node, kind, fn in self.rows("stmts") if kind == "CompoundStmt"}
        starts = {node: (int(line), int(col)) for node, _, line, col, *_ in self.rows("locations")}
        self.assertEqual(len(expressions), 5)
        edges = [row for row in self.rows("expr_child") if row[0] in expressions]
        self.assertCountEqual([row[0] for row in edges], list(expressions))
        for expr, block, index, fn in edges:
            self.assertEqual(index, "0")
            self.assertEqual(fn, expressions[expr])
            self.assertEqual(fn, blocks[block])
            # In each fixture expression the opening brace immediately follows '('.
            line, col = starts[expr]
            self.assertEqual(starts[block], (line, col + 1))

    def test_pointer_array_bounds(self):
        self.load_fixture("pointer_bounds")
        self.extract(self.command("-std=gnu11"))
        lines = {node: int(line) for node, _, line, *_ in self.rows("locations")}
        decls = {node: fn for node, kind, fn in self.rows("stmts") if kind == "DeclStmt"}
        text = {node: source for node, source, _ in self.rows("expr_text")}
        exprs = {node: fn for node, _, fn in self.rows("exprs")}
        loads = {cast: ref for cast, kind, ref, _ in self.rows("casts") if kind == "LValueToRValue"}
        refs = {ref for ref, _, _ in self.rows("decl_refs_var")}
        children = {}
        for stmt, child, index, fn in self.rows("stmt_child"):
            if stmt in decls:
                self.assertEqual(decls[stmt], fn)
                self.assertIn(child, exprs)
                self.assertEqual(exprs[child], fn)
                if text[child] in {"count", "cols"}:
                    self.assertIn(loads[child], refs)
                children.setdefault(lines[stmt], []).append((int(index), " ".join(text[child].split())))

        # Initializers keep their AST slots. A typedef use does not re-evaluate
        # the bound from the typedef declaration.
        expected = {
            7: ["q", "count"], 11: ["q", "count"],
            15: ["q", "q", "count", "cols + 1", "cols"],
            16: ["cols"], 17: ["count", "cols"], 18: ["count", "cols"],
            19: ["count"], 20: ["q"], 21: ["q"],
            25: ["q", "count"], 29: ["q", "count"],
            33: ["q", "count"], 38: ["q", "count"],
            43: ["q", "(({ int (*p)[count] = q; p; }))"],
            44: ["q", "count"],
            52: ["cols", "(count)"],
        }
        self.assertEqual({line: sorted(rows) for line, rows in children.items()},
                         {line: list(enumerate(items)) for line, items in expected.items()})
        variables = {var: name for var, name, *_ in self.rows("variables")}
        self.assertCountEqual([variables[var] for var, _ in self.rows("vla_sizes")],
                              ["matrix", "rows"])
        self.assertEqual([(lines[stmt], text[node]) for stmt, node, role, _ in self.rows("stmt_role")
                          if role == "unevaluated"], [(52, "(count)")])

    def test_nested_conditionals(self):
        self.load_fixture("nested_conditionals")
        self.extract(self.command())
        self.assertCountEqual([name for _, name, *_ in self.rows("variables")], ["inner", "middle"])
        self.assertCountEqual(
            self.conditional_rows(),
            [
                (3, "if", 0, 1),
                (4, "if", 0, 0), (5, "elif", 4, 0), (6, "else", 4, 1), (8, "endif", 4, -1),
                (9, "else", 3, 0), (11, "endif", 3, -1),
                (12, "if", 0, 0), (13, "elif", 12, 0), (14, "elif", 12, 1),
                (16, "else", 12, 0), (18, "endif", 12, -1),
                (19, "if", 0, 1), (20, "elif", 19, -1), (21, "endif", 19, -1),
            ],
        )

    def test_skipped_branches(self):
        self.load_fixture("skipped_branches")
        self.extract(self.command("-std=c23"))
        self.assertCountEqual([name for _, name, *_ in self.rows("variables")], ["first", "enabled"])
        self.assertCountEqual(
            self.conditional_rows(),
            [
                (3, "if", 0, 1), (5, "elif", 3, -1), (7, "else", 3, 0), (9, "endif", 3, -1),
                (11, "if", 0, 0),
                (12, "if", 0, -1), (13, "else", 12, -1), (14, "endif", 12, -1),
                (15, "elif", 11, 0), (16, "elif", 11, 1), (18, "elif", 11, -1), (19, "elif", 11, -1),
                (20, "if", 0, -1), (21, "else", 20, -1), (22, "endif", 20, -1),
                (23, "else", 11, 0), (24, "endif", 11, -1),
                (26, "if", 0, 1), (27, "elifdef", 26, -1), (28, "elifndef", 26, -1),
                (29, "else", 26, 0), (30, "endif", 26, -1),
                (32, "if", 0, 0),
                (33, "if", 0, -1), (34, "else", 33, -1), (35, "endif", 33, -1),
                (36, "else", 32, 1), (37, "endif", 32, -1),
                (39, "if", 0, 1), (40, "else", 39, 0),
                (41, "if", 0, -1), (42, "else", 41, -1), (43, "endif", 41, -1),
                (44, "endif", 39, -1),
            ],
        )
        conditions = [(kind, text) for _, kind, text, *_ in self.rows("preproc_conds")]
        self.assertIn(("elifndef", "BAR"), conditions)
        self.assertFalse(self.rows("macro_uses"))

    def test_skipped_directive_tokens(self):
        # Only the last #else is a directive. The others are in a comment
        # and a continued macro definition.
        self.source.write_text(r"""#if 1
#elif 0 // first skipped condition
/*
#else
*/
#define BODY \
#else
#  elif 1 /* hi */ + 2 // later skipped condition
#  el\
se
#endif
""")
        self.extract(self.command())
        self.assertCountEqual(
            self.conditional_rows(),
            [(1, "if", 0, 1), (2, "elif", 1, -1), (8, "elif", 1, -1),
             (9, "else", 1, 0), (11, "endif", 1, -1)],
        )
        conds = self.rows("preproc_conds")
        self.assertCountEqual([text for _, kind, text, *_ in conds if kind == "elif"],
                              ["0", "1 /* hi */ + 2"])
        columns = {node: int(col) for node, _, _, col, *_ in self.rows("locations")}
        self.assertEqual([columns[node] for node, kind, *_ in conds if kind == "else"], [4])

    def test_skipped_macro_names(self):
        self.source.write_text(r"""#if 1
#elifdef FO\
O
#elifndef BAR
#endif
#if 0
#ifdef A
#ifndef FO\
O
#elifndef D
#else
#endif
#elifdef B
#elif 1
#else
#endif
#endif
""")
        self.extract(self.command("-std=c23"))
        self.assertCountEqual(
            self.conditional_rows(),
            [(1, "if", 0, 1), (2, "elifdef", 1, -1), (4, "elifndef", 1, -1), (5, "endif", 1, -1),
             (6, "if", 0, 0), (7, "ifdef", 0, -1), (8, "ifndef", 0, -1),
             (10, "elifndef", 8, -1), (11, "else", 8, -1), (12, "endif", 8, -1),
             (13, "elifdef", 7, -1), (14, "elif", 7, -1), (15, "else", 7, -1),
             (16, "endif", 7, -1), (17, "endif", 6, -1)],
        )
        self.assertCountEqual(
            [(kind, text) for _, kind, text, *_ in self.rows("preproc_conds") if kind.endswith("def")],
            [("elifdef", "FOO"), ("elifndef", "BAR"), ("ifdef", "A"),
             ("ifndef", "FOO"), ("elifndef", "D"), ("elifdef", "B")],
        )

    def test_skipped_header_across_compilations(self):
        (self.root / "switch.h").write_text("#if FLAG\n#elif 0\n#else\n#endif\n")
        self.source.write_text('#include "switch.h"\n')
        self.extract(self.command("-DFLAG=1"), self.command("-DFLAG=0"))
        members = set(self.membership())
        conds = self.rows("preproc_conds")
        outcomes = []
        for unit, *_ in self.rows("compilations"):
            openers = {node: int(taken) for node, kind, _, _, taken in conds
                       if kind == "if" and (unit, node) in members}
            for node, kind, _, opener, taken in conds:
                if kind == "else" and (unit, node) in members:
                    outcomes.append((openers[opener], int(taken)))
        self.assertCountEqual(outcomes, [(1, 0), (0, 1)])

    def test_repeated_header_can_skip_a_previously_selected_block(self):
        # The declaration after the guard makes the second include read
        # the file again. Only the first include evaluates the inner #if.
        (self.root / "guard.h").write_text("""\
#ifndef G
#define G
#if 1
#else
#endif
#endif
int g(void);
""")
        self.source.write_text('#include "guard.h"\n#include "guard.h"\n')
        self.extract(self.command())
        rows = [row for row in self.conditional_rows() if row[0] in (3, 4)]
        self.assertCountEqual(rows, [(3, "if", 0, 1), (4, "else", 3, 0),
                                     (3, "if", 0, -1), (4, "else", 3, -1)])

    def test_partial_unterminated_skipped_block(self):
        self.source.write_text("#if 0\n#if 1\n")
        self.extract(self.command(), allow_partial=True)
        self.assertEqual([status for *_, status in self.rows("compilations")], ["0"])
        self.assertCountEqual(self.conditional_rows(), [(1, "if", 0, 0), (2, "if", 0, -1)])

    def test_filtered_endif_closes_inner_block(self):
        # Only the inner #endif falls outside the project root.
        self.source.write_text(f"""\
#if 1
#if 1
#line 1 "{self.root.parent}/generated.c"
#endif
#line 6 "{self.source}"
#else
int skipped;
#endif
""")
        self.extract(self.command())
        self.assertCountEqual(
            self.conditional_rows(),
            [(1, "if", 0, 1), (2, "if", 0, 1), (6, "else", 1, 0), (8, "endif", 1, -1)],
        )

    def test_partial_invalid_nested_ifdef(self):
        # Clang skips the invalid #ifdef but still enters its #else.
        self.load_fixture("invalid_ifdef")
        self.extract(self.command(), allow_partial=True)
        self.assertEqual([status for *_, status in self.rows("compilations")], ["0"])
        self.assertEqual([name for _, name, *_ in self.rows("variables")], ["selected"])
        self.assertCountEqual(
            self.conditional_rows(),
            [(3, "if", 0, 1), (5, "else", 0, 1), (7, "endif", 0, -1),
             (8, "else", 3, 0), (10, "endif", 3, -1)],
        )

    def test_macro_conditionals(self):
        self.load_fixture("macro_conditionals")
        self.extract(self.command("-std=c23"))
        self.assertCountEqual([name for _, name, *_ in self.rows("variables")],
                              ["defined", "present", "enabled"])
        self.assertCountEqual(
            self.conditional_rows(),
            [
                (4, "ifdef", 0, 1), (6, "else", 4, 0), (8, "endif", 4, -1),
                (9, "ifndef", 0, 0), (11, "else", 9, 1), (13, "endif", 9, -1),
                (14, "if", 0, 0), (15, "elifndef", 14, 0), (17, "elifdef", 14, 1),
                (19, "else", 14, 0), (21, "endif", 14, -1),
            ],
        )

    def test_flag_variants(self):
        self.load_fixture("flag_variants")
        enabled = self.command("-DFLAG=1")
        self.extract(enabled, enabled, self.command("-DFLAG=0"))
        commands = self.rows("compilations")
        self.assertEqual(len(commands), 2)
        self.assertEqual(len({unit for unit, *_ in commands}), 2)
        self.assertEqual(len({file for _, file, *_ in commands}), 1)
        self.assertEqual(len({cond for cond, kind, *_ in self.rows("preproc_conds")
                              if kind == "if"}), 2)

        query = self.root / "variants.dl"
        output = self.relic("query", query, "--db", self.db, "--format", "json")
        self.assertCountEqual(json.loads(output)["result"], [
            dict(flag="-DFLAG=1", name="first", taken=1, fallback=0),
            dict(flag="-DFLAG=0", name="second", taken=0, fallback=1),
        ])

    def test_shared_and_variant_declarations(self):
        self.load_fixture("shared_declarations")
        self.extract(self.command("-DFLAG=0"), self.command("-DFLAG=1"))
        functions = {fid: name for fid, name, *_ in self.rows("functions")}
        self.assertCountEqual(functions.values(), ["stable", "variant", "f"])
        self.assertEqual(len(self.rows("variables")), 1)
        self.assertEqual(len(self.rows("var_decls")), 1)
        self.assertEqual(len(self.rows("returns")), 5)
        values = {expr: value for expr, value, _ in self.rows("const_values")}
        flags = {unit: arg for unit, index, arg in self.rows("compilation_args") if index == "1"}
        self.assertCountEqual(flags.values(), ["-DFLAG=0", "-DFLAG=1"])
        for unit, arg in flags.items():
            nodes = {node for owner, node in self.membership() if owner == unit}
            self.assertEqual([functions[f] for comment, f in self.rows("comment_binding")
                              if comment in nodes], ["stable"])
            self.assertEqual(sum(decl in nodes for decl, *_ in self.rows("var_decls")), 1)
            self.assertCountEqual(
                [(functions[func], values[expr]) for expr, func in self.rows("returns")
                 if expr in nodes],
                [("stable", "7"), ("variant", arg[-1]), ("f", arg[-1])],
            )

    def test_failed_variant_isolated_in_either_order(self):
        self.load_fixture("failed_variant")
        good, bad = self.command("-DBROKEN=0"), self.command("-DBROKEN=1")
        self.extract(good)
        # When success comes first, its rows and ids must survive unchanged.
        metadata = {"compilations", "compilation_args", "compilation_original_args", "diagnostics",
                    "compilation_timings", "compilation_languages"}
        baseline = {p.stem: p.read_bytes() for p in self.db.glob("*.facts")
                    if p.stem not in metadata}
        for order in [(good, bad), (bad, good)]:
            for partial in (True, False):
                with self.subTest(first=order[0]["arguments"][1], allow_partial=partial):
                    self.extract(*order, allow_partial=partial)
                    commands = self.rows("compilations")
                    self.assertEqual([ok for *_, ok in commands],
                                     ["1" if cmd == good else "0" for cmd in order])
                    self.assertCountEqual(self.rows("compilation_languages"),
                                          [[unit, "C"] for unit, *_ in commands])
                    bad_unit, = [unit for unit, _, _, ok in commands if ok == "0"]
                    (owner, index, level, message, file, line, col), = self.rows("diagnostics")
                    self.assertEqual((owner, index, level, file, line, col),
                                     (bad_unit, "0", "fatal", commands[0][1], "6", "10"))
                    self.assertIn("missing.h", message)
                    self.assertEqual(len({file for _, file, *_ in commands}), 1)
                    self.assertCountEqual([row[2] for row in self.rows("compilation_args")
                                           if row[1] == "1"], ["-DBROKEN=0", "-DBROKEN=1"])
                    meta = json.loads((self.db / "relic-db.json").read_text())
                    self.assertEqual(meta["allow_partial"], partial)
                    variables = {var: name for var, name, *_ in self.rows("variables")}
                    self.assertCountEqual(variables.values(),
                                          ["valid", "partial"] if partial else ["valid"])
                    self.assertCountEqual([name for _, name, *_ in self.rows("macros")],
                                          ["INIT", "FAILED"] if partial else ["INIT"])
                    self.assertEqual(any(Path(name).name == "broken.h"
                                         for _, name in self.rows("files")), partial)
                    self.assertEqual(any(name == "missing.h"
                                         for _, name, *_ in self.rows("includes")), partial)
                    (shared, *_), = self.rows("func_decls")
                    for unit, _, _, ok in commands:
                        nodes = {node for owner, node in self.membership() if owner == unit}
                        if ok == "0" and not partial:
                            self.assertFalse(nodes)
                            continue
                        self.assertIn(shared, nodes)
                        self.assertEqual([variables[var] for decl, var, _ in self.rows("var_decls")
                                          if decl in nodes], ["valid" if ok == "1" else "partial"])
                    if order[0] == good and not partial:
                        for name, expected in baseline.items():
                            self.assertEqual((self.db / f"{name}.facts").read_bytes(),
                                             expected, name)

    def test_failed_command_only(self):
        self.load_fixture("failed_command")
        self.extract(self.command())
        (unit, _, _, success), = self.rows("compilations")
        self.assertEqual(success, "0")
        self.assertEqual(self.rows("compilation_languages"), [[unit, "C"]])
        self.assertEqual({p.stem for p in self.db.glob("*.facts") if read_facts(p)},
                         {"compilations", "compilation_args", "compilation_original_args", "files", "folders",
                          "file_folders", "diagnostics", "extractor_builds", "project_roots",
                          "compilation_timings", "compilation_languages"})

    def test_missing_working_directory_between_successes(self):
        self.load_fixture("missing_directory")
        self.extract(self.command("-DVALUE=1"),
                     self.command("-DVALUE=2", directory=self.root / "missing"),
                     self.command("-DVALUE=3"))
        commands = self.rows("compilations")
        (unit, _, severity, message, file, line, col), = self.rows("diagnostics")
        self.assertEqual((unit, severity, file, line, col), (commands[1][0], "error", "0", "0", "0"))
        self.assertIn("working directory", message)
        self.assertEqual([ok for *_, ok in commands], ["1", "0", "1"])
        self.assertCountEqual([value for _, value, _ in self.rows("const_values")],
                              ["1", "3"])
        self.assertEqual({unit for unit, _ in self.membership()},
                         {commands[0][0], commands[2][0]})

    def test_direct_sources_continue_after_failure(self):
        self.load_fixture("direct_sources")
        other = self.root / "other.c"
        args = ["create-db", self.source, other, "--lang", "cpp",
                "--project-root", self.root, "-o", self.db]
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            self.relic(*args)
        self.assertIn("fatal error:", failure.exception.stderr)
        self.assertIn("missing.h", failure.exception.stderr)
        self.assertIn("--allow-partial", failure.exception.stderr)
        self.assertFalse(json.loads((self.db / "relic-db.json").read_text())["allow_partial"])
        self.assertEqual([name for _, name, *_ in self.rows("variables")], ["valid"])
        self.assertEqual([ok for *_, ok in self.rows("compilations")], ["0", "1"])
        self.relic(*args, "--allow-partial")
        self.assertCountEqual([name for _, name, *_ in self.rows("variables")],
                              ["valid", "partial"])
        self.assertEqual([ok for *_, ok in self.rows("compilations")], ["0", "1"])

    def test_working_directory_and_failed_command(self):
        self.load_fixture("working_directories")
        (self.root / "missing").mkdir()
        dirs = [self.root / name for name in ("left", "missing", "right")]
        self.extract(*(self.command("-I.", directory=directory) for directory in dirs))
        self.assertCountEqual(
            [(Path(directory).name, ok) for _, _, directory, ok in self.rows("compilations")],
            [("left", "1"), ("missing", "0"), ("right", "1")],
        )
        self.assertCountEqual([name for _, name, *_ in self.rows("variables")], ["left", "right"])

    def test_header_dependencies_and_preprocessor_events(self):
        self.load_fixture("header_dependencies")
        self.extract(self.command("-DFLAG=0", "-DWORD=char"),
                     self.command("-DFLAG=1", "-DWORD=int"))
        names = {fid: name for fid, name, *_ in self.rows("functions")}
        values = {expr: value for expr, value, _ in self.rows("const_values")}
        self.assertCountEqual([name for _, name, *_ in self.rows("macros")], ["BASE", "ID"])
        self.assertEqual(sum(name == "BASE" for _, name, *_ in self.rows("macro_uses")), 1)
        constants = self.rows("enum_constants")
        for unit, _, _, ok in self.rows("compilations"):
            self.assertEqual(ok, "1")
            nodes = {node for owner, node in self.membership() if owner == unit}
            flag, = [arg[-1] for owner, _, arg in self.rows("compilation_args")
                     if owner == unit and arg.startswith("-DFLAG=")]
            self.assertEqual([(values[expr], value, names[fn]) for expr, cid, fn in self.rows("decl_refs_enum_const")
                              if expr in nodes for key, _, value, *_ in constants if key == cid],
                             [(flag, flag, "value")])
            self.assertTrue(all(mid in nodes for mid, *_ in self.rows("macros")))
            self.assertEqual([text for use, _, text in self.rows("macro_args_post")
                              if use in nodes], [flag])
            self.assertCountEqual(
                [(names[func], values[expr]) for expr, func in self.rows("returns")
                 if expr in nodes],
                [("value", flag), ("size", "4" if flag == "1" else "1"),
                 ("constant", flag), ("expanded", str(7 + int(flag)))],
            )

    def test_equal_branches_keep_source_lines(self):
        self.load_fixture("equal_branches")
        self.extract(self.command("-DFLAG=0"), self.command("-DFLAG=1"))
        lines = {node: line for node, _, line, *_ in self.rows("locations")}
        self.assertCountEqual([lines[expr] for expr, _ in self.rows("returns")], ["5", "7"])

    def test_compiled_and_included_source(self):
        self.load_fixture("included_source")
        wrapper = self.root / "wrapper.c"
        self.relic("create-db", wrapper, self.source, "--lang", "cpp",
                   "--project-root", self.root, "-o", self.db)
        (call, *_), = self.rows("calls")
        self.assertEqual(sum(node == call for _, node in self.membership()), 2)

    def test_equivalent_commands_share_occurrences(self):
        self.load_fixture("equivalent_commands")
        self.extract(self.command("-fPIC"), self.command("-fno-pic"))
        self.assertEqual(len(self.rows("compilations")), 2)
        (call, *_), = self.rows("calls")
        self.assertEqual(sum(node == call for _, node in self.membership()), 2)

    def test_header_resolves_file_local_callees(self):
        self.load_fixture("local_callees")
        other = self.root / "other.c"
        # Only the file paths should distinguish the two static callees.
        self.assertEqual(self.source.read_bytes(), other.read_bytes())
        self.relic("create-db", self.source, other, "--lang", "cpp",
                   "--project-root", self.root, "-o", self.db)
        self.assertEqual(len({target for _, _, target, _ in self.rows("calls")}), 2)
        for unit, *_ in self.rows("compilations"):
            nodes = {node for owner, node in self.membership() if owner == unit}
            target, = [callee for call, _, callee, _ in self.rows("calls") if call in nodes]
            self.assertTrue(any(decl in nodes and fid == target
                                for decl, fid, _ in self.rows("func_decls")))

    def test_cfg_split_declarations(self):
        self.source.write_text("""\
int a(void), b(int);
int f(void) {
    int x = a(), y = b(x);
    return y;
}
""")
        self.extract()
        calls = {f: call for call, _, f, _ in self.rows("calls")}
        names = {name: calls[f] for f, name, *_ in self.rows("functions") if f in calls}
        decls = {d for d, kind, _ in self.rows("stmts") if kind == "DeclStmt"}
        stmt, = decls
        sites = {site: int(i) for s, i, site in self.rows("decl_stmt_decls") if s == stmt}
        steps = {sites[site]: n for n, s, site in self.rows("cfg_decls") if s == stmt}
        self.assertEqual(len(steps), 2)
        edges = {(a, b) for a, b, _ in self.rows("cfg_edge")}
        self.assertIn((names["a"], steps[0]), edges)
        self.assertIn((steps[0], names["b"]), edges)
        self.assertIn((names["b"], steps[1]), edges)
        self.assertNotIn((steps[1], names["b"]), edges)
        locations = {n: (line, col) for n, _, line, col, *_ in self.rows("locations")}
        self.assertEqual([locations[steps[i]] for i in range(2)], [("3", "9"), ("3", "18")])
        nodes = {(n, owner) for n, _, owner in self.rows("cfg_nodes")}
        for a, b, owner in self.rows("cfg_edge"):
            for n in (a, b):
                self.assertIn((n, owner), nodes)
                self.assertIn(n, locations)

    def test_cfg_declarator_positions(self):
        self.source.write_text("""\
void lone(void) { int x; }
void f(void) {
    struct Pair { int x; } first = {1}, second = {2};
    for (int i = first.x, j = second.x; i < j; i++) {}
}
""")
        self.extract()
        sites = {(s, d): i for s, i, d in self.rows("decl_stmt_decls")}
        tags = {d for d, *_ in self.rows("tag_decls")}
        self.assertCountEqual([sites[s, d] for _, s, d in self.rows("cfg_decls") if d not in tags],
                              ["1", "2", "0", "1"])
        lone, = [f for f, name, *_ in self.rows("functions") if name == "lone"]
        self.assertEqual([k for _, k, owner in self.rows("cfg_nodes") if owner == lone], ["DeclStmt"])
        self.assertFalse(any(owner == lone for _, _, owner in self.rows("cfg_edge")))

    def test_noreturn_changes_control_flow(self):
        self.load_fixture("noreturn")
        self.extract(self.command("-DFLAG=0"), self.command("-DFLAG=1"))
        calls = {call for call, *_ in self.rows("calls")}
        self.assertEqual(len(calls), 2)
        for unit, _, arg in self.rows("compilation_args"):
            if not arg.startswith("-DFLAG="):
                continue
            nodes = {node for owner, node in self.membership() if owner == unit}
            call, = calls & nodes
            self.assertEqual(any(pred == call for pred, *_ in self.rows("cfg_edge")),
                             arg == "-DFLAG=0")
            for pred, succ, _ in self.rows("cfg_edge"):
                self.assertEqual(pred in nodes, succ in nodes)

    def test_variant_field_order_and_sites(self):
        self.load_fixture("field_order")
        self.extract(self.command("-DFLAG=0"), self.command("-DFLAG=1"))
        names = {field: name for field, name, *_ in self.rows("fields")}
        self.assertCountEqual([line for field, _, line, *_ in self.rows("locations")
                               if names.get(field) == "x"], ["6", "9"])
        for unit, _, arg in self.rows("compilation_args"):
            if not arg.startswith("-DFLAG="):
                continue
            nodes = {node for owner, node in self.membership() if owner == unit}
            self.assertEqual([names[field] for agg, _, field, *_ in self.rows("field_inits")
                              if agg in nodes], ["a" if arg == "-DFLAG=1" else "b"])

    def test_duplicate_direct_source(self):
        self.load_fixture("duplicate_source")
        self.extract()
        self.assertEqual(len(self.rows("compilations")), 1)
        self.assertEqual(len(self.rows("var_decls")), 1)


if __name__ == "__main__":
    unittest.main()
