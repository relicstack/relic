# Resume work on incremental database updates

Work paused on `feature/incremental-db` before the final test on a full
project. The branch starts at `c6251a0`. Keep the query submodule at
`910bd04` when you reproduce the last results.

## What works

Run `create-db` again with the same output directory. Relic checks the
inputs to each compiler command and reuses facts from unchanged commands.
For example, if only `a.c` changes, Relic can reuse the facts for `b.c`.
If both files include a header that changes, Relic extracts both files.
See [Update a database](writing-a-query.md#update-a-database) for the commands.

## Where to start in the code

1. Read [build.rs](../crates/relic-core/src/build.rs) to see how Relic
   combines a partial Bear trace with the saved commands. A complete
   `compile_commands.json` replaces the command list.
2. Read [incremental_inputs.h](../languages/cpp/extractors/clang/src/incremental_inputs.h)
   to see how Relic checks compiler settings, file contents and missing
   headers. A missing header can appear later and change `__has_include`.
3. Follow [fact_cache.h](../languages/cpp/extractors/clang/src/fact_cache.h)
   and [unit_facts.h](../languages/cpp/extractors/clang/src/unit_facts.h).
   Relic combines the facts for the current commands. A partial update
   still writes a complete set of fact files. IDs can change.
4. Read [snapshot.rs](../crates/relic-core/src/snapshot.rs) to see how
   Relic switches `.relic-current` after the new database is complete.

## Last checks

The native suite passed. Both native and Docker runs passed all 104 query
cases. Docker skipped one test because its temporary directory did not
permit execution. The same test passed on the host. The update examples
in the query guide also passed.

The regression tests cover stale module headers, output to a stream,
commands stored as strings, rejected wrappers and duplicate commands.
The last change distinguishes dependency files from object files.
For example, `clang -M -MF deps.d a.c -o common.o` leaves `common.o`
unchanged. Relic must keep the facts for the source that produced
`common.o`. Also check preprocessor mode when a wrapper hides the
compiler name. The filename `unit.cpp` must not select that mode.

## Next steps

1. Repeat the interrupted checks for ambiguous output paths, concurrent
   readers and interrupted builds. Run `make test` if the code or tools
   have changed. See [Build Relic](build.md) for the tested Bear versions.
2. Run the full project comparison on the saved revision. Check that the
   second build reuses every successful command and preserves the facts.
   The previous full comparison used an earlier extractor.
3. Review the list of environment variables in `IncrementalInputs::command`
   and the time checks in `TimeInputs`. The list needs maintenance when
   Clang reads new settings. The pragma check can trigger unnecessary
   time checks. Test any change against a clean extraction with `--rebuild`.
4. Check whether a plain C++20 file compiled with `clang-cl` can reuse
   facts on the second run. Relic deliberately repeats extraction when
   it cannot verify all module inputs.

Bear can omit a command or change a path. If the trace cannot identify
a command, start with a clean build and use `--rebuild`. See
[Build coverage](limitations.md) for the known limits.
