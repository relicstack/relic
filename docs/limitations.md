# Relic limitations

- **Platform.** The native tools target Linux with Clang 22 and Soufflé.
  The published Docker image requires a `linux/amd64` container. Other
  hosts need a compatible Docker environment and may need emulation.
  On systems with SELinux, the host policy must allow Docker to read
  the project directory and write the database.
- **C++.** Support for classes, templates and virtual dispatch is incomplete.
- **Build coverage.** Build tracing misses files that were already up to date.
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
