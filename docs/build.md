# Build and test Relic

## Prerequisites

To run Relic with the published image, follow the
[Docker quickstart](../README.md#quickstart-with-docker).
To build from source, install Git, Bash and Make on your computer.

### Docker

Install Docker locally. The image includes the build tools and Soufflé.

### Native Linux

On Linux, for example Ubuntu 22.04, install these tools to build Relic.

- A C++17 compiler and CMake 3.20 or later.
- [Clang and LLVM 22](https://apt.llvm.org/) with their development files
  (`clang-22`, `libclang-22-dev` and `llvm-22-dev`). For Ubuntu 22.04,
  select the Jammy packages.
- Rust 1.101.0 with Cargo. You can use [rustup](https://rustup.rs/).

Install [Soufflé 2.4](https://souffle-lang.github.io/install) to run
queries or tests with the native engine. Install Bear if you use
`create-db --build`.

### Tests and formatting

- Install Python 3 on your computer for both native and Docker tests.
- For the full test suite, install both Docker and the native tools.
- For formatting checks and Clippy, install `clang-format-22` and the
  Rust components `rustfmt` and `clippy`.

## Clone the repository

Clone Relic once for both builds. Git checks out the matching query
library in `queries/` as a submodule.

```sh
git clone --recurse-submodules https://github.com/relicstack/relic.git
cd relic
```

Run the remaining commands from the `relic` directory. If you pull changes
into an existing clone, run `git submodule update --init --recursive` to
update `queries/` before you rebuild.

If you plan to run `make test` or `make test-native`, go directly to
[Run the tests](#run-the-tests).
Both commands include the builds they need.

## Build the Docker image

Build the local image and use the launcher to show its help.

```sh
make docker
RELIC_IMAGE=relic:latest ./scripts/relic --help
```

Set `RELIC_IMAGE=relic:latest` each time you want to use the local image.
By default, the launcher uses the published image from `main`.

## Build the native engine

Build the extractor and the command-line interface (CLI), then show
the CLI help.

```sh
make build
./target/release/relic --help
```

## Run the tests

Before you run native tests, you can use `./scripts/souffle.sh --version`
to check which version of Soufflé Relic finds.

The engine tests check compilation records, extractor facts, query
results, the command-line interface and the query server.

| Command | What it checks |
| --- | --- |
| `make test-image` | Runs the engine tests in an existing `relic:latest` image and tests the launcher on the host. |
| `make test-native` | Builds the native engine and runs the Rust and engine tests without Docker. |
| `make test` | Builds the native engine and the Docker image. Runs both sets of tests. |

Use `make test-image IMAGE=name:tag` to check another local image.

After a native build, run `python3 tests/check_queries.py get_callers`
to compare one query with its [expected results](https://github.com/relicstack/relic-queries/tree/main/tests/cpp/get_callers).
Omit `get_callers` to check all queries. Run `python3 tests/check_facts.py`
to check the extractor facts.

## Check formatting and run Clippy

Run these checks separately from `make test` to find formatting errors
and Rust warnings.

```sh
cargo fmt --all -- --check
clang-format-22 --dry-run --Werror languages/cpp/extractors/clang/src/*.cpp languages/cpp/extractors/clang/src/*.h
cargo clippy --all-targets --locked
```
