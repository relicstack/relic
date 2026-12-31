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
        self.assertEqual(self.metadata["schema_version"], 29)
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
                              [("IntegerLiteral", "LIMIT"), ("ConvertVectorExpr", "VEC")])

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
        extractor = ROOT / "languages/cpp/extractor/build/relic-cpp-extractor"
        searches = ([], ["-p", sub], ["-p", db], ["--p=" + str(self.root)])
        for index, options in enumerate(searches):
            with self.subTest(options=options):
                # Each search must produce its own facts, even if a previous one succeeded.
                work = sub / str(index)
                work.mkdir()
                self.db = work / "facts"
                subprocess.run([extractor, *options, self.source, "--project-root", self.root],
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
        binary = ROOT / "languages/cpp/extractor/build/relic-cpp-extractor"
        digest = hashlib.sha256(binary.read_bytes()).hexdigest()
        self.load_fixture("failed_command")
        self.extract(self.command())
        (name, actual, frontend), = self.rows("extractor_builds")
        self.assertEqual((name, actual), (binary.name, digest))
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
        extractor = ROOT / "languages/cpp/extractor/build/relic-cpp-extractor"
        self.db = self.root / "facts"
        for options in (["--project-root", "./"], ["--project-root", "."], ["--project-root", "sub/.."], []):
            subprocess.run([extractor, self.source, *options, "--"], cwd=self.root,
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
