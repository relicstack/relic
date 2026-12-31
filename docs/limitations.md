# Relic limitations

- **Platform.** The native tools target Linux with Clang 22 and Soufflé.
  The published Docker image requires a `linux/amd64` container. Other
  hosts need a compatible Docker environment and may need emulation.
  On systems with SELinux, the host policy must allow Docker to read
  the project directory and write the database.
- **C++.** Support for classes, templates and virtual dispatch is incomplete.
- **Build coverage.** Start with a clean build. Run every build through
  `relic create-db --build`. A trace can miss a target that you built
  outside Relic. Relic cannot check the contents of objects that the
  build moves or deletes. It cannot detect a change of compiler flags
  outside Relic if the object keeps the same contents and modification
  time. A trace can also keep a command for a source file that the
  build no longer uses. Run a [full build with `--rebuild`](writing-a-query.md#update-a-database)
  after removing a target. Bear can omit one of two commands that
  compile the same source in different directories. A path such as
  `link/../src/a.c` can also refer to the wrong file if a tool removes
  `link/..` before it follows the symbolic link. Check that the recorded
  paths and commands match the build. Use `--compile-commands` with
  a complete compilation database if commands are missing.
  Queries that join only on shared function or variable IDs can combine
  results from [different compilations](writing-a-query.md#compare-compilations).
- **Preprocessing.** Macro expansions can share locations or lose
  their original spelling.
- **Memory.** Large projects can require substantial memory during extraction
  and query evaluation.
- **Taint tracking.** Taint can persist after reassignment or spread between
  separate calls to the same function. The analysis can miss flows through
  aliases, nested fields and copied structs.
- **Freed pointers.** The check can miss aliases and nested fields or report
  pointers cleared in both branches of a conditional.
- **Allocation sizes.** The check can use an overwritten length or miss
  arithmetic that cancels space for a string terminator.
- **Local variables.** Passing a variable’s address to a function can mask
  an uninitialized read, even if the function never writes to the variable.
- **Global variables.** Writes through aliases can go undetected.
- **Indirect calls.** Possible targets can include callbacks from other
  array indexes or other objects.
- **API names.** Name-based checks can miss wrappers or match unrelated
  functions with similar names.
- **Loop bounds.** The check can miss bounds in arithmetic or helper calls.
  It cannot establish that every path advances toward the limit.
- **Calls in loops.** The query reports only the innermost loop and cannot
  determine how often a call runs.
