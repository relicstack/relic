# Contributing to Relic

Everyone can report bugs, suggest features and share query results. The
engine accepts pull requests only from contributors on the maintainers'
approved list. If you want to contribute engine code, open an issue first
and wait for a maintainer to confirm approval before opening a pull request.

The [query library](https://github.com/relicstack/relic-queries) welcomes
pull requests from everyone. Submit query rules, shared Datalog helpers
and policy data there. See the [query contribution guide](https://github.com/relicstack/relic-queries/blob/main/CONTRIBUTING.md).

## Report a problem

Include the Relic version, build environment, commands, a minimal code example
and the expected and actual output. Remove private code and data before
posting. For a vulnerability in Relic, use [private reporting](SECURITY.md).

## Prepare an engine pull request

For approved contributors, start from the [build instructions](README.md).
Keep each change focused on one issue. Add a regression case for a behavior
change, then run these checks from the engine directory.

```sh
cargo fmt --all -- --check
clang-format-22 --dry-run --Werror languages/cpp/extractor/src/*.cpp languages/cpp/extractor/src/*.h
cargo clippy --all-targets
cargo test --all
./scripts/test.sh
```

For extractor and schema changes, add examples under `tests/cpp/extractor/`
or `tests/cpp/schema/` and check the raw facts in `scripts/check_facts.py`.
After `make build`, run `python3 scripts/check_facts.py` independently of
the query library. Keep query examples and expected results in the
[query repository](https://github.com/relicstack/relic-queries/tree/main/tests/cpp).
Run `python3 scripts/check_queries.py get_callers` to check a single query.
The full script runs both suites before the shared smoke tests.

Describe the failure, the resulting behavior and the checks that exercise
it. If a change affects a fact relation, update its schema comment and link
the corresponding query library changes.
