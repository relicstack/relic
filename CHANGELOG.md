# Changelog

## Unreleased

The development engine uses schema 31. After a schema change, rebuild
the database with `relic create-db`. Use the same engine for extraction
and queries.

- The [Docker launcher](README.md#quickstart-with-docker) runs the published
  image from `main`. Use `--query-library` to select local Datalog helpers
  and policy data.
- [`make test`](docs/build.md#run-the-tests) builds and tests the native
  engine and the Docker image. It also checks the launcher.
- Schema 31 links a [C declaration](docs/writing-a-query.md#find-the-alias-in-each-c-declaration)
  to its written type in `decl_type_uses`. Use `type_use_child` to follow
  nested types and callback parameters. Use `expr_type_uses` for a cast
  or a type operand and `attribute_type_uses` for an attribute argument.
- Schema 30 records [macro dependencies in C](docs/writing-a-query.md#find-the-macros-that-affect-a-c-call).
  Use `macro_dependencies` to distinguish full and partial expansions
  from invocations with no parser token. Use `field_macro_tokens` for
  macros that supply field names. Use `macro_locations` to find the
  affected source ranges.
- Schema 29 links each [function declaration](docs/writing-a-query.md#find-the-function-type-at-each-declaration)
  to its complete type in `func_decl_types`. Use `func_variadic_types` to
  find function and callback types that accept additional arguments.
- Schema 28 links inferred variable types to their placeholders. It records
  implicit function declarations, block literals and scalable vector shapes.
  Calls and returns inside a block literal now belong to that block.
- Relic uses include paths set by `env` in a compilation command. It
  restores the previous search paths before the next command. It omits
  values of unrelated environment assignments from the argument facts.
- Schema 27 records the order in which the preprocessor reads project
  headers. Use `header_entries` to distinguish repeated reads from
  directives that the compiler skips.
- Schema 26 records which structure and union definitions meet the
  compiler rules for plain old data and standard layout.
- Schema 25 records the size, alignment and fields of each record definition.
  Join `record_layouts` and `record_fields` on the declaration ID to select
  one layout when build options change the same type.
  Relic skips field measurements when a C++ template still needs a
  type or value. This lets extraction continue to the next definition.
- Schema 24 links a GNU statement expression to the expression that
  supplies its value. Use `stmt_expr_values` to follow the result.
- Relic keeps unnamed bit-fields in the record layout. It follows
  accesses through anonymous members even when the member type has a name.
- Schema 23 records the language that Clang selected for each command.
  Use `compilation_languages` when compiler options override the file extension.
- Schema 22 separates the form of a tag declaration from its scope.
  Use `tag_decl_forms` to find standalone and embedded declarations.
- Schema 21 links each function declaration to its return type alias
  in `return_aliases`. Use the alias ID to distinguish names in different scopes.
- Schema 20 records the alias in each parameter declaration in
  `param_decl_aliases`. A prototype and a definition can use different names.
- Schema 19 records the calculation types in `compound_types` for
  assignments such as `x += 2`. The stored value can have a narrower type.
- Schema 18 records ordinary value conversions and reads in updates
  in `value_reads`. The operation ID identifies the cause of each read.
- Schema 17 links each written type to its expression in `expr_type_uses`.
  Use this link to distinguish aliases in two casts at the same macro call.
- Schema 16 records the order of field names and array indexes in
  `offset_steps`. Use `get_location` to find the name in an argument to
  `offsetof`.
- Schema 15 records [parameter and return types at each declaration](docs/writing-a-query.md#compare-a-prototype-with-its-definition)
  and the source range of each declared name. Queries can also find the
  function that contains a local type and follow uses of predefined
  names such as `__func__`.
- Schema 14 records the [type of each variable declaration](docs/writing-a-query.md#find-the-type-of-a-variable-declaration)
  in `var_decl_types`.
- Schema 13 records [field names and their source ranges](docs/writing-a-query.md#locate-a-field-name)
  in `field_accesses`. Use `get_location` for the whole access.
- Schema 12 keeps [expression ranges inside macro arguments](docs/writing-a-query.md#find-a-call-inside-a-macro-argument).
  The query library uses `get_location` to highlight the expression.
  Use `get_expansion_location` to highlight the full invocation.
- Schema 11 links [precompiled headers](docs/writing-a-query.md#precompiled-headers)
  to compatible build commands and the source files that loaded them.
- Schema 10 records the kind and enclosing function of each control-flow
  node in `cfg_nodes`. When Clang splits a statement such as `int x, y;`,
  `cfg_decls` links each step to the statement and the individual declaration.
- Schema 9 records the named fields in the second argument of `offsetof`
  in `offset_fields`. A pointer cast in an array subscript can now keep
  the link to the base variable in `subscript_refs`.
- Schema 8 stores `const_values.facts` as JSON. Queries can return
  [string literals](docs/writing-a-query.md#return-string-literals)
  that contain tabs and newlines in one cell.
- Schema 7 records the extractor build, project root, compilation times
  and physical line counts. Queries can distinguish generated nodes,
  follow expressions to their owners, and inspect tag declarations,
  type scopes, alias forms, C linker symbols and attribute labels.
- Schema 6 keeps compiler arguments before and after response file
  expansion. Queries can follow includes to files and parent folders,
  locate tokens in macro expansions, and check type qualifiers and
  declaration specifiers. New facts identify the types measured by
  `sizeof` and `_Alignof` and the alternative selected by `_Generic`.
- Schema 5 records array bounds, parameter and declaration sites, function
  typedefs and shared values in GNU conditionals. Queries can follow macro
  invocations, read `#error`, `#warning` and `#line`, and inspect resolved
  arguments of common C attributes.
- Schema 4 adds [compilation diagnostics](docs/writing-a-query.md#failed-compilations),
  macro expansion parents, typedef chains, `typeof` operands, function
  prototypes and layout information for vectors and complex numbers.
- Relic records return types for builtins with fixed signatures and
  for referenced functions declared in headers outside the project.
- Source spans include the final byte of a token or comment.
- Follow [nested C initializers](docs/writing-a-query.md#follow-a-nested-initializer)
  through `field_inits` and `element_inits`. In `.obj.a = 1`, the row for
  `obj` now points to an inner list whose row for `a` points to `1`.
- Schema 3 links uses of enum constants to their declarations in
  [`decl_refs_enum_const`](docs/writing-a-query.md#find-an-enum-constant).
- Relic extracts each distinct compile command for a source file. Schema 2 adds
  [compilation facts](docs/writing-a-query.md#compare-compilations) for command
  arguments, working directories, extraction status and node membership.
- Relic discards source nodes from failed compilations by default. It keeps
  each command's status, diagnostics and all successful results.
  Use [`create-db --allow-partial`](docs/writing-a-query.md#failed-compilations)
  to inspect incomplete results.
- In `preproc_conds`, a reported `#else` now has `taken = 0` when an earlier
  branch in the same block was selected.

## 0.1.0

First public preview for C on Linux. Use the [Docker quickstart](https://github.com/relicstack/relic/blob/v0.1.0/README.md#quickstart-with-docker)
or build with LLVM/Clang 22, Rust, and Soufflé.

- Build a database from C files, a compilation database, or a build recorded
  by Bear. Set `--project-root` to limit extraction to project declarations.
- Trace the [TPM simulator build](https://github.com/relicstack/relic/blob/v0.1.0/docs/example.md)
  and follow a call from the simulator entry point to its definition
  in the TPM library.
- Run the [included queries](https://github.com/relicstack/relic-queries/tree/v0.1.0)
  against schema version 1. Inspect results as tables or JSON, or use the
  JSON-RPC query server.
- Explore the syntax tree, inspect facts, and step through Datalog rules
  with breakpoints in the [Workbench](https://github.com/relicstack/relic/tree/v0.1.0/tools/workbench).

The CLI and schema can change between previews. Check the
[known limitations](https://github.com/relicstack/relic/blob/v0.1.0/docs/limitations.md) before interpreting results.
