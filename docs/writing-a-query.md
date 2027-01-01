# Writing a query

Which functions call `emit`? The [example source](https://github.com/relicstack/relic-queries/blob/main/tests/cpp/get_callers/example.c)
contains two direct calls and an indirect call.

```c
void emit(int);
void send_pair(void) {
    emit(1); emit(2);
}
void retry(int i) {
    if (i) retry(i - 1);
}
void publish(void) {
    void (*callback)(int) = emit;
    callback(3);
}
void idle(void) {}
```

The call on line 10 names `callback`. Line 9 initializes this function
pointer with the address of `emit`. We want a query that finds this
call and distinguishes the two calls on line 3.

## Extract the example

If you created `example-db` in the [quickstart](../README.md#find-calls-to-a-function),
skip this step. Otherwise, save the code above as `example.c` beside
[`relic`](../README.md#install-the-launcher).

```sh
./relic create-db example.c --lang cpp --project-root . -o example-db
```

## Choose the facts

Open the [fact schema](../model/schema/cpp.dl). A relation is a table.
Each `.decl` lists its columns in order. These relations identify a call
and its enclosing function.

| Relation | Relevant columns |
| --- | --- |
| `calls(call_id, caller_id, callee_id, kind)` | The call expression and the function that contains it |
| `functions(func_id, name, kind, is_variadic)` | The name of a function identified by ID |

The image supplies [`lib/stdlib.dl`](https://github.com/relicstack/relic-queries/blob/main/lib/stdlib.dl).
Use two helpers from this file.
`call_get_target_name` resolves direct calls and known indirect targets.
`get_location` returns the file, start line, end line, start column and end
column for a node ID.

## Join the facts

Save the rule below as `who_calls.dl` beside `example.c`.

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

Read the rule from top to bottom for the call on line 10. Each repeated
variable joins two tables on the same value. Each `_` ignores one column.

| Condition | Value it supplies |
| --- | --- |
| `target_name` | The command line supplies `emit`. |
| `call_get_target_name` | One possible `call` is the expression `callback(3)`. |
| `calls` | The same `call` gives us the ID of the enclosing function. |
| `functions` | The name for that `caller_id` is `publish`. |
| `get_location` | The position of `call` is line 10, column 5. |

Joining the location on `caller_id` would give you the start of `publish` on line 8.
See [how IDs work](cpp/ids.md) for a second example.

## Run and check the result

```sh
./relic query who_calls.dl --db example-db --input target_name=emit
```

Expect three rows in any order.

```text
caller     line  column
send_pair  3     5
send_pair  3     14
publish    10    5
```

The two calls on line 3 have different columns. If you omit the column
from the output, Soufflé merges those rows. When you extend the example
to several files, include the file name as well. For scripts, append
`--format json` to the query command.

## Choose the allocator list

The [allocation example](https://github.com/relicstack/relic-queries/blob/main/tests/cpp/get_alloc_sites/sample.c)
uses `malloc`, `calloc`, `realloc` and a project function called `my_malloc`.
The query `get_alloc_sites.dl` reads allocator names from the input
relation `alloc_func`. It returns one row per argument of each matching
call.

Save [`sample.c`](https://raw.githubusercontent.com/relicstack/relic-queries/main/tests/cpp/get_alloc_sites/sample.c)
and [`get_alloc_sites.dl`](https://raw.githubusercontent.com/relicstack/relic-queries/main/queries/get_alloc_sites.dl)
beside `relic`. Run the query with the default allocator list.

```sh
./relic create-db sample.c --lang cpp --project-root . -o alloc-db
./relic query get_alloc_sites.dl --db alloc-db
```

The [bundled list](https://github.com/relicstack/relic-queries/blob/main/data/cpp/alloc_func.facts)
matches `malloc`, `calloc` and `realloc`. To replace the list for one run,
give one `--input` per name. Relic treats a file path as an allocator name.

```sh
./relic query get_alloc_sites.dl --db alloc-db \
  --input alloc_func=malloc --input alloc_func=my_malloc
```

Only `malloc` and `my_malloc` match this time. The result includes
`my_malloc(n)` on line 9. The rows for `calloc` and `realloc` disappear
because the two `--input` values replace the default list.

To match all four allocators, [add `my_malloc` to a copy of the default
list](build.md#use-a-local-query-library). Without `--input alloc_func=...`,
Relic reads `alloc_func.facts` from the database if present. Otherwise,
it reads `data/cpp/alloc_func.facts` from the selected library.

## Use the development schema

The image from `main` includes the [schema](../model/schema/cpp.dl)
for the remaining examples. Save the C source as `example.c` and the query
as `example.dl` beside `relic`. Unless the example gives other instructions,
run these commands for each new source file.

```sh
./relic create-db example.c --lang cpp --project-root . -o db
./relic query example.dl --db db
```

Use a fresh database for each source. The database schema must match
the engine's schema exactly.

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

```souffle
#include "lib/stdlib.dl"

.decl result(file:symbol, line:number, declared:symbol, resolved:symbol)
.output result
result(file, line, declared, resolved) :-
    var_decls(d, v, _), variables(v, "values", _, _, _),
    var_decl_types(d, t, original), types(original, declared), types(t, resolved),
    get_location(d, file, line, _, _, _).
```

On each line, the declared type and the resolved type are the same.
Line 1 gives `int[]` and line 2 gives `int[10]`.
If you add `extern int values[];` on line 3, the
declared type is `int[]`. The compiler already knows the length, so the
resolved type is `int[10]`.

Both columns use the underlying type for an alias. For example, a file
with only `typedef int Count; Count values;` gives `int` in both columns.

The compiler can also supply a length at the end of a C source file.
If the file contains only `int values[];`, the declared type is `int[]`
and the resolved type is `int[1]`.

## Find the alias in each C declaration

A macro can declare two variables with different names for the same
type. In this example, both variables have type `int`. Both declarations
have the same location at `DECLARE()`.

```c
typedef int Count;
typedef int Size;
#define DECLARE() Count x; Size y;
DECLARE()
```

Join the declaration ID in `var_decls` to `decl_type_uses`. The use ID
identifies one occurrence of the type. Follow `typedef_uses` from that
occurrence to the alias name.

```souffle
#include "schema/cpp.dl"

.decl result(variable:symbol, alias:symbol)
.output result
result(variable, alias) :-
    var_decls(d, v, _), variables(v, variable, _, _, _),
    decl_type_uses(d, u, 1), typedef_uses(u, a), typedefs(a, alias, _, _).
```

The two results are `("x", "Count")` and `("y", "Size")`. The final
argument `1` in `decl_type_uses` selects the whole written type.
If the macro declares `Count *x;`, the pointer is the whole type.
Use `decl_type_uses(d, u, 0)` to find the alias inside the pointer.
Parentheses can also have a separate use. In `Count (x);`, the
parentheses form the outer type. The use of `Count` has `is_root = 0`.
Use `type_use_child` to follow one part at a time. For a function
type, position `0` gives the return type and position `1` gives the
first parameter type.

A callback can use one parameter in the type of another. In
`void (*cb)(int n, int a[n]);`, join `decl_refs_var` to `variables`
on `var_id` to find the parameter `n` in the bound. Only `n` has a
reference. Neither parameter has a separate row in `var_decls` or
`param_decls`. Follow `type_use_child` from the function type of
`cb` to find both parameter types.

An attribute can change a function type. Clang can then omit the
written operand of `__typeof__` from the declaration. For example,
these declarations use the same function pointer type.

```c
typedef int Count;
#define NR __attribute__((noreturn))
__typeof__(void (*)(Count)) handler NR;
__typeof__(handler) other;
```

In `handler`, the operand is a type. Relic asks Clang to read the
expanded tokens again. Clang resolves parameter names before looking
up names in the enclosing scope. In `void (*)(Count Count)`, only
the first `Count` uses the alias. In `other`, the operand is an
expression. Relic can identify the original expression by the positions
of both parentheses. The use of `handler` adds no use of `Count`.

Clang retains the type of a type operand without its source position.
Relic checks that the same operator has that type somewhere in the
translation unit, before `typeof_unqual` removes qualifiers. Relic
compares canonical types, which ignore aliases. For variable array
bounds, Clang can create separate types for the same source. Relic
then checks C type compatibility. For an attributed function, Relic
also checks the pointer and array layers, return type, parameter types
and variadic flag against the declaration. These checks cannot identify
a particular spelling. The expanded tokens supply the spelling.

The separate parser skips type operands that contain `struct`, `union`,
`enum` or an opening brace. The parser can also fail to resolve a name.
For example, after `struct Limits { int count; } limits;`, an array
bound can use `sizeof(limits.count)`. If the parser cannot resolve
`count`, the declaration can still have rows in `decl_type_uses`
without a row in `typeof_types`. The same limit applies when the
type checks fail.

An expression can use another alias. For example, in `Count a[sizeof(Size)];`,
`Count` belongs to the array declaration. Use `expr_type_uses` to find
`Size` in `sizeof`. For `_Alignas(Size) Count a;`, use `attribute_type_uses`
to find `Size` in the alignment specifier.

## Find the function type at each declaration

In C17, a declaration can leave the parameters unspecified. A later
prototype can give their types. Add `--clang=-std=c17` to the
`./relic create-db` command for this example. In C23, `int f();` declares
a function with no parameters and conflicts with line 2.

```c
int f();
int f(int n);
int f();
```

Join `func_decl_types` on the declaration ID to find the complete type
that Clang resolved on each line. Use `func_prototypes` to see whether
each declaration has a written prototype, an inherited prototype or none.

```souffle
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
the parameter list on that ID. Each written parameter has a separate
declaration ID, `site`. Use `site` to read the type before and after
the conversion to a pointer.

```souffle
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

The row for `values` points to `read_count` on line 3. Use `get_location`
from `lib/stdlib.dl` for the whole declaration, which starts on line 2.
In `decl_names`, a name passed as a macro argument points to the argument.
If the macro supplies the name, the range covers its invocation and
`from_macro` is `1`.

For a field or an enumerator, join `decl_names` with
`member_decls(site, member)` on the declaration ID. Use `member` to find uses
of the same field or enumerator. Use `compilation_nodes(unit, site)`
to find the command that selected the name.

## Find the function that declares a local type

A function can declare a structure inside another structure. In `f`,
the declaration of `Inner` has no separate statement. Its field `n`
uses the local type alias `Count`.

```c
void f(void) {
    typedef int Count;
    struct Outer { struct Inner { Count n; } item; };
}
```

For a structure, `tag_decls` gives the name directly. For a type alias,
`typedef_decls` gives only the declaration ID and the alias ID. Join
`typedefs` on the alias ID to find the name. For both kinds of type,
join `type_decl_functions` on the declaration ID to find the function.

```souffle
#include "schema/cpp.dl"

.decl type_name(d:Id, name:symbol)
type_name(d, name) :- tag_decls(d, _, name, _).
type_name(d, name) :- typedef_decls(d, a), typedefs(a, name, _, _).

.decl result(name:symbol, scope:symbol, owner:symbol)
.output result
result(name, scope, owner) :-
    type_name(d, name),
    type_decl_scopes(d, scope),
    type_decl_functions(d, fn),
    functions(fn, owner, _, _).
```

All three declarations have `f` as their owner. The immediate scope
of `Outer` and `Count` is `"Function"`. The scope of `Inner` is
`"Record"` because `Outer` contains its declaration.

## Follow a predefined function name

The compiler supplies the function name as an array of characters.
In this example, the array contains `"run"` and a terminating zero.

```c
const char *run(void) { return __func__; }
```

The array has no written declaration in `var_decls`. Use `predefined_names`
to find the array. Each use of `__func__` in the same body has a separate
expression ID and shares the same array ID.

```souffle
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

The argument of `CHECK` contains two calls on different lines.
A query needs a separate location for each call to `check`.

```c
#define CHECK(x) sink(x)
int check(int);
void sink(int);
void run(int a, int b) {
    CHECK(check(a) ||
          check(b));
}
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

The two calls to `check` start at column 11 on lines 5 and 6.
Both have `outer_line = 5` and `outer_col = 5`. The call to `sink`
starts at line 5, column 5 with both helpers.

The schema relation `written_locations` supplies the range for
`get_location`. The relation `locations` supplies the range for
`get_expansion_location`. Both relations use a file ID and put each
column immediately after the corresponding line.

Join `macro_arg_locations` to `calls` on the expression ID to select
only calls with a written argument range. Keep the expression ID when
counting calls. If a macro uses its argument twice, both calls can
point to the same source text.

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

The query finds three calls on line 5. The column gives the start
of each call. For example, column 22 points to `f` in `f(1 SEP 2)`.

| `line` | `col` | `name` | `kind` | Meaning |
| --- | --- | --- | --- | --- |
| 5 | 22 | `SEP` | `Partial` | The expansion supplies the comma. Neither argument uses the comma. |
| 5 | 35 | `EMPTY` | `Invocation` | In `f(1 EMPTY, 2)` the macro supplies no token to the parser. |
| 5 | 51 | `CALL` | `Full` | The expansion supplies the entire call. |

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
integer and the name of an array. Add `--clang=-std=c23` to the
`./relic create-db` command for this example.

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

A C string can contain tabs and newlines. For example, the first string
below ends in a newline. The second ends in a backslash and the letter `n`.

```c
const char *line = "a\tb\n";
const char *text = "a\tb\\n";
```

Use Soufflé's JSON file output to keep each literal in one cell.
The default output uses a tab between fields and a newline between rows.

```souffle
#include "schema/cpp.dl"

.decl result(id:Id, value:symbol)
.output result(IO=jsonfile)
result(id, value) :- exprs(id, "StringLiteral", _), const_values(id, value, _).
```

The CLI and server read each JSON tuple as one row. Add `--format json`
to `./relic query`. The two rows have the values `"a\tb\n"` and `"a\tb\\n"`.
JSON represents a newline as `\n` and a backslash followed by `n` as `\\n`.
The table view escapes control characters and backslashes to keep each
result on one line. For your own queries, use JSON output for any symbol
that may include a tab or newline. A plain `.output result` can silently
split one value across several fields or rows.

Relic stores `const_values.facts` as a JSON array of rows. Each row
contains an expression ID, a string and a function ID. The other fact
files use tab-separated fields. A dot in a regular expression can
stop at a newline. Use `contains` for substring checks.

The `value` column represents text. Relic replaces invalid UTF-8 in a
narrow string with the Unicode replacement character. Non-ASCII code
units in wide strings appear as `?`. Read the source to check byte escapes.

## Find an enum constant

In the [enum fixture](../tests/cpp/extractor/enum_references/unit.c),
`val` and `other` both start at 123. Which constant did each initializer use?

```c
enum E { V = 123, ALIAS = V };
int val = V;
int other = ALIAS;
```

Follow the initializer expression to the constant it names.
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

The [nested initializer example](../tests/cpp/extractor/nested_initializers/unit.c)
mixes named fields and values without field names. Which elements of
`items` receive a value for the field `b`?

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
The location of that list starts at its first entry. Use `expr` from
the last `field_inits` join for the location and text of the value.
For repeated designators, the facts retain each written value,
including earlier ones that a later entry replaces.

## Compare compilations

Suppose a build compiles the same file with `-DFLAG=1` and `-DFLAG=0`.
To find out which command selects each declaration, save this source
as `example.c` in the directory that contains `relic`.

```c
#if FLAG
int first;
#else
int second;
#endif
```

Run the following commands in that directory. Python 3 writes both
commands to `compile_commands.json`. Relic extracts both compilations
into a single database.

```sh
python3 - > compile_commands.json <<'PY'
import json
from pathlib import Path

print(json.dumps([
    {"directory": str(Path.cwd()), "file": "example.c",
     "arguments": ["clang", f"-DFLAG={flag}", "-c", "example.c"]}
    for flag in (1, 0)
]))
PY
./relic create-db --compile-commands . --lang cpp --project-root . -o db
```

Each distinct combination of source path, working directory and ordered
arguments gets a compilation ID. Identical commands count once.
In this example, `relic-db.json` lists `example.c` once and
`compilations` has two rows.

Use `compilation_original_args` to see an argument such as `@flags.rsp`
and `compilation_args` to find the flags it supplied. Join by compilation
ID. Expanding one argument into several shifts the later indexes.
A command that lists the same flags directly has its own ID.

Save this query as `example.dl`. Use the same compilation ID, `unit`,
for the argument and the declaration.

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

Run `./relic query example.dl --db db`. The two rows are
`-DFLAG=1  first` and `-DFLAG=0  second`. The final `1`
in `compilations` selects commands that Clang processed successfully.

Function and variable IDs can refer to the same entity across files.
Use `compilation_nodes` with declaration IDs, statement IDs, expression
IDs or preprocessor event IDs to restrict a join. An unchanged declaration
can belong to multiple compilations. Relic stores consecutive IDs together
in `compilation_node_ranges` and expands them when a query uses
`compilation_nodes`.

Clang can remove a compiler wrapper before Relic records the arguments.
If Relic cannot interpret the wrapper options, it omits the argument
rows and marks the command as failed. Check recorded arguments for
sensitive macro values and private paths before sharing a database.

### Precompiled headers

Suppose a build precompiles `common.h` once and uses `common.pch` to
compile `a.c` and `b.c`. Relic can identify the source files that
loaded the precompiled header (PCH).

[Build `common.pch`](build.md#build-a-precompiled-header) with the same
Clang build that Relic uses. In `compile_commands.json`, use
`-include-pch common.pch` for `a.c` and `b.c`.

Join the compilation ID in `precompiled_headers` to `compilations`
to find the main source file for each load.

```souffle
#include "schema/cpp.dl"

.decl result(source:symbol, binary_path:symbol, header:symbol, succeeded:number)
.output result

result(source, binary_path, header, succeeded) :-
    precompiled_headers(unit, artifact, header_id, "load"),
    compilations(unit, main, _, succeeded),
    files(main, source), files(artifact, binary_path), files(header_id, header).
```

If both files load `common.pch`, the query returns a row for each file.
A missing or incompatible PCH gives no load row. Check `diagnostics`
for the reason. If Clang loads the PCH and then finds a syntax error
in `b.c`, the row for `b.c` has `succeeded = 0`.

Use `"build"` to find recorded commands whose output exists and passes
Clang's validation for that input. Relic reads the existing PCH.
Two compatible commands can name the same output, so a build row
cannot prove which command created it. With `-save-temps`, the stored
input can be a preprocessed file such as `common.i`.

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

```souffle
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

To inspect incomplete code, add `--allow-partial` when you create the
database. Run the command in the project directory that contains
`compile_commands.json`.
The source and build paths in that file must be available inside Docker.

```sh
./relic create-db --compile-commands . \
  --lang cpp --project-root . -o partial-db --allow-partial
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
  rule in **Debug** to find the first condition that excludes the row.
- **Too few rows.** Soufflé returns distinct rows. Add a location or an
  ID to distinguish sites that currently have the same output.
- **Extra rows.** Check that every table shares the intended ID with
  another condition. A name alone can match several functions.
