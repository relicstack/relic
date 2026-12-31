# Joining facts by ID

An ID is a number that identifies one entity in a Relic database. Start
with the entity you want to report. A function, one declaration of it and
a call to it each have their own ID. The following example uses the
[development schema](../writing-a-query.md#use-the-development-schema).

```c
int twice(int);
int twice(int n) { return n + n; }
int run(void) { return twice(3); }
```

| To find | Use | In this example |
| --- | --- | --- |
| The function | `functions(func_id, name, kind, is_variadic)` | One ID for `twice` |
| Each declaration | `func_decls(decl_id, func_id, is_definition)` | The prototype has flag 0. The definition has flag 1. |
| The function type | `func_decl_types(decl_id, type_id)` | Both declarations of `twice` share the type `int (int)` |
| The parameter | `func_params(param_id, type_id, func_id, index)` | One parameter at index 0 |
| Each use of `n` | `decl_refs_var(expr_id, var_id, func_id)` | Two expressions with the same variable ID |
| The direct call | `calls(call_id, caller_id, callee_id, kind)` | The caller is `run` and the target is `twice` |

## Choose the location

Use `get_location(func_id, ...)` to find the definition. A prototype on
its own has no definition span. Use `decl_id` for each declaration, or
`call_id` for the place that calls the function.

Paste the C example into **Source** in the [Workbench](../../tools/workbench/).
Keep **stdlib** enabled. Run the following query to find both declarations.

```souffle
.decl result(line:number, definition:number)
.output result
result(line, definition) :-
    functions(f, "twice", _, _),
    func_decls(site, f, definition),
    get_location(site, _, line, _, _, _).
```

The row `(1, 0)` identifies the prototype on line 1. The row `(2, 1)`
identifies the definition on line 2. A join on `f` in `get_location`
would give line 2 for both rows.

For variables, `var_decls(decl_id, var_id, kind)` links each declaration
to the variable. Join `func_params.param_id` to `variables.var_id` for
the parameter name in a definition. Use
`param_decls(site_id, decl_id, index, param_id, name)` to read the name
in each declaration. The prototype of `twice` gives `""` and the
definition gives `"n"`. Both rows have the same `param_id`.
Two parameters named `n` in different functions have different IDs.

## Read the source span

In the [core schema](../../model/schema/core.dl), `locations` puts each
column after its line number. The library helper `get_location` returns
the file name and puts both line numbers before the columns.

```text
locations(node, file_id, start_line, start_column, end_line, end_column)
get_location(node, file_name, start_line, end_line, start_column, end_column)
```

Lines and byte columns start at 1. Both ranges include the last byte.
For a macro, `locations` covers the full invocation. The helper
`get_location` uses `written_locations` and can identify an
[expression inside a macro argument](../writing-a-query.md#find-a-call-inside-a-macro-argument).

Parameter and child indexes start at 0. Some ID columns use 0 for a
missing link. For example, `calls.caller_id` is 0 for a call outside
a function. Check the [schema](../../model/schema/cpp.dl) for each column.

## Compare function types across builds

A C header can declare several functions that return the same unnamed
structure or union. Relic uses the source position of this record and
one function name to identify the return type. Build options can omit
some names, so Relic tries to select a name that stays in both builds.

Relic applies these rules in order to select one name.

1. Compare the preprocessor conditions around each name with those
   around the record. Include conditions around `#include` directives.
   Prefer the name with the fewest extra conditions.
2. If the counts match, prefer the name that shares more conditions
   with the record.
3. If several names qualify, prefer a name written directly in the
   declaration. If all remaining names come from macros, apply steps
   1 and 2 to their definitions. Check nested expansions from the
   inside out. A shorter expansion has no extra conditions at the
   remaining levels.
4. If several names still qualify, use the first name in source order.

For example, include this header once in a C file. In one compilation
database, list two commands for the file. Use `-DNAME=first` for one
command. Leave `NAME` undefined for the other command.

```c
struct { int n; }
#ifdef NAME
NAME(void),
#endif
second(void);
```

With `-DNAME=first`, `first` and `second` share a return type. Only
`second` has the same conditions as the record. Relic uses `second`
in both compilations, so `func_decl_types` gives one type ID for its signature.

When no name stays present across builds, a shared record can have
different IDs. This can also happen when a command-line macro supplies
a whole list of function names. If the first name changes and all names
have the same conditions, Relic cannot tell whether the two lists refer
to one record. A function in both lists can then have two type IDs.

Two inclusions that select different names give the records separate
IDs. If two records in one compilation still have the same key, Relic
adds the physical source and include positions. These positions can
also differ across builds.

A callback field can declare a tag in its parameter list. Relic uses
the same rule to choose a `typedef` name for the enclosing record when
it identifies that tag. Compile this example with and without `-DEXTRA`.

```c
typedef struct { int (*cb)(struct S *); }
#ifdef EXTRA
A,
#endif
B;
int use(__typeof__(((B *)0)->cb));
```

Both builds use `B` to identify the `struct S` that `cb` declares.
The callback and `use` each keep one type ID. Clang can use `A` or
`B` as the linkage name for the enclosing record, so the record
itself can have two type IDs.

## How the extractor assigns IDs

[FactWriter](../../languages/cpp/extractors/clang/src/fact_writer.h) allocates IDs
from a single counter that starts at 1.

- `label(key)` reuses the number for a key it has seen. Clang's Unified
  Symbol Resolution string identifies a declaration across translation units.
  The extractor prefixes keys to keep namespaces separate, including `usr:`
  for declarations, `type:` for types, `file:` for files and `folder:` for
  directories.
- [FactVisitor](../../languages/cpp/extractors/clang/src/fact_visitor.h) matches
  parameters by function ID and position. The prototype `int twice(int);`
  and the definition `int twice(int n) { ... }` share a parameter ID even
  when they occur in separate files. Use `param_decls` for each written name.
  For static functions, the key includes the physical file of the definition
  so helpers in `left/io.c` and `right/io.c` keep separate IDs.
- `fresh_id()` allocates a new number. The visitor remembers the number for
  each syntax node, so a second visit to the same node gets the same ID.
  Two occurrences of `n` still have distinct expression IDs.

Compare IDs for equality within one database snapshot. An
[update](../writing-a-query.md#update-a-database) can change IDs even
when the database directory stays the same. Their order says nothing
about execution.

The CLI records the extractor's next available ID in `relic-db.json`.
The extraction cache also stores the mapping from shared keys to IDs.
For example, if one file calls `twice` and another defines it, an
update must keep the call and definition linked to one function ID.
