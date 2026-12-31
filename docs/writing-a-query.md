# Writing a query

Start with this call in [callgraph.c](../tests/cpp/callgraph.c#L10-L13).

```c
void mid(int x) {
    void (*fp)(int) = leaf;
    fp(x);
}
```

The call spells the target as `fp`. Our query will look for `leaf` and
report `mid` and the position of `fp(x)`.

Run the commands from the engine directory after you build Relic and check
out the query library under `queries/`. See the [README](../README.md).

## Extract the example

```sh
./target/release/relic create-db tests/cpp/callgraph.c --lang cpp --project-root tests/cpp -o example-db
```

The same database also contains `twice_same_line`. Two calls there share a
line number. We will use the column number to tell them apart.

## Choose the facts

Open the [C and C++ schema](../model/schema/cpp.dl). A relation is a table.
Each `.decl` lists its columns in order. These relations identify a call
and its enclosing function.

| Relation | Relevant columns |
| --- | --- |
| `calls(call_id, caller_id, callee_id, kind)` | The call expression and the function that contains it |
| `functions(func_id, name, kind, is_variadic)` | The name of a function identified by ID |

Use the helpers in `queries/lib/stdlib.dl` for two more steps.
`call_get_target_name` resolves direct calls and known indirect targets.
`get_location` returns the file, start line, end line, start column and end
column for a node ID.

## Join the facts

Save the following text in `who_calls.dl` in the engine directory.

```souffle
#include "lib/stdlib.dl"

.decl target_name(name:symbol)
.input target_name

.decl result(caller:symbol, line:number, column:number)
.output result

result(caller, line, column) :-
    target_name(target),
    call_get_target_name(call, target),
    calls(call, caller_id, _, _),
    functions(caller_id, caller, _, _),
    get_location(call, _, line, _, column, _).
```

## Trace one row

Read the rule from top to bottom for the call on line 12. Each repeated
variable joins two tables on the same value. Each `_` ignores one column.

| Condition | Value it supplies |
| --- | --- |
| `target_name` | The command line supplies `leaf`. |
| `call_get_target_name` | One possible `call` is the expression `fp(x)`. |
| `calls` | The same `call` gives us the ID of the enclosing function. |
| `functions` | The name for that `caller_id` is `mid`. |
| `get_location` | The position of `call` is line 12, column 5. |

Joining the location on `caller_id` would give you the start of `mid`.
See [how IDs work](cpp/ids.md) for a second example.

## Run and check the result

```sh
./target/release/relic query who_calls.dl --db example-db --input target_name=leaf
```

Expect five rows in any order.

```text
caller           line  column
mid              12    5
twice_same_line  46    5
twice_same_line  46    14
twice_same_line  47    5
nested_args      53    26
```

The two calls on line 46 have different columns. If you omit the column
from the output, Soufflé merges those rows. When you extend the example
to several files, include the file name as well. For scripts, append
`--format json` to the query command.

## Find the type of a variable declaration

A variable can have more than one declaration. For example, the first
line below declares an array of unknown length. The second line gives
the array ten elements.

```c
extern int values[];
int values[10];
```

Both lines refer to the same variable. A join on the variable ID alone
pairs each line with both types. Use the declaration ID to find the type
on each line. The query compares the declared type with the type that
the compiler resolved after it read earlier declarations and initializers.

```datalog
#include "lib/stdlib.dl"

.decl result(file:symbol, line:number, declared:symbol, resolved:symbol)
.output result
result(file, line, declared, resolved) :-
    var_decls(d, v, _), variables(v, "values", _, _, _),
    var_decl_types(d, t, original), types(original, declared), types(t, resolved),
    get_location(d, file, line, _, _, _).
```

The two types agree on both lines. The first line gives `int[]` and the
second gives `int[10]`. If you add `extern int values[];` on line 3, the
declared type is `int[]`. The compiler already knows the length, so the
resolved type is `int[10]`. Both columns use canonical types. For example,
`typedef int Count; Count values;` gives `int` in both columns.

The compiler can also supply a length at the end of a C source file.
If the file contains only `int values[];`, the declared type is `int[]`
and the resolved type is `int[1]`.

## Find the function type at each declaration

In C17, a declaration can leave the parameters unspecified. A later
prototype can give their types. These three declarations refer to the
same function.

```c
int f();
int f(int n);
int f();
```

Join `func_decl_types` on the declaration ID to find the complete type
that Clang resolved on each line. Use `func_prototypes` to see whether
each declaration has a written prototype, an inherited prototype or none.

```datalog
#include "schema/cpp.dl"

.decl result(line:number, signature:symbol, prototype:symbol)
.output result
result(line, signature, prototype) :-
    func_decls(d, f, _), functions(f, "f", _, _),
    locations(d, _, line, _, _, _), func_prototypes(d, prototype),
    func_decl_types(d, t), types(t, signature).
```

| Line | Signature | Prototype |
|---|---|---|
| 1 | `int ()` | `none` |
| 2 | `int (int)` | `written` |
| 3 | `int (int)` | `inherited` |

Line 3 inherits the prototype from line 2. Both declarations have the
same type ID. Join `func_ret_types(t, result)` on that ID for the return
type. Join `func_param_types(t, 0, arg)` for the first parameter type.
Line 1 has no parameter type to join.

For `int report(int code, ...);`, `func_param_types` gives one fixed
parameter. Join `func_decl_types(d, t)` to `func_variadic_types(t)` to
find the declarations that accept additional arguments. The join uses
the type ID because different compiler options can change the parameter
list of the same function.

## Compare a prototype with its definition

A prototype can use different type names and parameter names than the
definition. In this example, both declarations describe the same function.

```c
typedef int Count;
Count
read_count(int values[4]);
int read_count(int *p) { return p[0]; }
```

Start with the declaration ID in `func_decls`. Join the return type and
the parameter list on that ID. Each parameter also has its own site ID.
Use that ID to read the type before and after the conversion to a pointer.

```datalog
#include "schema/cpp.dl"

.decl result(line:number, spelling:symbol, param:symbol, declared:symbol, received:symbol)
.output result
result(line, spelling, param, declared, received) :-
    func_decls(d, _, _), func_decl_returns(d, _, spelling),
    decl_names(d, _, line, _, _, _, "read_count", _),
    param_decls(site, d, 0, _, param),
    param_decl_types(site, adjusted, original),
    types(original, declared), types(adjusted, received).
```

| Name line | Return type | Parameter | Declared type | Received type |
|---|---|---|---|---|
| 3 | `Count` | `values` | `int[4]` | `int *` |
| 4 | `int` | `p` | `int *` | `int *` |

The first result points to `read_count` on line 3. Use `get_location`
from `lib/stdlib.dl` for the whole declaration, which starts on line 2.
In `decl_names`, a name passed as a macro argument points to the argument.
If the macro supplies the name, the range covers its invocation and
`from_macro` is `1`.

For a field or an enumerator, join `decl_names` with
`member_decls(site, member)` on the site ID. Use `member` to find uses
of the same field or enumerator. Use `compilation_nodes(unit, site)`
to find the command that selected the name.

## Find the function that declares a local type

A local record can contain another record. For example, the declaration
of `Inner` below has no separate statement.

```c
void f(void) {
    struct Outer { struct Inner { int n; } item; };
}
```

Join `tag_decls(site, _, "Inner", _)` with `type_decl_functions(site, f)`.
The function ID identifies `f`. The immediate scope in `type_decl_scopes`
is `"Record"`. Use `typedef_decls` in place of `tag_decls` for a local alias.

## Follow a predefined function name

In `const char *run(void) { return __func__; }`, the compiler supplies
an array that contains `"run"` and a terminating zero. The programmer
did not declare a local variable. Use `predefined_names` to find the
array. Each use in the same body has a separate expression ID and
shares the array ID for that identifier.

```datalog
#include "schema/cpp.dl"

.decl result(identifier:symbol, value:symbol, elements:number)
.output result
result(identifier, value, elements) :-
    predefined_names(e, _, identifier, t, _),
    expr_child(e, literal, 0, _), const_values(literal, value, _),
    array_sizes(t, elements, _, _).
```

The example gives `("__func__", "run", 4)`. Use the literal to get the
value. For example, `__PRETTY_FUNCTION__` can include the return type
and parameter list.

## Locate a field name

A query can highlight a field name or the expression that contains it.
For example, the following assignment writes one field.

```c
struct State { int value; };
void set(struct State *p) {
    p->value = 1;
}
```

The query below shows both positions. Join `field_accesses` and
`get_location` on the expression ID. Keep the ID in the result to
distinguish repeated uses of a macro argument.

```souffle
#include "lib/stdlib.dl"

.decl result(id:Id, name:symbol, file:symbol, line:number, col:number, access_line:number, access_col:number)
.output result

result(id, name, file, line, col, access_line, access_col) :-
    field_accesses(id, f, line, col, _, _, name, 0), files(f, file),
    get_location(id, file, access_line, _, access_col, _).
```

On line 3, `value` starts at column 8. The access `p->value` starts at
column 5. The final `0` selects names written in the source. Replace
`0` with `_` to include names supplied by a macro definition. For these
names, the range covers the macro invocation. For example, if
`#define GET(p) ((p)->value)` supplies the name, both ranges in
`GET(p)` cover the invocation. If `#define READ(p, f) ((p)->f)`
takes the name as an argument, `field_accesses` points to `value` in
`READ(p, value)`. The access spans the invocation because the macro
definition supplies the operator.

Use `member_refs(id, field_id, _)` to find the field declaration. A
field declared outside the project can have a name and a position in
`field_accesses` even when `fields` has no row for its declaration.

## Find a call inside a macro argument

Suppose a macro checks two calls on different lines.

```c
#define CHECK(x) sink(x)
CHECK(check(a) ||
      check(b));
```

Use `get_location` to highlight each call to `check`. Use
`get_expansion_location` to highlight the full `CHECK` invocation.
The macro definition supplies the call to `sink`, so both helpers
return the range of `CHECK` for that call. Both ranges include the
last character.

The following query shows both positions for each call. The helpers
return both line numbers before the two columns.

```souffle
#include "lib/stdlib.dl"

.decl result(call_id:Id, name:symbol, file:symbol, line:number, col:number, outer_line:number, outer_col:number)
.output result

result(call_id, name, file, line, col, outer_line, outer_col) :-
    calls(call_id, _, target, _), functions(target, name, _, _),
    get_location(call_id, file, line, _, col, _),
    get_expansion_location(call_id, file, outer_line, _, outer_col, _).
```

The schema relation `written_locations` supplies the range for
`get_location`. The relation `locations` supplies the range for
`get_expansion_location`. Both relations use a file ID and put each
column immediately after the corresponding line.

Use `macro_arg_locations` alone to select only expressions with a
written argument range. Keep the expression ID when counting calls.
If a macro uses its argument twice, both calls can point to the same
source text.

## Find the macros that affect a C call

A macro can supply a comma between arguments. The comma has no
expression of its own. In this example, the first call uses a comma
from `SEP`. The author wrote the comma in the second call.

```c
#define SEP ,
#define EMPTY
#define CALL f(1, 2)
int f(int, int);
int g(void) { return f(1 SEP 2) + f(1 EMPTY, 2) + CALL; }
```

Join `macro_dependencies` to `calls` on the call ID. The invocation ID
identifies one use of a macro. Keep both IDs if two calls or two uses
of a macro can have the same location.

```souffle
#include "schema/cpp.dl"

.decl result(line:number, col:number, name:symbol, kind:symbol)
.output result
result(line, col, name, kind) :-
    calls(call, _, _, "Function"),
    macro_dependencies(call, use, kind),
    macro_locations(call, use, _, line, col, _, _),
    macro_uses(use, name, _, "expansion").
```

The query finds three calls on line 5.

| Call | Macro | Kind | Meaning |
| --- | --- | --- | --- |
| `f(1 SEP 2)` | `SEP` | `Partial` | The expansion supplies the comma. Neither argument uses the comma. |
| `f(1 EMPTY, 2)` | `EMPTY` | `Invocation` | The invocation lies inside the call. It supplies no parser token. |
| `CALL` | `CALL` | `Full` | The expansion supplies the entire call. |

Use `macro_generated_by` to find the macro that supplies the main
token of an operation. For a call, the main token is the closing
parenthesis. In the example, only the third call has that link.
Use `macro_affected` to find all affected expressions. The return
statement and block also have rows in `macro_dependencies`.

For a named declaration, `macro_locations` includes the declaration
and its name. For example, with `#define T int`, the declaration
`T count;` has a range for `T count` and another for `count`. Join
`decl_names` on the declaration ID, file ID, start line and column,
and end line and column to select the name.
The flag `from_macro` tells you whether a macro supplied the name.
In this example, `T` supplies the type and `from_macro` is `0`.

The range in `locations` can include a declaration name or omit a type
operand. Use `macro_dependencies` to find which macros supply the type.
For example, this C23 declaration uses macros for the width of an
integer and the name of an array.

```c
#define WIDTH 17
#define NAME samples
_BitInt(WIDTH) NAME[4];
```

Join `type_uses` on `use_id` to `macro_dependencies` on `node_id`.
The integer and array types each have a `Partial` link to `WIDTH`.
The location of the integer type covers only `_BitInt`. The array type
includes `NAME` in its range, but only the declaration depends on `NAME`.

The position of an empty invocation determines whether it belongs to
a declaration. Consider two prototypes that use the same empty macro.

```c
#define API
API int prefix(void);
int suffix(void) API;
```

The declaration of `prefix` starts at `int`. The first `API` supplies no
token and lies outside that declaration. The second `API` lies between
the last token of `suffix` and its semicolon. Only `suffix` has an
`Invocation` row in `macro_dependencies`. Use `macro_uses` to find both
invocations, including a prefix that expands to nothing.

## Find the macro that supplies a field name

A macro can supply a pointer, a field name or both. In this example,
the two accesses use the same pointer and field. Only the first access
uses a macro for the field name.

```c
struct S { int v; };
#define P p
#define FIELD v
int f(struct S *p) { return P->FIELD; }
int g(struct S *p) { return P->v; }
```

Join `field_macro_tokens` to `field_accesses` on the expression ID.
Use the invocation ID to find the macro in `macro_uses`.

```souffle
#include "schema/cpp.dl"

.decl result(line:number, field:symbol, name:symbol)
.output result
result(line, field, name) :-
    field_macro_tokens(e, u),
    field_accesses(e, _, line, _, _, _, field, _),
    macro_uses(u, name, _, "expansion").
```

The query returns `(4, "v", "FIELD")`. For `P->FIELD`, `macro_locations`
has the whole expression for each invocation and the field name range
for `FIELD`. For `P->v`, the invocation of `P` has only the whole
expression. To find the field names in the second argument of `offsetof`,
join `offset_fields` on `site_id` to `macro_dependencies` on `node_id`.

## Return string literals

A C string can contain tabs and newlines. Use Soufflé's JSON file output
when a result includes the literal value. The default output uses a tab
between fields and a newline between rows.

```souffle
#include "schema/cpp.dl"

.decl result(id:Id, value:symbol)
.output result(IO=jsonfile)
result(id, value) :- exprs(id, "StringLiteral", _), const_values(id, value, _).
```

The CLI and server read each JSON tuple as one row. With `--format json`,
a newline is encoded as `\n` and a literal backslash followed by n as `\\n`.
The table view escapes control characters and backslashes to keep each
result on one line. For your own queries, use JSON output for any symbol
that may include a tab or newline. A plain `.output result` can silently
split one value across several fields or rows.

Schema 8 stores `const_values.facts` as a JSON array of rows. Each row
contains an expression ID, a string and a function ID. The other inputs
still use tab-separated fields. Rebuild older databases before running
queries. A regular expression that uses a dot to match any character can
stop at a newline. Use `contains()` for substring checks.

This column represents text. Invalid UTF-8 in a narrow string becomes the
Unicode replacement character. Non-ASCII code units in wide strings appear
as `?`. Use the source spelling when you need to inspect byte escapes.

## Find an enum constant

In the [enum fixture](../tests/cpp/extractor/enum_references/unit.c),
`val` and `other` both start at 123. Which constant did each initializer use?

```c
enum E { V = 123, ALIAS = V };
int val = V;
int other = ALIAS;
```

In schema 3, follow the initializer expression to the constant it names.
Joining on the value alone would match both constants for each variable.

```souffle
#include "schema/cpp.dl"

.decl result(variable:symbol, constant:symbol)
.output result

result(variable, constant) :-
    variables(var, variable, "Global", _, _),
    var_inits(var, expr, _),
    decl_refs_enum_const(expr, id, _),
    enum_constants(id, constant, _, _, _).
```

This returns `val → V` and `other → ALIAS`. The query matches a direct
reference. For an initializer such as `V + 1`, look for references among
the expression's children.

## Follow a nested initializer

Which array element receives `3` in the [nested initializer fixture](../tests/cpp/extractor/nested_initializers/unit.c)?

```c
struct Pair { int a, b; };
struct Outer { struct Pair obj, items[4]; int tail; };
struct Outer outer = { .obj.a = 1, 2, .items[2].b = 3, 4, 5, 6 };
```

Start at the initializer of `outer`. Each step's `init_id` becomes the next
step's `agg_id`. Follow the field `items`, the array index and the field `b`.

```souffle
#include "schema/cpp.dl"

.decl result(idx:number, value:symbol)
.output result

result(idx, value) :-
    variables(var, "outer", "Global", _, _),
    var_inits(var, root, _),
    field_inits(root, array, items, _, _),
    fields(items, "items", _, _, _, _, _),
    element_inits(array, pair, idx, _, _),
    field_inits(pair, expr, member, _, _),
    fields(member, "b", _, _, _, _, _),
    expr_text(expr, value, _).
```

The results are `(2, "3")` and `(3, "5")`. After `items[2].b`, the next
two values fill `items[3].a` and `items[3].b`. The final `6` goes into
`outer.tail`.

Relic gives each inner list an ID even when the source omits braces.
The location of that list starts at its first entry. Use the leaf
expression for the location and text of a specific value. For repeated
designators, the facts retain each written value, including earlier
ones that a later entry replaces.

## Compare compilations

Suppose a build compiles this file twice, with `-DFLAG=1` and `-DFLAG=0`.

```c
#if FLAG
int first;
#else
int second;
#endif
```

Since schema 2, each distinct combination of source path, working directory
and ordered arguments gets a compilation ID. Identical commands count once.
For a compilation database, `relic-db.json` lists each source path once.
Rebuild older databases to get the new facts.

Use `compilation_original_args` to see an argument such as `@flags.rsp`
and `compilation_args` to find the flags it supplied. Join by compilation
ID. Expanding one argument into several shifts the later indexes.
A command that lists the same flags directly has its own ID.

Use the same `unit` for the argument and the declaration site.

```souffle
#include "schema/cpp.dl"

.decl result(flag:symbol, name:symbol)
.output result

result(flag, name) :-
    compilations(unit, _, _, 1),
    compilation_args(unit, _, flag),
    match("-DFLAG=.*", flag),
    compilation_nodes(unit, decl),
    var_decls(decl, var, _),
    variables(var, name, "Global", _, _).
```

The two rows are `-DFLAG=1  first` and `-DFLAG=0  second`. The final `1`
in `compilations` selects commands that Clang processed successfully.

Function and variable IDs can refer to the same entity across files.
Use `compilation_nodes` with declaration IDs, statement IDs, expression
IDs or preprocessor event IDs to restrict a join. An unchanged declaration
can belong to multiple compilations. Relic stores consecutive IDs together
in `compilation_node_ranges` and expands them when a query uses
`compilation_nodes`.

The database stores arguments supplied by Clang tooling. Check them for
sensitive macro values and private paths before sharing a database.

### Precompiled headers

Suppose a build precompiles `common.h` once and uses `common.pch` to
compile `a.c` and `b.c`. To find the files that actually loaded the PCH,
join its compilation ID to the main source file.

```prolog
#include "schema/cpp.dl"

.decl result(source:symbol, binary_path:symbol, header:symbol, succeeded:number)
.output result

result(source, binary_path, header, succeeded) :-
    precompiled_headers(unit, artifact, header_id, "load"),
    compilations(unit, main, _, succeeded),
    files(main, source), files(artifact, binary_path), files(header_id, header).
```

A missing PCH gives no load row. If Clang loads it and then encounters
a syntax error in `b.c`, the row for `b.c` has `succeeded = 0`.

Use `"build"` to find recorded commands whose output exists and passes
Clang's validation for that input. Relic reads the existing PCH. Keep
the build artifacts available during extraction. Two compatible commands
can name the same output, so a build row cannot prove which command
created it. With `-save-temps`, the stored input can be a preprocessed
file such as `common.i`.

### Failed compilations

By default, Relic discards the source nodes from a failed compilation and
keeps the command, its directives and its diagnostics. If `-DFLAG=1` succeeds and
`-DFLAG=0` fails, the database still contains `first`. Relic continues
with the remaining commands.
Use `compilations(unit, file, directory, 0)` to find failures.

To see why each command failed, join its ID to `diagnostics`. This query
includes each message's position so you can sort the errors and notes
in the order Clang reported them. A bad flag can have no source position,
so the query uses the main file to identify the command.

```prolog
#include "schema/cpp.dl"

.decl result(unit:Id, main:symbol, position:number, severity:symbol, message:symbol)
.output result

result(unit, main, position, severity, message) :-
    compilations(unit, source, _, 0),
    files(source, main),
    diagnostics(unit, position, severity, message, _, _, _).
```

Clang can report an unsupported option and still extract the file.
To see messages from successful commands too, replace `0` with `_` in
`compilations`.

For messages that point to source code, join the file ID in `diagnostics`
to `files`. A missing include can point into a header. A file ID of 0
means the message has no file. The last two columns give the line and
column, both starting at 1. Check messages and compiler arguments for
private paths or values before sharing a database.

Use `directives` to find written `#warning`, `#error` and `#line` directives
even if a command suppresses warnings or skips a branch. Their locations
point to the physical file. For example, after `#line 42 "generated.c"`,
a warning on the next line can point to line 42 of `generated.c` in
`diagnostics`. Join `line_directives` to `directives` on the command ID
and index to see both the requested location and the original source.

To inspect incomplete code, add `--allow-partial` when you create the database.

```sh
./target/release/relic create-db --compile-commands . --lang cpp --project-root . -o db --allow-partial
```

This keeps any facts Clang produced before the failure. The command still
has `succeeded = 0`. Queries that omit the success check can include those
facts. The `allow_partial` field in `relic-db.json` records this choice.

With direct source files, a compilation failure returns a nonzero exit
status after Relic writes the database, unless you use `--allow-partial`.
With `--compile-commands` or `--build`, Relic warns about failed commands
and finishes the database in either mode.

## When the result looks wrong

- **No rows.** Check the exact input name, then inspect `calls` and
  `functions` in the [Workbench](../tools/workbench/). Step through the
  rule in Debug to see which condition first drops the row.
- **Too few rows.** Soufflé returns distinct rows. Add a location or an
  ID to distinguish sites that currently have the same output.
- **Extra rows.** Check that every table shares the intended ID with
  another condition. A name alone can match several functions.
