"""Check which compiler inputs cause Relic to extract a command again."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
RELIC = ROOT / os.environ.get("RELIC_TEST_BINARY", "target/release/relic")
EXTRACTOR = ROOT / os.environ.get(
    "RELIC_TEST_EXTRACTOR", "languages/cpp/extractors/clang/build/relic-cpp-extractor"
)


class IncrementalInputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.source = self.project / "unit.c"
        self.db = self.root / "db"
        self.flags = []
        self.env = os.environ.copy()
        for key in ("CPATH", "C_INCLUDE_PATH", "SOURCE_DATE_EPOCH"):
            self.env.pop(key, None)
        # A C++20 command can use ordinary source files without importing
        # modules. Keep this command independent of changes to `CPATH`.
        (self.project / "control.cpp").write_text("int control;\n")

    def create(self, reused, *names):
        """Check reuse counts and the variable names visible to a query."""
        commands = [
            {"directory": str(self.project), "file": "unit.c",
             "arguments": ["clang", *self.flags, "-c", "unit.c"]},
            {"directory": str(self.project), "file": "control.cpp",
             "arguments": ["env", "-i", "clang++", "-std=c++20", "-c", "control.cpp"]},
        ]
        self.extract(commands, reused)
        self.assertCountEqual([row.split("\t")[1] for row in self.rows("variables")], ["control", *names])

    def extract(self, commands, reused, *options):
        (self.project / "compile_commands.json").write_text(json.dumps(commands))
        result = subprocess.run(
            [RELIC, "create-db", "--lang", "cpp",
             "--compile-commands", self.project, "--project-root", self.project, "-o", self.db, *options],
            cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        noun = "command" if reused == 1 else "commands"
        self.assertIn(f"relic: reused {reused} {noun}, extracted {len(commands) - reused}", result.stderr.splitlines())
        self.assertEqual([row.split("\t")[-1] for row in self.rows("compilations")], ["1"] * len(commands), result.stderr)

    def rows(self, name):
        return (self.db / f"{name}.facts").read_text().splitlines()

    def replace_preserving_time(self, path, text):
        """Change bytes while keeping both file size and modification time."""
        before = path.stat()
        path.write_text(text)
        self.assertEqual(before.st_size, path.stat().st_size)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    def test_source_and_forced_external_header(self):
        self.source.write_text("int NAME, first;\n")
        outer = self.root / "external.h"
        outer.write_text('#include "value.h"\n')
        header = self.root / "value.h"
        header.write_text("#define NAME alpha\n")
        self.flags = ["-include", str(outer)]
        self.create(0, "alpha", "first")
        self.create(2, "alpha", "first")
        self.replace_preserving_time(header, "#define NAME bravo\n")
        self.create(1, "bravo", "first")
        self.replace_preserving_time(self.source, "int NAME, other;\n")
        self.create(1, "bravo", "other")
        # A compiler that reads the bytes alone can reuse the command.
        os.utime(header, (1000, 1000))
        self.create(2, "bravo", "other")

    def test_cpp20_cached_module_header(self):
        # Clang can validate the cached module without reading `sub.h`.
        # A change to `SUB` must still change the constant value of `kVal`.
        external = self.root / "external"
        external.mkdir()
        header = external / "sub.h"
        header.write_text("#define SUB 1\n")
        os.utime(header, (1000, 1000))
        (external / "mod.h").write_text('#include "sub.h"\nconstexpr int kVal = SUB;\n')
        (external / "module.modulemap").write_text('module ExtMod { header "mod.h" export * }\n')
        (self.project / "unit.cpp").write_text('#include "mod.h"\nint x = kVal;\n')
        commands = [
            dict(directory=str(self.project), file="unit.cpp",
                 arguments=["clang++", "-std=c++20", "-fmodules", "-fno-implicit-module-maps",
                            "-fmodule-map-file=../external/module.modulemap", "-fmodules-cache-path=../cache",
                            "-I../external", "-c", "unit.cpp"]),
            dict(directory=str(self.project), file="control.cpp",
                 arguments=["clang++", "-std=c++20", "-c", "control.cpp"]),
        ]

        def check(reused, value, *options):
            self.extract(commands, reused, *options)
            rows = json.loads((self.db / "const_values.facts").read_text())
            self.assertEqual({constant for _, constant, _ in rows}, {value})

        check(0, "1")
        self.assertTrue(any((self.root / "cache").rglob("*.pcm")))
        # Run again with the cached module before the same-size edit.
        # Only the ordinary C++20 command for `control.cpp` can be reused.
        check(1, "1")
        header.write_text("#define SUB 2\n")
        os.utime(header, (2000, 2000))
        check(1, "2")
        check(0, "2", "--rebuild")

    def test_cpp20_module_options(self):
        # Check implicit module builds and explicit maps independently.
        # With both disabled, the same source can use the saved facts.
        (self.project / "mod.h").write_text("int value;\n")
        (self.project / "module.modulemap").write_text('module Example { header "mod.h" }\n')
        for flags, reused in [
            (["-fmodules-cache-path=../cache"], 0),
            (["-fno-implicit-modules", "-fmodule-map-file=module.modulemap"], 0),
            (["-fno-implicit-modules"], 1),
        ]:
            with self.subTest(flags=flags):
                commands = [dict(directory=str(self.project), file="control.cpp",
                                 arguments=["clang++", "-std=c++20", "-fmodules", "-fno-implicit-module-maps",
                                            *flags, "-c", "control.cpp"])]
                self.extract(commands, 0)
                self.extract(commands, reused)

    def test_new_search_directory_and_optional_header(self):
        self.source.write_text('#include <settings.h>\nint NAME;\n'
                               '#if __has_include("optional.h")\nint found;\n#endif\n')
        self.flags = ["-Iearly", "-Ilate"]
        (self.project / "late").mkdir()
        (self.project / "late/settings.h").write_text("#define NAME fallback\n")
        self.create(0, "fallback")
        self.create(2, "fallback")
        (self.project / "early").mkdir()
        first = self.project / "early/settings.h"
        first.write_text("#define NAME preferred\n")
        self.create(1, "preferred")
        (self.project / "optional.h").touch()
        self.create(1, "preferred", "found")
        first.unlink()
        self.create(1, "fallback", "found")
        first.write_text("#define NAME restored\n")
        self.create(1, "restored", "found")

    def test_symbolic_link_before_parent_directory(self):
        self.source.write_text('#include "selected/../value.h"\nint NAME;\n')
        for name in ("left", "right"):
            (self.project / name / "sub").mkdir(parents=True)
            (self.project / name / "value.h").write_text(f"#define NAME {name}\n")
        link = self.project / "selected"
        link.symlink_to("left/sub")
        self.create(0, "left")
        self.create(2, "left")
        link.unlink()
        link.symlink_to("right/sub")
        self.create(1, "right")

    def test_symbolic_link_to_identical_header_changes_call_target(self):
        # Both callers initially use the same physical definition of
        # `helper`. The two headers have identical contents.
        for header in ("first.h", "second.h"):
            (self.project / header).write_text("static int helper(void) { return 1; }\n")
        commands = []
        for caller in ("left", "right"):
            (self.project / caller).mkdir()
            (self.project / caller / "shared.h").symlink_to("../first.h")
            source = f"{caller}.c"
            (self.project / source).write_text(f'#include "{caller}/shared.h"\n'
                                               f'int {caller}(void) {{ return helper(); }}\n')
            commands.append({"directory": str(self.project), "file": source, "arguments": ["clang", "-c", source]})

        def same_helper():
            names = {key: name for key, name, *_ in (row.split("\t") for row in self.rows("functions"))}
            calls = [row.split("\t") for row in self.rows("calls")]
            self.assertCountEqual([(names[caller], names[target]) for _, caller, target, _ in calls],
                                  [("left", "helper"), ("right", "helper")])
            return calls[0][2] == calls[1][2]

        self.extract(commands, 0)
        self.assertTrue(same_helper())
        self.extract(commands, 2)
        # Changing one link must separate the two call targets even
        # though the include text and header bytes stay the same.
        link = self.project / "left/shared.h"
        link.unlink()
        link.symlink_to("../second.h")
        self.extract(commands, 1)
        self.assertFalse(same_helper())
        self.extract(commands, 0, "--rebuild")
        self.assertFalse(same_helper())

    def test_pragma_once_and_hard_links(self):
        self.source.write_text('#include "first.h"\n#include "second.h"\n')
        first = self.project / "first.h"
        first.write_text("#pragma once\n#ifdef SEEN\nint second;\n#endif\n#define SEEN\n")
        second = self.project / "second.h"
        second.hardlink_to(first)
        self.create(0)
        self.create(2)
        # The bytes still match. Clang now sees two different headers.
        second.unlink()
        second.write_bytes(first.read_bytes())
        self.create(1, "second")

    def test_flags_and_inherited_header_path(self):
        self.source.write_text("#include <value.h>\nint NAME, FLAG;\n")
        self.flags = ["-DFLAG=first"]
        for name in ("left", "right"):
            (self.root / name).mkdir()
            (self.root / name / "value.h").write_text(f"#define NAME {name}\n")
        self.env["CPATH"] = str(self.root / "left")
        self.create(0, "left", "first")
        self.create(2, "left", "first")
        self.env["CPATH"] = str(self.root / "right")
        self.create(1, "right", "first")
        self.flags = ["-DFLAG=other"]
        self.create(1, "right", "other")

    def test_inherited_default_config_switch(self):
        # Clang looks for `clang.cfg` beside the driver named by the command.
        # The extractor uses Clang's library and does not run that driver.
        self.source.write_text("int NAME;\n")
        (self.project / "clang.cfg").write_text("-DNAME=configured\n")
        commands = [{"directory": str(self.project), "file": "unit.c",
                     "arguments": [str(self.project / "clang"), "-c", "unit.c"]}]
        self.env.update(HOME=str(self.root), XDG_CONFIG_HOME=str(self.root / ".config"))
        self.env.pop("CLANG_CONFIG_PATH", None)
        self.env.pop("CLANG_NO_DEFAULT_CONFIG", None)
        self.extract(commands, 0)
        self.assertEqual([row.split("\t")[1] for row in self.rows("variables")], ["configured"])
        self.env["CLANG_NO_DEFAULT_CONFIG"] = "1"
        self.extract(commands, 0)
        self.assertEqual([row.split("\t")[1] for row in self.rows("variables")], ["NAME"])
        self.extract(commands, 1)
        self.extract(commands, 0, "--rebuild")
        self.assertEqual([row.split("\t")[1] for row in self.rows("variables")], ["NAME"])

    def test_native_target_in_command_and_default_config(self):
        # The host determines the value of `__AVX2__`. The two ways
        # to select the host must agree with a clean extraction.
        self.source.write_text("#ifdef __AVX2__\nint vector;\n#else\nint scalar;\n#endif\n")
        self.env.update(HOME=str(self.root), XDG_CONFIG_HOME=str(self.root / ".config"))
        self.env.pop("CLANG_CONFIG_PATH", None)
        self.env.pop("CLANG_NO_DEFAULT_CONFIG", None)
        compiler = str(self.project / "clang")
        commands = [dict(directory=str(self.project), file="unit.c",
                         arguments=[compiler, "-march=native", "-c", "unit.c"])]
        self.extract(commands, 0)
        name, = [row.split("\t")[1] for row in self.rows("variables")]
        self.assertIn(name, ("vector", "scalar"))
        self.extract(commands, 1)
        (self.project / "clang.cfg").write_text("-march=native\n")
        commands[0]["arguments"].remove("-march=native")
        for reused, options in [(0, []), (1, []), (0, ["--rebuild"])]:
            self.extract(commands, reused, *options)
            self.assertEqual([row.split("\t")[1] for row in self.rows("variables")], [name])

    def test_build_outputs_preserve_order_and_distinguish_option_values(self):
        def entry(source, *flags):
            return dict(directory=str(self.project), file=source, arguments=["cc", "-c", source, *flags])

        # The command for `unit.c` occurs more than once. Keep the order
        # from Bear, even when Clang expands a response file in a command.
        (self.project / "options.rsp").write_text("--output 'release build.o'\n")
        commands = [
            entry("unit.c", "-odebug.o"),
            entry("../other.c", "-I", "-o"),
            dict(directory=str(self.project), file="unit.c",
                 command="env PRIVATE=omit-me ccache cc -c unit.c @options.rsp"),
            entry("unit.c", "-o", "unit.o", "-Xclang", "-o"),
            entry("unit.c", "-objc-isystem", "headers"),
            entry("unit.c", "-fsyntax-only"),
            entry("unit.h"),
            entry("unit.c", "@missing.rsp"),
            dict(entry("control.cpp"), output="recorded.o"),
        ]
        trace = self.root / "trace.json"
        trace.write_text(json.dumps(commands))
        result = subprocess.run([EXTRACTOR, f"--build-outputs={trace}"], cwd=self.root, env=self.env,
                                capture_output=True, check=True, text=True, timeout=60)
        self.assertNotIn("omit-me", result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout),
                         ["debug.o", "other.o", "release build.o", "unit.o", None, None, None, None, "recorded.o"])
        # A parser diagnostic for a truncated trace can expose the
        # original command, including the private environment setting.
        trace.write_text(json.dumps(commands)[:-2])
        result = subprocess.run([EXTRACTOR, f"--build-outputs={trace}"], cwd=self.root, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("omit-me", result.stdout + result.stderr)

    def test_build_outputs_use_the_final_job_without_writing_files(self):
        # A build can compile `unit.c` twice, once for `unit.o` and
        # once for `unit.ast`. The two commands must keep separate outputs.
        self.source.write_text("int value;\n")
        (self.project / "objs").mkdir()
        fragment = self.project / "entry.json"
        diagnostics = self.project / "unit.dia"
        dependencies = self.project / "unit.d"
        for path in (fragment, diagnostics, dependencies):
            path.write_text("keep the original file\n")
        config = self.project / "options.cfg"
        config.write_text(f'-MJ "{fragment}" -emit-ast\n')
        cases = [
            (["clang", "-c", "unit.c"], "unit.o"),
            (["clang", "-emit-ast", "-c", "unit.c"], "unit.ast"),
            (["clang", "-emit-llvm", "-c", "unit.c"], "unit.bc"),
            (["clang", "-S", "unit.c"], "unit.s"),
            (["clang", "-emit-llvm", "-S", "unit.c"], "unit.ll"),
            (["clang", "-fsyntax-only", "unit.c", "-o", "ignored.o"], None),
            (["clang-cl", "/c", "unit.c", "/Foobjs/"], "objs/unit.obj"),
            (["env", "PRIVATE=omit-me", "ccache", "clang-cl", "/c", "unit.c", "/Foobjs/"], "objs/unit.obj"),
            (["clang", "-c", "unit.c", "-save-temps", "-MJ", str(fragment), "-MMD", "-MF", str(dependencies),
              "--serialize-diagnostics", str(diagnostics)], "unit.o"),
            (["clang", "-c", "unit.c", f"--config={config}"], "unit.ast"),
            (["clang-cl", "/c", "unit.c", "/clang:-MJ", f"/clang:{fragment}"], "unit.obj"),
            (["clang", "-c", "unit.c", "-gen-cdb-fragment-path", str(self.project / "fragments")], "unit.o"),
            (["clang", "-c", "unit.c", "-print-file-name=omit-me"], None),
            (["env"], None),
            (["env", "PRIVATE=omit-me"], None),
            (["ccache"], None),
        ]
        trace = self.root / "trace.json"
        trace.write_text(json.dumps([dict(directory=str(self.project), file="unit.c", arguments=args)
                                     for args, _ in cases]))
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        result = subprocess.run([EXTRACTOR, f"--build-outputs={trace}"], cwd=self.root, env=self.env,
                                capture_output=True, check=True, text=True, timeout=60)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout), [output for _, output in cases])
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)

    def test_inherited_target_header_paths(self):
        self.source.write_text("#include <target_settings.h>\nint NAME;\n")
        for name in ("left", "right"):
            (self.root / name).mkdir()
            (self.root / name / "target_settings.h").write_text(f"#define NAME {name}\n")
        for target, key in (("xcore", "XCC_C_INCLUDE_PATH"), ("ve", "NCC_C_INCLUDE_PATH")):
            with self.subTest(target=target):
                commands = [{"directory": str(self.project), "file": "unit.c",
                             "arguments": ["clang", f"--target={target}", "-c", "unit.c"]}]
                for name in ("left", "right"):
                    self.env[key] = str(self.root / name)
                    self.extract(commands, 0)
                    self.assertEqual([row.split("\t")[1] for row in self.rows("variables")], [name])
                self.extract(commands, 1)

    def test_inherited_gpu_paths(self):
        # Check that the command key includes each search path without
        # requiring a CUDA or HIP installation on the test machine.
        self.source.write_text("int value;\n")
        self.create(0, "value")
        for key in ("CUDA_PATH", "ROCM_PATH", "HIP_PATH", "HIP_DEVICE_LIB_PATH"):
            with self.subTest(key=key):
                self.env[key] = str(self.root / key)
                self.create(0, "value")
                self.create(2, "value")

    def test_response_file_arguments(self):
        self.source.write_text("int NAME;\n")
        flags = self.project / "first.rsp"
        flags.write_text("-DNAME=alpha\n")
        self.flags = ["@first.rsp"]
        self.create(0, "alpha")
        self.create(2, "alpha")
        self.replace_preserving_time(flags, "-DNAME=bravo\n")
        self.create(1, "bravo")
        flags.rename(self.project / "other.rsp")
        self.flags = ["@other.rsp"]
        self.create(1, "bravo")
        self.assertIn("@other.rsp", [row.split("\t")[-1] for row in self.rows("compilation_original_args")])

    def test_time_macros(self):
        for name in ("__DATE__", "__TIME__", "__TIMESTAMP__"):
            with self.subTest(name=name):
                self.source.write_text(f"const char *stamp = {name};\n")
                self.create(1 if self.db.exists() else 0, "stamp")
                self.create(1, "stamp")
        self.source.write_text("const char *stamp = __TIME__;\n")
        self.env["SOURCE_DATE_EPOCH"] = "0"
        self.create(1, "stamp")
        self.create(2, "stamp")
        self.env["SOURCE_DATE_EPOCH"] = "1"
        self.create(1, "stamp")
        self.assertIn("00:00:01", (self.db / "const_values.facts").read_text())

    def test_has_embed_reads_file_size(self):
        self.source.write_text('#if __has_embed("data") == __STDC_EMBED_EMPTY__\n'
                               'int empty;\n#else\nint other;\n#endif\n')
        self.flags = ["-std=c23"]
        data = self.project / "data"
        data.touch()
        self.create(0, "empty")
        self.create(2, "empty")
        data.write_bytes(b"x")
        self.create(1, "other")

    def test_pragma_dependency_checks_file_times(self):
        data = self.project / "data"
        data.touch()
        for directive in ('#pragma GCC dependency "data"', r'_Pragma("GCC dependency \"data\"")'):
            with self.subTest(directive=directive):
                self.source.write_text(f"{directive}\nint value;\n")
                os.utime(self.source, (2000, 2000))
                os.utime(data, (1000, 1000))
                self.create(1 if self.db.exists() else 0, "value")
                self.assertEqual(self.rows("diagnostics"), [])
                self.create(2, "value")
                os.utime(data, (3000, 3000))
                self.create(1, "value")
                self.assertIn("older than dependency", (self.db / "diagnostics.facts").read_text())


if __name__ == "__main__":
    unittest.main()
