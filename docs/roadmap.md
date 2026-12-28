# Roadmap

The [preview](../README.md) supports C on Linux. The next priority is to
use the order of operations to improve [query results](limitations.md).

## Track which values reach a read

```c
char *cmd = getenv("COMMAND");
cmd = "safe";
system(cmd);
```

Today, `find_taint` can report this call because it sees both assignments.
The control-flow graph records which statements can execute next. Following
those edges should let the query see that the second assignment replaces
the first on every path to `system`.

The same information can help determine whether a local has been initialized,
whether a freed pointer was cleared and which length an allocation uses.

## Follow calls and pointers more precisely

- Keep inputs to separate calls of the same helper apart.
- Track writes through pointers and nested fields. Check which object a
  pointer can refer to at each use.
- Narrow the targets of indirect calls when an array index is known.

## Check results on larger builds

Use [the TPM simulator](example.md) to check extraction across files. For each
incorrect result, reduce the code to a small example and add it to the
[query tests](https://github.com/relicstack/relic-queries/tree/v0.1.0/tests/cpp).
Record the build flags when comparing results across configurations.
