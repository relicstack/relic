# Contributing to Relic

We are not accepting pull requests for the Relic engine at this time.
This may change in the future. Bug reports, feature requests and feedback
on query results are welcome.

The [query library](https://github.com/relicstack/relic-queries) welcomes
pull requests from everyone. Submit query rules, shared Datalog helpers
and policy data there. See the [query contribution guide](https://github.com/relicstack/relic-queries/blob/main/CONTRIBUTING.md).

## Report a problem

Include the Relic version, build environment, commands, a minimal code example
and the expected and actual output. Remove private code and data before
posting. For a vulnerability in Relic, use [private reporting](SECURITY.md).

## Run the engine tests locally

If you built the extractor before the move, run `make build` in the engine
directory. Let CMake create a new build directory. The old cache contains
absolute paths. If a custom `relic.toml` uses the old path, point
`languages.cpp.extractor` to `languages/cpp/extractors/clang/build/relic-cpp-extractor`
under the engine directory. Use an absolute path or a path relative to
`relic.toml`.

To reproduce a problem, run these checks from the engine directory with
the query library checked out under `queries/`.

```sh
cargo fmt --all -- --check
clang-format-22 --dry-run --Werror languages/cpp/extractors/clang/src/*.cpp languages/cpp/extractors/clang/src/*.h
cargo clippy --all-targets
cargo test --all
./scripts/test.sh
```

After `make build`, run `python3 tests/check_facts.py` to check the raw
extractor facts or `python3 tests/check_queries.py get_callers` to check
one query against its [expected results](https://github.com/relicstack/relic-queries/tree/main/tests/cpp).
