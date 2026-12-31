<p align="center">
  <img src="docs/logo.png" alt="relic" width="300">
</p>

# Relic

> [!WARNING]
> **Relic is an early preview for C.** The CLI, fact schema
> and query results can change. See the [known limitations](docs/limitations.md).

Relic is an open-source code analysis engine. It uses your project's
build settings to analyze source code. It stores facts about functions,
calls and types in a database. You can run
[Soufflé](https://souffle-lang.github.io/) Datalog queries against the database.

CodeQL inspired Relic. Our long-term goal is to surpass its analysis
coverage. See the [TPM example](docs/example.md) or try the
[Relic Playground](https://relicstack.github.io/relic-playground/)
to edit, run and debug queries on sample code.

## Quickstart with Docker

### Install the launcher

Pull the image and save the [Relic script](scripts/relic) in your project directory.

```sh
docker pull --platform linux/amd64 ghcr.io/relicstack/relic:main
curl -fsSLO https://raw.githubusercontent.com/relicstack/relic/main/scripts/relic
chmod +x relic
```

### Find calls to a function

Save [`example.c`](https://raw.githubusercontent.com/relicstack/relic-queries/main/tests/cpp/get_callers/example.c)
and [`get_callers.dl`](https://raw.githubusercontent.com/relicstack/relic-queries/main/queries/get_callers.dl)
beside the script. Run these commands to find calls to `emit`.

```sh
./relic create-db example.c --lang cpp --project-root . -o example-db
./relic query get_callers.dl --db example-db --input target_name=emit
```

Expect three rows in any order. The `file` column shows the full path
to `example.c`, shortened here for readability.

```text
caller     file           beg_line  end_line  beg_col
send_pair  .../example.c  3         3         5
send_pair  .../example.c  3         3         14
publish    .../example.c  10        10        5
```

`send_pair` calls `emit` twice on line 3. The `beg_col` values show where
each call starts, at columns 5 and 14. On line 10, `publish` calls
`callback(3)`. Relic finds this call because `callback` points to `emit`.

For your own code, replace `example.c` with your file name and `emit`
with the function name. Reuse `example-db` for
[your own query](docs/writing-a-query.md). Add `--format json` to the
query command for machine-readable results.

### Update a database

After you edit `example.c`, repeat the same `create-db` command.
Relic checks the source, headers and compiler options. It reports how
many commands it reused and how many it extracted again.

For a project with `build/compile_commands.json`, run this command
from the project root. This gives Docker access to the source files
and the build directory. Repeat the command after each change.

```sh
./relic create-db --compile-commands build --lang cpp --project-root . -o db
```

If `compile_commands.json` is in the project root, use `--compile-commands .`.
Only the commands in the current file contribute facts. Add `--rebuild`
to extract all commands again. See [database updates](docs/writing-a-query.md#update-a-database)
for build tracing, disk space and recovery.

## Explore and contribute

- [Browse included queries](https://github.com/relicstack/relic-queries/blob/main/CATALOG.md).
- [Write a query](docs/writing-a-query.md) using the [fact schema](model/schema/cpp.dl).
- Look up [IDs](docs/cpp/ids.md), [statements](docs/cpp/stmt-kinds.md)
  and [expressions](docs/cpp/expr-kinds.md) when reading the database.
- Open the [Workbench](tools/workbench/) to inspect syntax trees, browse facts,
  and step through a rule.
- [Build and test Relic](docs/build.md) with Docker or on Linux.
- See the [contribution guide](CONTRIBUTING.md) and
  [security reporting instructions](SECURITY.md).
