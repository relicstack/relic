<p align="center">
  <img src="docs/logo.png" alt="relic" width="300">
</p>

# Relic

> [!WARNING]
> **Relic 0.1 is an early preview for C on Linux.** The CLI, fact schema
> and query results can change. See the [known limitations](docs/limitations.md).

Relic is an open-source code analysis engine. It uses your project's
build settings to analyze source code. It stores facts about functions,
calls and types in a database. You can run
[Soufflé](https://souffle-lang.github.io/) Datalog queries against the database.

CodeQL inspired Relic. Our long-term goal is to match its analysis coverage
and eventually surpass it. Relic is not a toy, see [the TPM example](docs/example.md) or try the [Relic Playground](https://relicstack.github.io/relic-playground/) to edit, run and debug queries on sample codes.

## Quickstart with Docker

Clone Relic with its [query library](https://github.com/relicstack/relic-queries).
The `queries/` submodule pins the revision tested with the engine.

```sh
git clone --recurse-submodules https://github.com/relicstack/relic.git
cd relic
```

In an existing checkout, run `git submodule update --init --recursive`
after pulling changes. Docker can also fetch the same query commit
when the submodule is absent.

```sh
make docker
image=relic:latest
```

The example below builds a database from [callgraph.c](tests/cpp/callgraph.c)
and lists the functions called by `mid`.

```sh
db=$(mktemp -d)
docker run --rm --user "$(id -u):$(id -g)" \
  -v "$PWD/tests/cpp:/src:ro" -v "$db:/db" "$image" \
  create-db /src/callgraph.c -o /db --lang cpp --project-root /src

docker run --rm --user "$(id -u):$(id -g)" -v "$db:/db:ro" "$image" \
  query queries/queries/get_callees.dl --db /db --input target_name=mid
```

In [callgraph.c](tests/cpp/callgraph.c#L10), `mid` stores `leaf` in a
function pointer and calls `fp(x)`. The query identifies the target and
the location of the indirect call.

```text
callee  file              beg_line  end_line  beg_col
leaf    /src/callgraph.c  12        12        5
```

Add `--format json` to the query command for machine-readable results.

## Explore and contribute

- [Browse included queries](https://github.com/relicstack/relic-queries/blob/main/CATALOG.md).
- [Write a query](docs/writing-a-query.md) using the [fact schema](model/schema/cpp.dl).
- Look up [IDs](docs/cpp/ids.md), [statements](docs/cpp/stmt-kinds.md)
  and [expressions](docs/cpp/expr-kinds.md) when reading the database.
- Open the [Workbench](tools/workbench/) to inspect syntax trees, browse facts,
  and step through a rule.
- See the [contribution guide](CONTRIBUTING.md) and
  [security reporting instructions](SECURITY.md).
