"""Check how the Clang extractor identifies commands in a Bear trace."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
EXTRACTOR = ROOT / os.environ.get(
    "RELIC_TEST_EXTRACTOR", "languages/cpp/extractors/clang/build/relic-cpp-extractor"
)


class BuildCommandTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.trace = self.root / "compile_commands.json"
        (self.root / "unit.c").write_text("int value;\n")

    def entry(self, command, **options):
        field = "command" if isinstance(command, str) else "arguments"
        return {"directory": str(self.root), "file": "unit.c", field: command, **options}

    def read(self, commands, option="--build-commands"):
        """Check that the helper keeps private values out of both streams."""
        self.trace.write_text(json.dumps(commands))
        result = subprocess.run([EXTRACTOR, f"{option}={self.trace}"], cwd=self.root,
                                capture_output=True, check=True, text=True, timeout=60)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("omit-me", result.stdout)
        return json.loads(result.stdout)

    def test_stdout_and_literal_dash_file(self):
        # Bear can give `-o -` and `-o ./-` the same absolute output.
        # Check both commands with and without that path in the trace.
        dash = self.root / "-"
        dash.write_text("keep this file\n")
        (self.root / "options.rsp").write_text("-S -o -\n")
        commands = [
            self.entry("cc -S -o - unit.c"),
            self.entry("cc -S -o ./- unit.c"),
            self.entry("cc -S -o- unit.c", output=str(dash)),
            self.entry("cc -S -o ./- unit.c", output=str(dash)),
            self.entry(["cc", "-S", "-o", str(dash), "unit.c"], output=str(dash)),
            self.entry("cc -S -o ./- unit.c", output="-"),
            self.entry(["cc", "-S", "-o", str(dash), "unit.c"], output="-"),
            self.entry("cc @options.rsp unit.c", output=str(dash)),
            self.entry("cc -fsyntax-only -o - unit.c"),
        ]
        expected = ["-", "./-", "-", str(dash), str(dash), "./-", str(dash), "-", None]
        self.assertEqual(self.read(commands, "--build-outputs"), expected)
        self.assertEqual([row["output"] for row in self.read(commands)], expected)
        self.assertEqual(dash.read_text(), "keep this file\n")

    def test_dash_when_clang_cannot_plan_the_original_command(self):
        # A syntax check has no output. GCC can also write to standard
        # output with an option that Clang rejects. Neither command can
        # replace the command that wrote the existing file named `-`.
        dash = self.root / "-"
        dash.write_text("unrelated file\n")
        (self.root / "options.rsp").write_text("-fconserve-stack -S -o -\n")
        commands = [
            self.entry("cc -fsyntax-only -c -o - unit.c", output=str(dash)),
            self.entry("cc -fsyntax-only -c -o - unit.c", output="-"),
            self.entry("cc -fconserve-stack -S -c -o - unit.c", output=str(dash)),
            self.entry("cc -fconserve-stack -S -c -o ./- unit.c", output=str(dash)),
            self.entry(["cc", "-fconserve-stack", "-S", "-o", str(dash), "unit.c"], output="-"),
            self.entry("cc @options.rsp unit.c"),
            self.entry("cc -I -o -c unit.c", output=str(dash)),
            self.entry("cc -objc-isystem headers -c unit.c", output=str(dash)),
            self.entry("bad-wrap env PRIVATE=omit-me cc -S -o - unit.c", output=str(dash)),
        ]
        expected = [None, None, "-", str(dash), str(dash), "-", None, None, None]
        self.assertEqual(self.read(commands, "--build-outputs"), expected)
        self.assertEqual([row["output"] for row in self.read(commands)], expected)
        self.assertEqual(dash.read_text(), "unrelated file\n")

    def test_linker_and_object_output_named_dash(self):
        # A linker writes a file named `-`. Bear can add `-c` to the
        # command, which makes the trace look like a request to write
        # an object to standard output. An existing file makes that
        # distinction impossible. Assembly output still uses the stream.
        dash = self.root / "-"
        commands = [
            self.entry("cc -o - unit.c"),
            self.entry("cc -o - unit.c", output=str(dash)),
            self.entry("clang -c -o - unit.c"),
            self.entry("cc -c -o - unit.c", output=str(dash)),
            self.entry("cc -S -c -o- unit.c", output=str(dash)),
            self.entry("cc -c -o ./- unit.c", output=str(dash)),
        ]
        for present in (False, True):
            if present:
                dash.write_text("linked program\n")
            obj = None if present else "-"
            expected = ["./-", str(dash), obj, obj, "-", str(dash)]
            self.assertEqual(self.read(commands, "--build-outputs"), expected)
            self.assertEqual([row["output"] for row in self.read(commands)], expected)
            self.assertEqual(dash.exists(), present)
        self.assertEqual(dash.read_text(), "linked program\n")

    def test_output_after_a_symbolic_link_and_parent_directory(self):
        # Bear can remove `link/..` from the output path. The file
        # system follows `link` to `other/nested` before it reads `..`.
        # Each name in `other` must stay distinct from the local file.
        (self.root / "other/nested").mkdir(parents=True)
        (self.root / "link").symlink_to("other/nested")
        for name in ("-", "common.o"):
            local = self.root / name
            other = self.root / "other" / name
            local.write_text("local\n")
            commands = [
                self.entry(f"cc -S -o ./{name} unit.c", output=str(local)),
                self.entry(f"cc -S -o link/../{name} unit.c", output=str(local)),
                self.entry(f"cc -S -o link/../{name} unit.c"),
                self.entry(f"cc -fconserve-stack -S -o link/../{name} unit.c", output=str(local)),
                self.entry(f"cc -fconserve-stack -S -o link/../{name} unit.c", output=str(other)),
                self.entry(f"cc -fconserve-stack -S -o other/../{name} unit.c", output=str(local)),
                self.entry(f"cc -S -o other/../{name} unit.c", output=str(local)),
                self.entry(f"cc -S -o missing/../{name} unit.c", output=str(local)),
            ]
            expected = [str(local), str(other), str(other), str(other), str(other), str(local), str(local), None]
            # A build can move a temporary output after compilation.
            # Resolve the directory even if the file no longer exists.
            self.assertEqual(self.read(commands, "--build-outputs"), expected)
            other.write_text("other\n")
            self.assertEqual([row["output"] for row in self.read(commands)], expected)
            self.assertEqual(local.read_text(), "local\n")
            self.assertEqual(other.read_text(), "other\n")

    def test_removed_output_directory_after_parent_component(self):
        # A build can move `../tmp/unit.o` and remove `tmp`. The output
        # is still known. A missing directory before `..` could have
        # been a symbolic link, so its parent is unknown.
        build = self.root / "build"
        build.mkdir()
        output = str(self.root / "tmp/unit.o")
        rows = [dict(directory=str(build), file="../unit.c", output=output,
                     arguments=["cc", "-c", "../unit.c", "-o", path])
                for path in ("../tmp/unit.o", "../missing/../tmp/unit.o")]
        self.assertEqual(self.read(rows, "--build-outputs"), [output, None])

    def test_syntax_check_cannot_claim_a_recorded_file(self):
        # A syntax check leaves the previous object in place. A directory
        # named `-fsyntax-only` has no effect on the output action.
        (self.root / "other/nested").mkdir(parents=True)
        (self.root / "link").symlink_to("other/nested")
        (self.root / "flags.rsp").write_text("-fsyntax-only -o link/../unit.o\n")
        rows = [self.entry(command, output="unit.o") for command in (
            "cc -fsyntax-only -c unit.c -o unit.o",
            "cc -fsyntax-only -c unit.c -o link/../unit.o",
            "cc -c unit.c @flags.rsp",
            "cc -I -fsyntax-only -c unit.c -o unit.o",
        )]
        self.assertEqual(self.read(rows, "--build-outputs"), [None, None, None, "unit.o"])

    def test_preprocessing_takes_priority_over_a_syntax_check(self):
        # The driver stops before the syntax check for `-E`, `-M` and
        # `-MM`. A request for a separate dependency file with `-MD`
        # still permits the syntax check and leaves `unit.o` unchanged.
        commands = [self.entry(f"{compiler} {action} -fsyntax-only unit.c -o unit.i", output="unit.i")
                    for compiler in ("cc", "clang") for action in ("-E", "-M", "-MM")]
        commands.extend([
            self.entry("cc -fsyntax-only -E unit.c -o unit.i"),
            self.entry("bad-wrap env PRIVATE=omit-me cc -M -fsyntax-only unit.c -o unit.i", output="unit.i"),
            self.entry("cc -MD -fsyntax-only unit.c -o unit.o", output="unit.o"),
            self.entry("cc -I -E -fsyntax-only unit.c -o unit.o", output="unit.o"),
        ])
        self.assertEqual(self.read(commands, "--build-outputs"), ["unit.i"] * 8 + [None, None])

    def test_dependency_file_can_replace_the_primary_output(self):
        # With `-M -MF deps.d`, Clang writes only `deps.d`. GCC can
        # truncate `unit.o`. Neither result identifies a new object.
        # With `-MD` or `-MMD`, the compiler can still write the object.
        commands = []
        expected = []
        for flags, output in (
            ("-M -MF deps.d", None),
            ("-MM -MFdeps.d -fsyntax-only", None),
            ("-MF deps.d -M -fsyntax-only", None),
            ("-MD -MF deps.d", "unit.o"),
            ("-MMD -MF deps.d", "unit.o"),
            ("-E -MD -MF deps.d -fsyntax-only", "unit.o"),
            ("-I -M -MD -MF deps.d", "unit.o"),
        ):
            for compiler in ("cc", "clang"):
                command = f"{compiler} {flags} -c unit.c -o unit.o"
                commands.extend([self.entry(command), self.entry(command, output="unit.o"),
                                 self.entry(f"bad-wrap env PRIVATE=omit-me {command}", output="unit.o")])
                expected.extend([output] * 3)
        self.assertEqual(self.read(commands, "--build-outputs"), expected)
        self.assertEqual([row["output"] for row in self.read(commands)], expected)

    def test_preprocessor_driver_mode(self):
        # Both the program name and the driver option can select the
        # preprocessor. The driver stops before the syntax check.
        commands = []
        for compiler in ("clang-cpp-22", "clang --driver-mode=cpp"):
            command = f"{compiler} -fsyntax-only unit.c -o unit.i"
            commands.extend([self.entry(command), self.entry(command, output="unit.i"),
                             self.entry(f"bad-wrap env PRIVATE=omit-me {command}", output="unit.i")])
        commands.append(self.entry("clang -fsyntax-only unit.c -o unit.i", output="unit.i"))
        # A C++ file name also ends in `cpp`. The source file cannot
        # select preprocessor mode when a wrapper hides the compiler.
        (self.root / "unit.cpp").write_text("int value;\n")
        commands.append(self.entry("bad-wrap env PRIVATE=omit-me clang -fsyntax-only unit.cpp -o unit.i",
                                   file="unit.cpp", output="unit.i"))
        self.assertEqual(self.read(commands, "--build-outputs"), ["unit.i"] * 6 + [None, None])

    def test_rejected_command_with_an_option_terminator(self):
        # A wrapper can use `--` before the compiler name. Check the
        # compiler options even if an input disappears after the build.
        # The compiler can also use `--` before the source name.
        (self.root / "other/nested").mkdir(parents=True)
        (self.root / "link").symlink_to("other/nested")
        (self.root / "flags.rsp").write_text("-- env PRIVATE=omit-me cc -c unit.c -olink/../unit.o\n")
        rows = [self.entry(command, output="unit.o") for command in (
            "env -- clang -fsyntax-only -c unit.c mode=debug.o -o unit.o",
            "bad-wrap -- env PRIVATE=omit-me cc -fsyntax-only -c unit.c -o unit.o",
            "bad-wrap -- env PRIVATE=omit-me cc -c unit.c -o link/../unit.o",
            "bad-wrap @flags.rsp",
            "bad-wrap -- env -- clang -c unit.c mode=debug.o -Xclang=-fsyntax-only -o unit.o",
            "bad-wrap env PRIVATE=omit-me clang -c -o unit.o -- unit.c",
            "env -- clang -c unit.c mode=debug.o -o unit.o",
        )]
        results = self.read(rows)
        self.assertEqual([row["arguments_sha256"] for row in results], [None] * len(rows))
        self.assertEqual([row["output"] for row in results], [None] * 5 + ["unit.o", "unit.o"])

    def test_rejected_command_with_a_parent_in_the_output(self):
        # A rejected command can hide the spelling of an output in a
        # response file. Bear's `unit.o` could refer to a different file.
        (self.root / "objects.rsp").write_text("mode=debug.o -olink/../unit.o\n")
        rows = [self.entry(command, output="unit.o") for command in (
            "bad-wrap env PRIVATE=omit-me cc -c unit.c -o link/../unit.o",
            "bad-wrap env PRIVATE=omit-me cc -c unit.c -olink/../unit.o",
            "cc -c unit.c @objects.rsp",
            "bad-wrap env PRIVATE=omit-me cc -c unit.c -o unit.o",
        )]
        results = self.read(rows)
        self.assertEqual([row["arguments_sha256"] for row in results], [None] * len(rows))
        self.assertEqual([row["output"] for row in results], [None, None, None, "unit.o"])

    def test_rejected_command_distinguishes_inputs_from_output_and_action(self):
        # A wrapper can leave private settings in the compiler inputs.
        # Keep Bear's output for a relative source or include directory.
        # A syntax check leaves the previous object in place.
        build = self.root / "build"
        build.mkdir()
        (build / "opts.rsp").write_text("-Xclang=-fsyntax-only\n")
        flags = [
            [], ["-I../include"], ["-I", "../include"], ["-I", "-fsyntax-only"],
            ["-Xclang", "-fsyntax-only"], ["-Xclang=-fsyntax-only"], ["@opts.rsp"],
        ]
        commands = [["cc", *args, "-c", "../unit.c", "-o", "debug.o"] for args in flags]
        commands.append(["clang-cl", "/Zs", "/c", "../unit.c", "/Fodebug.o"])
        rows = [dict(directory=str(build), file=str(self.root / "unit.c"), output="debug.o",
                     arguments=["bad-wrap", "env", "PRIVATE=omit-me", *command]) for command in commands]
        # A GNU driver treats `/opt/unit.c` as an input path. Reading
        # the same text as the `clang-cl` option `/o` loses `debug.o`.
        rows.append(dict(directory=str(build), file="/opt/unit.c", output="debug.o",
                         command="bad-wrap env PRIVATE=omit-me cc -c -o debug.o /opt/unit.c"))
        results = self.read(rows)
        self.assertEqual([row["arguments_sha256"] for row in results], [None] * len(rows))
        self.assertEqual([row["output"] for row in results], ["debug.o"] * 4 + [None] * 4 + ["debug.o"])

    def test_rejected_command_must_match_the_recorded_file(self):
        # A symbolic link can change the parent of the output. Return
        # only the spelling that Bear supplied when both paths agree.
        (self.root / "obj/nested").mkdir(parents=True)
        (self.root / "link").symlink_to("obj/nested")
        (self.root / "omit-me").mkdir()
        rows = [self.entry(f"bad-wrap env PRIVATE=omit-me cc -c unit.c -o{path}", output=recorded)
                for path, recorded in [
                    ("link/../unit.o", "unit.o"),
                    ("link/../unit.o", "obj/unit.o"),
                    ("omit-me/../unit.o", "unit.o"),
                ]]
        absolute = str(self.root / "obj/unit.o")
        rows.append(dict(directory=str(self.root / "omit-me"), file="../unit.c", output=absolute,
                         command="bad-wrap env PRIVATE=omit-me cc -c ../unit.c -o ../obj/unit.o"))
        self.assertEqual(self.read(rows, "--build-outputs"), [None, "obj/unit.o", "unit.o", absolute])

    def test_original_arguments_and_duplicate_commands(self):
        # A quoted argument and a response file name must match the
        # arguments that Relic records in `compilation_original_args`.
        (self.root / "flags.rsp").write_text("-c -o debug.o\n")
        args = ["env", "PRIVATE=omit-me", "cc", "-I", "two words", "@flags.rsp", "unit.c"]
        row, copy, changed = self.read([
            self.entry("env PRIVATE=omit-me cc -I 'two words' @flags.rsp unit.c"),
            self.entry(args),
            self.entry([args[0], "PRIVATE=different", *args[2:]]),
        ])
        digest = hashlib.sha256()
        for arg in ["env", "PRIVATE=<omitted>", *args[2:]]:
            data = arg.encode()
            digest.update(len(data).to_bytes(8, "little"))
            digest.update(data)
        self.assertEqual(row, dict(output="debug.o", arguments_sha256=digest.hexdigest(), duplicate_of=None))
        self.assertEqual(copy, dict(row, duplicate_of=0))
        # The new private value changes the original command. Both
        # commands have the same digest after Relic removes the value.
        self.assertEqual(changed, row)

    def test_rejected_wrappers_keep_only_the_output(self):
        # An unsupported wrapper can hide private settings in a response
        # file. Check both argument lists before issuing a digest.
        (self.root / "wrapper.rsp").write_text("env PRIVATE=omit-me cc\n")
        command = self.entry("bad-wrap env PRIVATE=omit-me cc -c unit.c", output="debug.o")
        self.assertEqual(self.read([
            command, self.entry("bad-wrap @wrapper.rsp -c unit.c", output="release.o"), command,
            self.entry("bad-wrap env PRIVATE=omit-me cc -c unit.c -o other.o"),
        ]), [
            dict(output="debug.o", arguments_sha256=None, duplicate_of=None),
            dict(output="release.o", arguments_sha256=None, duplicate_of=None),
            dict(output="debug.o", arguments_sha256=None, duplicate_of=0),
            dict(output=None, arguments_sha256=None, duplicate_of=None),
        ])


if __name__ == "__main__":
    unittest.main(verbosity=2)
