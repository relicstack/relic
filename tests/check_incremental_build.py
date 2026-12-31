#!/usr/bin/env python3
"""Check incremental Bear traces and recovery after an incomplete build."""

import json
import os
from pathlib import Path
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


DRIVER = Path(__file__).resolve()
ROOT = DRIVER.parents[1]
RELIC = ROOT / os.environ.get("RELIC_TEST_BINARY", "target/release/relic")
EXTRACTOR = ROOT / os.environ.get(
    "RELIC_TEST_EXTRACTOR", "languages/cpp/extractors/clang/build/relic-cpp-extractor"
)


def command_string(entry):
    """Write the same command in the string form of a compilation database."""
    row = entry.copy()
    row["command"] = shlex.join(row.pop("arguments"))
    return row


def trace(plan, output):
    """Supply the commands that Bear would record for one incremental build."""
    plan.with_name("started").touch()
    output.write_bytes(plan.read_bytes())
    # A failed build can leave an object that the old database has
    # never seen. Compile the objects in order to reproduce that case.
    if os.getenv("TEST_COMPILE"):
        for entry in json.loads(plan.read_bytes()):
            result = subprocess.run(entry["arguments"], cwd=entry["directory"])
            if result.returncode:
                sys.exit(result.returncode)


class BuildTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.db = self.root / "db"
        self.plan = self.root / "commands.json"
        self.config = self.root / "relic.toml"
        # Docker mounts `/tmp` with `noexec`. Use this script to supply
        # the Bear trace, interrupt extraction or replace an object.
        self.bear = DRIVER
        (self.root / "a.c").write_text("int NAME;\n")
        (self.root / "b.c").write_text("int control;\n")
        self.first = self.command("a.c", "-DNAME=one")
        self.second = self.command("b.c")

    def command(self, source, *flags, output=None, directory=None):
        output = output or Path(source).with_suffix(".o").name
        return dict(directory=str(directory or self.root), file=source, output=output,
                    arguments=["cc", *flags, "-c", source, "-o", output])

    def implicit_output(self, name, *flags):
        """Let Clang select the output for each action on `a.c`."""
        return dict(directory=str(self.root), file="a.c",
                    arguments=["clang-22", *flags, f"-DNAME={name}", "-c", "a.c"])

    def build(self, entries, *, command="make", cwd=None, root=None, db=None,
              rebuild=False, compile_objects=False, error=None, interrupt=False, replace_object=False):
        self.plan.write_text(json.dumps(entries))
        started = self.root / "started"
        started.unlink(missing_ok=True)
        executable = DRIVER if interrupt or replace_object else EXTRACTOR
        self.config.write_text(f'bear = {json.dumps(str(self.bear))}\n[languages.cpp]\n'
                               f'extractor = {json.dumps(str(executable))}\n')
        args = [RELIC, "create-db", "--lang", "cpp", "--project-root", root or self.root,
                "--build", command, "-o", db or self.db]
        if rebuild:
            args.append("--rebuild")
        env = dict(os.environ, RELIC_CONFIG=str(self.config), RELIC_TEST_PLAN=str(self.plan),
                   TEST_COMPILE="1" if compile_objects else "", TEST_REPLACE_OBJECT="1" if replace_object else "")
        if interrupt:
            # Stop the driver after the build has finished and before
            # the extractor can publish the new database.
            with subprocess.Popen(args, cwd=cwd or self.root, env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
                try:
                    self.assertTrue(select.select([proc.stdout], [], [], 30)[0])
                    self.assertEqual(proc.stdout.readline(), "ready\n")
                finally:
                    proc.kill()
                    proc.communicate(timeout=10)
            return
        result = subprocess.run(args, cwd=cwd or self.root, env=env, capture_output=True,
                                text=True, timeout=60)
        if error:
            self.assertNotEqual(result.returncode, 0, result.stderr)
            self.assertIn(error, result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stderr

    def names(self, *expected, db=None):
        rows = ((db or self.db) / "variables.facts").read_text().splitlines()
        self.assertCountEqual([row.split("\t")[1] for row in rows], expected)

    def check_private_value(self, report):
        self.assertNotIn("omit-me", report)
        for path in self.db.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"omit-me", path.read_bytes(), path)

    def test_failed_build_and_recovery_with_the_same_command(self):
        initial = [self.first, self.second]
        self.build(initial, compile_objects=True)
        self.names("one", "control")
        previous = (self.db / "compilations.facts").resolve()
        (self.root / "new.c").write_text("int added;\n")
        (self.root / "b.c").write_text("#error stop after compiling the other objects\n")
        changed = [self.command("new.c"), self.command("a.c", "-DNAME=two"), self.second]
        self.build(changed, compile_objects=True, error="--rebuild")
        self.assertTrue((self.root / "new.o").is_file())
        self.assertTrue((self.root / "a.o").is_file())
        (self.root / "b.c").write_text("int control;\n")
        for retry in ([self.second], []):
            self.build(retry, error="--rebuild")
            self.assertFalse((self.root / "started").exists())
            self.assertEqual((self.db / "compilations.facts").resolve(), previous)
            self.names("one", "control")
        # A retry with `--rebuild` can still skip `a.o` and `new.o`.
        # Even a trace that includes both original commands misses the
        # new object from the failed build. Keep the old database.
        for partial in ([self.second], changed[1:]):
            message = self.build(partial, compile_objects=True, rebuild=True, error="--rebuild")
            self.assertIn("clean", message.lower())
            self.assertEqual((self.db / "compilations.facts").resolve(), previous)
            self.build([], error="--rebuild")
            self.names("one", "control")
        for obj in self.root.glob("*.o"):
            obj.unlink()
        self.build(changed, compile_objects=True, rebuild=True)
        self.names("two", "control", "added")
        self.assertIn("reused 3 commands, extracted 0", self.build([]))

    def test_interrupt_after_compiling_an_object(self):
        self.build([self.first, self.second])
        changed = self.command("a.c", "-DNAME=two")
        self.build([changed], compile_objects=True, interrupt=True)
        self.assertTrue((self.root / "a.o").is_file())
        self.build([], error="--rebuild")
        self.names("one", "control")
        self.build([changed, self.second], rebuild=True)
        self.names("two", "control")

    def test_object_changed_outside_the_trace(self):
        self.build([self.first, self.second], compile_objects=True)
        self.assertIn("reused 2 commands, extracted 0", self.build([]))
        # The source did not change. An external build changed only
        # the flag that determines the variable name in `a.o`.
        changed = self.command("a.c", "-DNAME=external_build")
        subprocess.run(changed["arguments"], cwd=self.root, check=True)
        self.build([], error="--rebuild")
        self.names("one", "control")
        self.build([changed, self.second], compile_objects=True, rebuild=True)
        self.names("external_build", "control")
        self.assertIn("reused 2 commands, extracted 0", self.build([]))

    def test_object_permissions_and_contents(self):
        self.build([self.first], compile_objects=True)
        obj = self.root / "a.o"
        original = obj.stat()
        # A change in permissions updates `ctime`. The same object
        # still represents the command that built it.
        obj.chmod(original.st_mode ^ 0o040)
        self.assertIn("reused 1 command, extracted 0", self.build([]))
        # A content change must invalidate the command even when
        # the file size and modification time stay the same.
        data = bytearray(obj.read_bytes())
        data[0] ^= 1
        obj.write_bytes(data)
        os.utime(obj, ns=(original.st_atime_ns, original.st_mtime_ns))
        self.build([], error="--rebuild")
        self.names("one")

    def test_object_replaced_during_extraction(self):
        # The extractor wrapper replaces `a.o` after Bear exits. Check
        # the saved command and a command from the new trace separately.
        for entries in ([], [self.command("a.c", "-DNAME=two")]):
            with self.subTest(entries=entries):
                self.build([self.first, self.second], compile_objects=True, rebuild=True)
                previous = (self.db / "compilations.facts").resolve()
                report = self.build(entries, compile_objects=True, replace_object=True, error="--rebuild")
                self.assertIn("relic: reused", report)
                self.assertEqual((self.db / "compilations.facts").resolve(), previous)
                self.names("one", "control")

    def test_rebuild_distinguishes_a_skipped_object_from_a_removed_target(self):
        self.build([self.first, self.second], compile_objects=True)
        self.build([self.second], compile_objects=True, rebuild=True, error="--rebuild")
        self.names("one", "control")
        # A clean build can remove the target for `a.o` even when
        # the source file `a.c` still exists.
        (self.root / "a.o").unlink()
        self.build([self.second], compile_objects=True, rebuild=True)
        self.names("control")

    def test_output_changes_source(self):
        self.build([self.command("a.c", "-DNAME=one", output="impl.o")], compile_objects=True)
        self.names("one")
        # Both sources remain on disk. Only `b.c` now supplies `impl.o`.
        self.build([self.command("b.c", output="./impl.o")], compile_objects=True)
        self.names("control")
        self.assertIn("reused 1 command, extracted 0", self.build([]))

    def test_output_from_compiler_arguments(self):
        def entry(source, args):
            return dict(directory=str(self.root), file=source, arguments=["cc", "-c", source, *args])

        # Bear can omit `output` when the compiler reads the name from
        # an argument such as `-oimpl.o` or from a response file.
        (self.root / "opts.rsp").write_text("-o impl.o\n")
        for args in (["-oimpl.o"], ["--output=impl.o"], ["--output", "impl.o"], ["@opts.rsp"]):
            with self.subTest(args=args):
                self.build([entry("a.c", args)], compile_objects=True, rebuild=True)
                self.names("NAME")
                (self.root / "impl.o").unlink()
                self.build([entry("b.c", args)], compile_objects=True)
                self.names("control")
                self.assertIn("reused 1 command, extracted 0", self.build([]))

    def test_parent_directory_after_a_symbolic_link(self):
        # Bear can remove `link/..` from the output path. The file system
        # follows `link` to `other/nested` first, so `link/..` names `other`.
        (self.root / "other/nested").mkdir(parents=True)
        (self.root / "link").symlink_to("other/nested")
        for name in ("-", "common.o"):
            with self.subTest(name=name):
                db = self.root / f"db-{name}"
                local = self.root / name
                other = self.root / "other" / name
                first = self.command("a.c", "-DNAME=one", "-S", output=f"./{name}")
                second = self.command("b.c", "-S", output=f"link/../{name}")
                first["output"] = second["output"] = str(local)
                self.build([first], compile_objects=True, db=db)
                before = local.read_bytes()
                self.build([second], compile_objects=True, db=db)
                self.assertEqual(local.read_bytes(), before)
                self.assertTrue(other.is_file())
                self.names("one", "control", db=db)
                saved = json.loads((db / ".relic-current/build.json").read_text())
                self.assertEqual({row["file"]: row["object_state"]["path"] for row in saved["commands"]},
                                 {"a.c": str(local), "b.c": str(other)})
                self.assertIn("reused 2 commands, extracted 0", self.build([], db=db))
                local.write_text("changed outside the build\n")
                self.build([], db=db, error="the saved object")

    def test_syntax_check_cannot_replace_a_regular_file(self):
        # A syntax check writes no object. Neither Bear's recorded
        # `common.o` nor the path through `link/..` identifies a replacement.
        (self.root / "other/nested").mkdir(parents=True)
        (self.root / "link").symlink_to("other/nested")
        for owner, output in (("common.o", "common.o"), ("other/common.o", "link/../common.o")):
            with self.subTest(output=output):
                obj = self.root / owner
                db = obj.parent / "db"
                real = self.command("a.c", "-DNAME=one", output=str(obj))
                syntax = self.command("b.c", "-fsyntax-only", output=output)
                syntax["output"] = str(self.root / "common.o")
                self.build([real], compile_objects=True, db=db)
                before = obj.read_bytes()
                self.build([syntax], compile_objects=True, db=db, error="ambiguous outputs")
                self.assertEqual(obj.read_bytes(), before)
                self.names("one", db=db)

    def test_rejected_command_cannot_replace_a_local_output(self):
        # The compiler writes `other/common.o` through `link/..`. If Relic
        # rejects the arguments, Bear's shorter path can refer to the
        # unrelated object that `a.c` produced in the current directory.
        (self.root / "other/nested").mkdir(parents=True)
        (self.root / "link").symlink_to("other/nested")
        local = self.root / "common.o"
        other = self.root / "other/common.o"
        first = self.command("a.c", "-DNAME=one", output=str(local))
        for reason in ("wrapper", "removed input"):
            with self.subTest(reason=reason):
                other.unlink(missing_ok=True)
                self.build([first], compile_objects=True, rebuild=True)
                before = local.read_bytes()
                second = self.command("b.c", output="link/../common.o")
                second["output"] = str(local)
                if reason == "wrapper":
                    subprocess.run(second["arguments"], cwd=self.root, check=True)
                    second["arguments"][:0] = ["bad-wrap", "env", "PRIVATE=omit-me"]
                else:
                    obj = self.root / "mode=debug.o"
                    obj.touch()
                    (self.root / "objs.rsp").write_text("mode=debug.o\n")
                    second["arguments"].insert(1, "@objs.rsp")
                    subprocess.run(second["arguments"], cwd=self.root, check=True, capture_output=True)
                    obj.unlink()
                self.assertTrue(other.is_file())
                self.check_private_value(self.build([second], error="ambiguous outputs"))
                self.assertEqual(local.read_bytes(), before)
                self.names("one")

    def test_standard_output_and_a_file_named_dash(self):
        # Bear can report the same absolute name for `-o -` and `-o ./-`.
        # A file named `-` can exist while both sources use standard output.
        dash = self.root / "-"
        dash.write_text("unrelated file\n")
        first = self.command("a.c", "-DNAME=one", "-S", output="-")
        del first["output"]
        second = self.command("b.c", "-S", output="-")
        second["output"] = str(dash)
        self.build([first], compile_objects=True)
        self.build([self.second], compile_objects=True)
        self.names("one", "control")
        (self.root / "b.o").unlink()
        self.build([first, second], compile_objects=True, rebuild=True)
        self.assertEqual(dash.read_text(), "unrelated file\n")
        joined = dict(second, arguments=["cc", "-S", "-o-", "b.c"])
        self.build([joined], compile_objects=True)
        self.assertEqual(dash.read_text(), "unrelated file\n")
        self.names("one", "control")
        real = self.command("a.c", "-DNAME=real", "-S", output="./-")
        real["output"] = str(dash)
        self.build([real], compile_objects=True)
        self.names("one", "real", "control")
        self.assertIn("reused 3 commands, extracted 0", self.build([]))
        saved = json.loads((self.db / ".relic-current/build.json").read_text())
        self.assertCountEqual([entry["output"] for entry in saved["commands"]], ["-", "-", str(dash)])
        dash.write_text("changed outside the build\n")
        self.build([], error="the saved object")

    def test_linker_writes_a_program_named_dash(self):
        # A trace can keep the link command intact. The linker writes
        # a file named `-`, so an external change must invalidate the build.
        (self.root / "a.c").write_text("int one;\nint main(void) { return 0; }\n")
        link = dict(directory=str(self.root), file="a.c", arguments=["cc", "-o", "-", "a.c"])
        self.build([link], compile_objects=True)
        self.names("one")
        dash = self.root / "-"
        self.assertTrue(dash.is_file())
        self.assertIn("reused 1 command, extracted 0", self.build([]))
        dash.write_text("changed outside the build\n")
        self.build([], error="the saved object")

    def test_bear_can_record_a_link_as_a_compile_to_standard_output(self):
        # Bear can add `-c` to `cc -o - a.c`. The resulting command can
        # also describe a compiler that writes an object to standard output.
        # When `-` exists, require a full trace before changing the source.
        dash = self.root / "-"

        def link(source, name):
            (self.root / source).write_text(f"int {name};\nint main(void) {{ return 0; }}\n")
            subprocess.run(["cc", "-o", "-", source], cwd=self.root, check=True)
            self.assertTrue(dash.is_file())
            return dict(directory=str(self.root), file=source, output=str(dash),
                        arguments=["cc", "-c", "-o", "-", source])

        self.build([link("a.c", "one")])
        self.names("one")
        self.build([link("b.c", "control")], error="ambiguous outputs")
        self.names("one")

    def test_syntax_check_cannot_replace_a_file_named_dash(self):
        # Bear records the same path for both commands. The syntax
        # check writes no file and cannot replace the command for `a.c`.
        dash = self.root / "-"
        real = self.command("a.c", "-DNAME=one", "-S", output="./-")
        syntax = self.command("b.c", "-fsyntax-only", output="-")
        real["output"] = syntax["output"] = str(dash)
        self.build([real], compile_objects=True)
        before = dash.read_bytes()
        self.build([syntax], compile_objects=True, error="ambiguous outputs")
        self.assertEqual(dash.read_bytes(), before)
        self.names("one")

    def test_command_strings_match_original_arguments_and_outputs(self):
        # The debug output includes a space. The release command gives
        # its output in a response file. Keep both original commands.
        debug = self.command("a.c", "-DNAME=debug", output="debug target.o")
        debug["arguments"][:0] = ["env", "PRIVATE=omit-me"]
        (self.root / "options.rsp").write_text("-DNAME=release -o release.o\n")
        release = dict(file="a.c", directory=str(self.root), command="cc -c a.c @options.rsp")
        self.check_private_value(self.build([command_string(debug), release]))
        self.names("debug", "release")
        saved = json.loads((self.db / ".relic-current/build.json").read_text())
        by_output = {entry["output"]: entry["arguments"] for entry in saved["commands"]}
        self.assertIn("PRIVATE=<omitted>", by_output["debug target.o"])
        self.assertIn("@options.rsp", by_output["release.o"])
        self.assertIn("reused 2 commands, extracted 0", self.build([]))
        changed = self.command("a.c", "-DNAME=changed", output="debug target.o")
        self.build([command_string(changed)])
        self.names("changed", "release")

    def test_repeat_only_identical_commands(self):
        # The first command and its string form have the same arguments.
        # A second set of flags for the same object is ambiguous.
        rows = [self.first, self.first, command_string(self.first)]
        self.assertIn("extracted 1", self.build(rows))
        self.assertIn("reused 1 command, extracted 0", self.build(rows))
        self.assertIn("reused 1 command, extracted 0", self.build([]))
        self.build([self.first, self.command("a.c", "-DNAME=other")], error="ambiguous outputs")
        self.names("one")

    def test_conflicting_outputs_for_a_duplicate_command(self):
        # The arguments name `a.o` in both rows. A different recorded
        # output would give the same compilation two object files.
        self.build([self.first])
        self.build([self.first, dict(self.first, output="other.o")], error="ambiguous outputs")
        self.names("one")

    def test_repeated_stream_and_unknown_output_variants(self):
        # An unchanged command can identify one variant of a stream or
        # syntax check. A new command cannot identify which one to replace.
        for flags in (["-S", "-o", "-"], ["-o", "/dev/null"], ["-fsyntax-only"]):
            with self.subTest(flags=flags):
                first, second, changed = [
                    self.implicit_output(name, *flags) for name in ("first", "second", "changed")]
                second["arguments"][:0] = ["env", "PRIVATE=omit-me"]
                rows = [command_string(first), command_string(second)]
                self.check_private_value(self.build(rows, rebuild=True))
                self.assertIn("reused 2 commands, extracted 0", self.build([]))
                repeat = [command_string(second), command_string(second), second]
                report = self.build(repeat)
                self.check_private_value(report)
                self.assertIn("reused 2 commands, extracted 0", report)
                self.build([command_string(changed)], error="ambiguous outputs")
                self.names("first", "second")

    def test_rejected_wrapper_keeps_its_own_output_in_either_order(self):
        rejected = self.command("a.c", "-DNAME=rejected", output="debug.o")
        rejected["arguments"][:0] = ["bad-wrap", "env", "PRIVATE=omit-me"]
        release = self.command("a.c", "-DNAME=release", output="release.o")
        debug = self.command("a.c", "-DNAME=debug", output="debug.o")
        for entries in ([rejected, release], [release, rejected],
                        [command_string(rejected), command_string(release)]):
            with self.subTest(first=entries[0]["output"], string_form="command" in entries[0]):
                report = self.build(entries, rebuild=True)
                self.assertIn("no saved arguments", report)
                self.check_private_value(report)
                self.names("release")
                self.build([debug])
                self.names("debug", "release")
                self.assertIn("reused 2 commands, extracted 0", self.build([]))

    def test_rejected_wrappers_in_separate_build_directories(self):
        # Both rejected commands have the same source and no recorded
        # arguments. Each working directory identifies one output.
        rejected, replacements = [], []
        for name in ("left", "right"):
            directory = self.root / name
            directory.mkdir()
            invalid = self.command("../a.c", directory=directory)
            invalid["arguments"][:0] = ["bad-wrap", "env", "PRIVATE=omit-me"]
            rejected.append(command_string(invalid))
            replacements.append(self.command("../a.c", f"-DNAME={name}", directory=directory))
        report = self.build([*rejected, self.first])
        self.assertIn("no saved arguments", report)
        self.check_private_value(report)
        self.build(replacements[::-1])
        self.names("left", "right", "one")
        self.assertIn("reused 3 commands, extracted 0", self.build([]))

    def test_rejected_wrapper_keeps_output_with_relative_input_paths(self):
        # Bear records an absolute source path. The compiler can use
        # `../a.c` or `-I../include` from `build`. Each debug command
        # names `debug.o` in `build`, so a retry can replace that variant.
        directory = self.root / "build"
        directory.mkdir()
        (self.root / "include").mkdir()
        source = str(self.root / "a.c")
        release = self.command(source, "-DNAME=release", output="release.o", directory=directory)
        for path, flags in (("../a.c", []), (source, ["-I../include"]), (source, ["-I", "../include"])):
            with self.subTest(path=path, flags=flags):
                debug = self.command(path, "-DNAME=debug", *flags, output="debug.o", directory=directory)
                debug["file"] = source
                debug["arguments"][:0] = ["env", "PRIVATE=omit-me"]
                rejected = dict(debug, arguments=["bad-wrap", *debug["arguments"]])
                report = self.build([rejected, release], rebuild=True)
                self.assertIn("no saved arguments", report)
                self.check_private_value(report)
                self.names("release")
                self.check_private_value(self.build([debug]))
                self.names("debug", "release")
                self.assertIn("PRIVATE=<omitted>", (self.db / ".relic-current/build.json").read_text())
                self.assertIn("reused 2 commands, extracted 0", self.build([]))

    def test_saved_command_can_fail_a_later_environment_check(self):
        # When `mode=debug.o` disappears, the argument in `@objs.rsp`
        # can be an assignment. Relic rejects the saved command. Keep
        # its output so the next trace can replace only that command.
        (self.root / "objs.rsp").write_text("mode=debug.o\n")
        obj = self.root / "mode=debug.o"
        program = self.command("a.c", "-DNAME=before", "@objs.rsp", output="prog")
        program["arguments"][:0] = ["env", "PRIVATE=omit-me"]
        fixed = self.command("a.c", "-DNAME=after", output="prog")
        inventory = self.db / ".relic-current/build.json"
        for variants in ([program, self.first], [self.first, program]):
            with self.subTest(first=variants[0]["output"]):
                obj.touch()
                self.check_private_value(self.build([*variants, self.second], rebuild=True))
                self.names("before", "one", "control")
                previous = json.loads(inventory.read_text())["commands"]
                obj.unlink()
                report = self.build([])
                self.check_private_value(report)
                self.assertIn("no saved arguments", report)
                self.names("one", "control")
                saved = json.loads(inventory.read_text())["commands"]
                self.assertEqual([row["output"] for row in saved], [row["output"] for row in previous])
                rejected, = [row for row in saved if row["output"] == "prog"]
                self.assertNotIn("arguments", rejected)
                self.assertNotIn("command", rejected)
                self.build([fixed])
                self.names("after", "one", "control")
                self.assertIn("reused 3 commands, extracted 0", self.build([]))

    def test_two_rejected_saved_variants_cannot_be_identified(self):
        # Both commands lose their arguments. Neither output can
        # identify a compilation in `compilations` by itself.
        (self.root / "objs.rsp").write_text("mode=debug.o\n")
        obj = self.root / "mode=debug.o"
        obj.touch()
        self.build([self.command("a.c", "@objs.rsp", output=name) for name in ("left.o", "right.o")])
        obj.unlink()
        self.assertIn("cannot identify the original command", self.build([]))
        self.build([], error="missing saved build commands")

    def test_redacted_arguments_cannot_identify_distinct_variants(self):
        # Both commands record `EXTRA=<omitted>`. They are distinct in
        # the trace. Never choose an output by the order of the rows.
        commands = []
        for setting in ("omit-me", "other"):
            command = self.command("a.c", "-DNAME=one")
            command["arguments"][:0] = ["env", f"EXTRA={setting}"]
            commands.append(command_string(command))
        report = self.build(commands)
        self.assertIn("extracted 2", report)
        self.assertIn("cannot identify the original command", report)
        self.check_private_value(report)
        self.build([], error="missing saved build commands")

    def test_invalid_trace_does_not_quote_the_command(self):
        report = self.build([dict(self.first, arguments="PRIVATE=omit-me")], error="invalid Bear trace")
        self.check_private_value(report)

    def test_shared_temporary_output(self):
        # Simulate a build that moves `tmp.o` to a separate destination
        # after each command. A new command for `a.c` must keep the facts
        # for `b.c`.
        first = self.command("a.c", "-DNAME=one", output="tmp.o")
        second = self.command("b.c", output="tmp.o")
        self.build([first, second])
        self.names("one", "control")
        self.build([self.command("a.c", "-DNAME=two", output="tmp.o")])
        self.names("two", "control")
        self.assertIn("reused 2 commands, extracted 0", self.build([]))

    def test_partial_build_changes_the_shared_object(self):
        first = self.command("a.c", "-DNAME=one", output="tmp.o")
        second = self.command("b.c", output="tmp.o")
        self.build([first, second], compile_objects=True)
        previous = (self.db / "compilations.facts").resolve()
        # Compiling only `a.c` overwrites the `tmp.o` recorded for `b.c`.
        changed = self.command("a.c", "-DNAME=two", output="tmp.o")
        report = self.build([changed], compile_objects=True, error="--rebuild")
        self.assertIn(f"the saved object for {self.root / 'b.c'} changed. Clean the build", report)
        self.assertEqual((self.db / "compilations.facts").resolve(), previous)
        self.names("one", "control")

    def test_rename_source_with_temporary_output(self):
        # The build moves `tmp.o` after compilation. The previous source
        # disappeared, so the new source can use the same temporary name.
        self.build([self.command("a.c", "-DNAME=one", output="tmp.o")])
        (self.root / "a.c").rename(self.root / "renamed.c")
        self.build([self.command("renamed.c", "-DNAME=two", output="tmp.o")])
        self.names("two")
        self.assertIn("reused 1 command, extracted 0", self.build([]))

    def test_rename_one_source_with_a_shared_object_left_in_place(self):
        # A build that copies `tmp.o` after each compile leaves that file
        # in place. A partial trace for `r.c` must not replace the command
        # for the surviving source, even if an earlier run saw the deletion.
        for renamed, kept in [("a.c", "b.c"), ("b.c", "a.c")]:
            for delayed in (False, True):
                with self.subTest(renamed=renamed, delayed=delayed):
                    db = self.root / f"db-{renamed}-{delayed}"
                    first = self.command("a.c", "-DNAME=one", output="tmp.o")
                    second = self.command("b.c", output="tmp.o")
                    self.build([first, second], compile_objects=True, db=db)
                    self.names("one", "control", db=db)
                    (self.root / renamed).rename(self.root / "r.c")
                    if delayed:
                        self.build([], db=db)
                        self.names("control" if kept == "b.c" else "one", db=db)
                    previous = (db / "compilations.facts").resolve()
                    changed = self.command("r.c", "-DNAME=two", output="tmp.o")
                    message = self.build([changed], compile_objects=True, error="--rebuild", db=db)
                    self.assertIn("ambiguous outputs", message)
                    self.assertEqual((db / "compilations.facts").resolve(), previous)
                    self.build([changed, first if kept == "a.c" else second],
                               compile_objects=True, rebuild=True, db=db)
                    self.names("two" if renamed == "a.c" else "one", "control", db=db)
                    (self.root / "r.c").rename(self.root / renamed)

    def test_device_output_updates_only_the_same_source(self):
        first = self.command("a.c", "-DNAME=one", output="/dev/null")
        second = self.command("b.c", output="/dev/null")
        self.build([first, second], compile_objects=True)
        self.names("one", "control")
        changed = self.command("a.c", "-DNAME=two", output="/dev/null")
        self.build([changed], compile_objects=True)
        self.names("two", "control")
        self.assertIn("reused 2 commands, extracted 0", self.build([changed], compile_objects=True))
        self.names("two", "control")

    def test_shared_output_history_survives_removal_of_all_sources(self):
        # A build copies `tmp.o` after compiling each source. Even if
        # both original sources disappear, adding `s.c` later must not
        # discard the current command for `r.c`.
        for empty_build in (False, True):
            with self.subTest(empty_build=empty_build):
                db = self.root / f"shared-{empty_build}"
                for name in "abrs":
                    (self.root / f"{name}.c").write_text(f"int {name};\n")
                a, b, r, s = [self.command(f"{name}.c", output="tmp.o") for name in "abrs"]

                def check_unchanged():
                    previous = (db / ".relic-current").resolve()
                    self.build([], db=db)
                    self.assertEqual((db / ".relic-current").resolve(), previous)

                self.build([a, b], compile_objects=True, db=db)
                self.names("a", "b", db=db)
                check_unchanged()
                (self.root / "a.c").unlink()
                (self.root / "b.c").unlink()
                if empty_build:
                    (self.root / "tmp.o").unlink()
                    self.build([], db=db)
                    self.names(db=db)
                    check_unchanged()
                self.build([r], compile_objects=True, db=db)
                self.names("r", db=db)
                check_unchanged()
                message = self.build([s], compile_objects=True, error="--rebuild", db=db)
                self.assertIn("ambiguous outputs", message)
                self.names("r", db=db)
                self.build([r, s], compile_objects=True, rebuild=True, db=db)
                self.names("r", "s", db=db)
                check_unchanged()
                # A full build can start using `tmp.o` for one source
                # at a time. Subsequent switches can then replace it.
                self.build([r], compile_objects=True, rebuild=True, db=db)
                self.build([s], compile_objects=True, db=db)
                self.names("s", db=db)
                check_unchanged()

    def program(self, *sources):
        # For `cc b.c a.c -o prog`, Bear records a separate command
        # for each source. Both commands have the same output, `prog`.
        subprocess.run(["cc", *sources, "-o", "prog"], cwd=self.root, check=True)
        self.build([dict(directory=str(self.root), file=source, output="prog",
                         arguments=["cc", "-c", "-o", "prog", source]) for source in sources])
        # The extractor can sort source paths before saving the commands.
        saved = json.loads((self.db / ".relic-current/build.json").read_text())
        self.assertCountEqual([entry["file"] for entry in saved["commands"]], sources)

    def test_add_sources_to_a_shared_program(self):
        (self.root / "b.c").write_text("int control;\nint main(void) { return 0; }\n")
        (self.root / "a.c").write_text("int first;\n")
        (self.root / "c.c").write_text("int extra;\n")
        variables = {"a.c": "first", "b.c": "control", "c.c": "extra"}
        for sources in (["b.c"], ["a.c", "b.c"], ["c.c", "a.c", "b.c"], ["b.c", "c.c", "a.c"]):
            self.program(*sources)
            self.names(*(variables[source] for source in sources))
        self.assertIn("reused 3 commands, extracted 0", self.build([]))
        self.names("first", "control", "extra")

    def test_split_and_combine_sources_in_a_shared_program(self):
        (self.root / "b.c").write_text("int control;\nint main(void) { return 0; }\n")
        self.program("a.c", "b.c")
        self.names("NAME", "control")
        (self.root / "a.c").unlink()
        (self.root / "c.c").write_text("int left;\n")
        (self.root / "d.c").write_text("int right;\n")
        self.program("b.c", "c.c", "d.c")
        self.names("control", "left", "right")
        self.assertIn("reused 3 commands, extracted 0", self.build([]))
        (self.root / "c.c").unlink()
        (self.root / "d.c").unlink()
        (self.root / "e.c").write_text("int combined;\n")
        self.program("b.c", "e.c")
        self.names("control", "combined")
        self.assertIn("reused 2 commands, extracted 0", self.build([]))

    def test_compiler_actions_keep_distinct_outputs(self):
        # All commands use `-c a.c`. Each action selects a different
        # output, so each command must keep its own variable declaration.
        names = []
        for name, output, flags in [
                ("normal", "a.o", []), ("tree", "a.ast", ["-emit-ast"]),
                ("assembly", "a.s", ["-S"]), ("bitcode", "a.bc", ["-emit-llvm"]),
                ("text", "a.ll", ["-S", "-emit-llvm"])]:
            self.build([self.implicit_output(name, *flags)], compile_objects=True)
            self.assertTrue((self.root / output).is_file(), output)
            names.append(name)
            self.names(*names)
        self.assertIn("reused 5 commands, extracted 0", self.build([]))
        self.names(*names)

    def test_syntax_check_cannot_replace_the_object_command(self):
        normal = self.implicit_output("normal")
        syntax = self.implicit_output("syntax", "-fsyntax-only")
        self.build([normal], compile_objects=True)
        # A syntax check has no output to match against `a.o`. Keep the
        # database until a full trace identifies both commands.
        report = self.build([syntax], compile_objects=True, error="--rebuild")
        self.assertIn("clean", report.lower())
        self.names("normal")
        self.build([normal, syntax], compile_objects=True, rebuild=True)
        self.names("normal", "syntax")
        # The saved syntax check now matches the complete command.
        self.assertIn("reused 2 commands, extracted 0", self.build([syntax], compile_objects=True))
        self.names("normal", "syntax")

    def test_implicit_outputs_in_separate_directories(self):
        def variant(directory, name):
            path = self.root / directory
            path.mkdir(exist_ok=True)
            return dict(directory=str(path), file="../a.c",
                        arguments=["cc", f"-DNAME={name}", "-c", "../a.c"])

        self.build([variant("debug", "debug"), variant("release", "release")], compile_objects=True)
        self.names("debug", "release")
        self.build([variant("debug", "changed")], compile_objects=True)
        self.names("changed", "release")
        self.assertIn("reused 2 commands, extracted 0", self.build([]))

    def test_repeated_variant_keeps_declaration_owner(self):
        (self.root / "common.h").write_text("struct point { int x; };\n")
        (self.root / "a.c").write_text('#include "common.h"\nint NAME;\n')
        debug = self.command("a.c", "-DNAME=debug", output="debug.o")
        release = self.command("a.c", "-DNAME=release", output="release.o")
        self.build([debug, release], compile_objects=True)
        # If the merged command list puts `release.o` first, the declaration
        # of `struct point` changes ownership. Relic must then extract both.
        (self.root / "release.o").unlink()
        self.assertIn("reused 2 commands, extracted 0", self.build([release], compile_objects=True))
        self.names("debug", "release")

    def test_missing_bear_preserves_previous_build_status(self):
        self.build([self.first, self.second])
        self.bear = self.root / "missing-bear"
        report = self.build([], error="missing-bear")
        self.assertIn(str(self.bear), report)
        self.assertIn("docs/build.md", report)
        self.bear = DRIVER
        self.assertIn("reused 2 commands, extracted 0", self.build([]))
        # A failed start must preserve an earlier interruption too.
        self.build([self.first], interrupt=True)
        self.bear = self.root / "missing-bear"
        self.build([], rebuild=True, error="missing-bear")
        self.bear = DRIVER
        self.build([], error="--rebuild")
        self.assertFalse((self.root / "started").exists())

    def test_identity_change_requires_a_full_trace(self):
        self.build([self.first, self.second])
        other = self.root / "other"
        other.mkdir()
        for change in (dict(command="make -B"), dict(cwd=other), dict(root=other)):
            self.build([self.second], error="--rebuild", **change)
            self.assertFalse((self.root / "started").exists())
            self.names("one", "control")
        self.build([self.first, self.second], command="make -B", rebuild=True)
        self.build([self.command("a.c", "-DNAME=two")], error="--rebuild")
        self.names("one", "control")
        self.build([self.first, self.second], rebuild=True)
        self.assertIn("reused 2 commands, extracted 0", self.build([]))

    def test_parent_components_and_literal_backslash(self):
        directory = self.root / "build"
        directory.mkdir()
        source = r"a\b.c"
        (self.root / source).write_text("int literal;\n")
        command = self.command("../a.c", "-DNAME=one", output="../build/a.o", directory=directory)
        self.build([command, self.command(source)])
        self.assertIn("reused 2 commands, extracted 0", self.build([]))
        self.names("one", "literal")
        self.build([self.command(str(self.root / "a.c"), "-DNAME=two", output="a.o", directory=directory)])
        self.names("two", "literal")
        self.assertIn("reused 2 commands, extracted 0", self.build([]))

    def test_redacted_environment_and_rejected_wrapper(self):
        self.first["arguments"][:0] = ["env", "EXTRA=omit-me"]
        self.build([self.first, self.second])
        self.assertIn("reused 2 commands, extracted 0", self.build([]))
        self.first["arguments"].insert(0, "unknown-wrapper")
        report = self.build([self.first])
        self.assertIn("no saved arguments", report)
        self.names("control")
        self.assertTrue((self.db / "diagnostics.facts").read_text())
        self.check_private_value(report)
        self.assertIn("reused 1 command, extracted 1", self.build([self.command("a.c", "-DNAME=two")]))
        self.names("two", "control")
        self.build([self.first])
        self.build([], error="--rebuild")
        self.names("control")

    def test_legacy_and_damaged_inventory_require_a_full_trace(self):
        self.db.mkdir()
        (self.db / "relic-db.json").write_text("{}")
        self.build([self.first], error="--rebuild")
        self.assertFalse((self.root / "started").exists())
        self.build([self.first, self.second], rebuild=True)
        (self.db / ".relic-current/build.json").write_text("[]")
        self.build([self.second], error="--rebuild")
        self.assertFalse((self.root / "started").exists())
        self.names("one", "control")

    def test_copy_with_regular_files_preserves_the_original_directory(self):
        self.build([self.first, self.second])
        copy = self.root / "copy"
        shutil.copytree(self.db, copy, symlinks=False)
        self.build([self.command("a.c", "-DNAME=two"), self.second], db=copy, rebuild=True)
        self.assertTrue((copy / ".relic-current").is_symlink())
        self.names("two", "control", db=copy)
        self.names("one", "control")
        saved, = copy.glob(".relic-copy-*")
        self.names("one", "control", db=saved)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--output"]:
        trace(Path(os.environ["RELIC_TEST_PLAN"]), Path(sys.argv[2]))
    elif any(arg.startswith("--build-commands=") for arg in sys.argv):
        os.execv(EXTRACTOR, [EXTRACTOR, *sys.argv[1:]])
    elif any(arg.startswith("--facts-dir=") for arg in sys.argv):
        if os.getenv("TEST_REPLACE_OBJECT"):
            subprocess.run(["cc", "-DNAME=external_build", "-c", "a.c", "-o", "a.o"],
                           cwd=Path(os.environ["RELIC_TEST_PLAN"]).parent, check=True)
            os.execv(EXTRACTOR, [EXTRACTOR, *sys.argv[1:]])
        print("ready", flush=True)
        sys.stdin.readline()
    else:
        unittest.main(verbosity=2)
