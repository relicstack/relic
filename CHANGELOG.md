# Changelog

## Unreleased

- Schema 4 links each `typeof` use to its expression or type operand.
  Rebuild existing databases to query the new facts.
- Source spans include the final byte of a token or comment.
- Follow [nested C initializers](docs/writing-a-query.md#follow-a-nested-initializer)
  through `field_inits` and `element_inits`. In `.obj.a = 1`, the row for
  `obj` now points to an inner list whose row for `a` points to `1`.
- Link enum constant uses to their declarations. Rebuild existing databases
  to use [`decl_refs_enum_const`](docs/writing-a-query.md#find-an-enum-constant)
  in schema 3.
- Extract each distinct compile command for a source file. Schema 2 adds
  [compilation facts](docs/writing-a-query.md#compare-compilations) for command
  arguments, working directories, extraction status and node membership.
  Rebuild existing databases to query these facts.
- Discard facts from failed compilations by default. Keep each command's
  status and all successful results. Use [`create-db --allow-partial`](docs/writing-a-query.md#failed-compilations)
  to inspect incomplete results.
- Fix `preproc_conds` so a reported `#else` has `taken = 0` when an earlier
  branch in the same block was selected.

## 0.1.0

First public preview for C on Linux. Use the [Docker quickstart](README.md#quickstart-with-docker)
or build with LLVM/Clang 22, Rust, and Soufflé.

- Build a database from C files, a compilation database, or a build recorded
  by Bear. Set `--project-root` to limit extraction to project declarations.
- Trace the [TPM simulator build](docs/example.md) and follow a call from the
  simulator entry point to its definition in the TPM library.
- Run the [included queries](https://github.com/relicstack/relic-queries/tree/v0.1.0)
  against schema version 1. Inspect results as tables or JSON, or use the
  JSON-RPC query server.
- Explore the syntax tree, inspect facts, and step through Datalog rules
  with breakpoints in the [Workbench](tools/workbench/).

The CLI and schema can change between previews. Check the
[known limitations](docs/limitations.md) before interpreting results.
