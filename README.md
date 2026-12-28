<p align="center">
  <img src="docs/logo.png" alt="relic" width="300">
</p>

# Relic

> [!WARNING]
> **Relic 0.1 is an early preview for C on Linux.** The CLI, fact schema
> and query results can change. See the [known limitations](docs/limitations.md).

Relic is an open-source code analysis engine for C. It uses Clang to turn a
build into a database of functions, calls, types and other facts. You can
run [Soufflé](https://souffle-lang.github.io/) Datalog queries against the
database.

CodeQL inspired Relic. Our long-term goal is to match its analysis coverage
and eventually surpass it. Relic is not a toy, see [the TPM simulator example](docs/example.md).

## Quickstart with Docker

Start in the engine checkout. The build uses a local copy of
[relic-queries](https://github.com/relicstack/relic-queries) in `queries/`
when present. Otherwise it fetches the matching release tag.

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

- Browse the [34 included queries](https://github.com/relicstack/relic-queries#query-catalog).
- [Write a query](docs/writing-a-query.md) using the [fact schema](model/schema/cpp.dl).
- Look up [IDs](docs/cpp/ids.md), [statements](docs/cpp/stmt-kinds.md)
  and [expressions](docs/cpp/expr-kinds.md) when reading the database.
- Open the [Workbench](tools/workbench/) to inspect syntax trees, browse facts,
  and step through a rule.
- Run `./scripts/test.sh` with Python 3 to check extracted facts, compare
  query results with the library's examples, and exercise the CLI and server.
- See the [roadmap](docs/roadmap.md), [contribution guide](CONTRIBUTING.md),
  and [security reporting instructions](SECURITY.md).
