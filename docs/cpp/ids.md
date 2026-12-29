# Joining facts by ID

An ID is a number that identifies one entity in a Relic database. Start
with the entity you want to report. A function, one declaration of it and
a call to it each have their own ID.

```c
int twice(int);
int twice(int n) { return n + n; }
int run(void) { return twice(3); }
```

| To find | Use | In this example |
| --- | --- | --- |
| The function | `functions(func_id, name, kind, is_variadic)` | One ID for `twice` |
| Each declaration | `func_decls(decl_id, func_id, is_definition)` | Two sites with flags 0 and 1 |
| The parameter | `func_params(param_id, type_id, func_id, index)` | One parameter at index 0 |
| Each use of `n` | `decl_refs_var(expr_id, var_id, func_id)` | Two expressions with the same variable ID |
| The direct call | `calls(call_id, caller_id, callee_id, kind)` | The caller is `run` and the target is `twice` |

## Choose the location

Use `get_location(func_id, ...)` to find the definition. A prototype on
its own has no definition span. Use `decl_id` for each declaration, or
`call_id` for the place that calls the function.

Try this in the [Workbench](../../tools/workbench/) with **stdlib** enabled.
The result includes the prototype on line 1 and the definition on line 2.

```souffle
.decl result(line:number, definition:number)
.output result
result(line, definition) :-
    functions(f, "twice", _, _),
    func_decls(site, f, definition),
    get_location(site, _, line, _, _, _).
```

For variables, `var_decls(decl_id, var_id, kind)` makes the same distinction
between a declaration site and the variable. Join `func_params.param_id` to
`variables.var_id` to look up a parameter's name. Two parameters named
`n` in different functions have different IDs.

## Read the source span

The [core schema](../../model/schema/core.dl) stores the start and end as
pairs of coordinates. The helper resolves the file name and groups the
two lines together. Take care when switching between them.

```text
locations(node, file_id, start_line, start_column, end_line, end_column)
get_location(node, file_name, start_line, end_line, start_column, end_column)
```

Lines and columns start at 1. Parameter and child indexes start at 0.
An **ID** of 0 means the entity is absent, for example a call with no
enclosing function. Check the [schema](../../model/schema/cpp.dl) for the
meaning of each column.

## How the extractor assigns IDs

[FactWriter](../../languages/cpp/extractor/src/fact_writer.h) allocates IDs
from a single counter that starts at 1.

- `label(key)` reuses the number for a key it has seen. Clang's Unified
  Symbol Resolution string identifies a declaration across translation units.
  The extractor prefixes keys to keep namespaces separate, including `usr:`
  for declarations, `type:` for types, `file:` for files and `folder:` for
  directories.
- [FactVisitor](../../languages/cpp/extractor/src/fact_visitor.h) matches
  parameters by function ID and position. The prototype `int twice(int);`
  and the definition `int twice(int n) { ... }` share a parameter ID even
  when they occur in separate files. Use `param_decls` for each written name.
  For static functions, the key includes the physical file of the definition
  so helpers in `left/io.c` and `right/io.c` keep separate IDs.
- `fresh_id()` allocates a new number. The visitor remembers the number for
  each syntax node, so a second visit to the same node gets the same ID.
  Two occurrences of `n` still have distinct expression IDs.

Compare IDs for equality within one database. They can change between
extractions and their order says nothing about execution. The CLI records
the extractor's next available ID in `relic-db.json`. Resuming extraction
would also require the mapping from shared keys to IDs.
