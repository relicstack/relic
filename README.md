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

Use Bash, curl and a local Docker installation that can run
`linux/amd64` containers. The native tools run on Linux.

### Install the launcher

Download the [`relic` script](scripts/relic) and the published
image from `main`. The image includes the engine, schema and query library.
For a release, use the instructions at the matching Git tag.

```sh
mkdir -p "$HOME/.local/bin"
curl -fsSL https://raw.githubusercontent.com/relicstack/relic/main/scripts/relic \
  -o "$HOME/.local/bin/relic"
chmod +x "$HOME/.local/bin/relic"
export PATH="$HOME/.local/bin:$PATH"
docker pull --platform linux/amd64 ghcr.io/relicstack/relic:main
```

### Find calls to a function

To find calls to `emit`, run these commands in the directory that contains
[`example.c`](https://raw.githubusercontent.com/relicstack/relic-queries/main/tests/cpp/get_callers/example.c).
For your own code, replace `example.c` with your file name and `emit` with
the function name. The Docker image includes `get_callers.dl`.

```sh
relic create-db example.c --lang cpp --project-root . -o example-db
relic query /relic/queries/queries/get_callers.dl --db example-db --input target_name=emit
```

In the example, `send_pair` calls `emit` twice on line 3. On line 10,
`publish` calls `emit` through the function pointer `callback`. Look for
these three rows in any order. The `file` column shows the full path to
`example.c`.

```text
caller     file           beg_line  end_line  beg_col
send_pair  .../example.c  3         3         5
send_pair  .../example.c  3         3         14
publish    .../example.c  10        10        5
```

Reuse `example-db` for [your own query](docs/writing-a-query.md).
Add `--format json` to a query command for machine-readable results.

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
