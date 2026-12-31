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
queries or tests with the native engine.

For `create-db --build`, install Bear to record compiler commands.
The Docker image and CI use Bear 3.0.18. On Ubuntu 22.04, run
`sudo apt-get install bear=3.0.18-1` to install the same package.
On Ubuntu 24.04, the tested package is `bear=3.1.3-1build4` (Bear 3.1.3).
Run `bear --version` to check the version on your `PATH`.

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

## Run the launcher from a project

The launcher shares the current directory with Docker. Keep your source,
database and queries there. To use the launcher from any project, put
`scripts/relic` in a directory on your `PATH` and run `relic` instead of
`./relic`.

The launcher uses only installed images. Set `RELIC_IMAGE` to select
another image. To update the default image, repeat the pull command
in the [quickstart](../README.md#install-the-launcher).

## Use a local query library

For the [allocator example](writing-a-query.md#choose-the-allocator-list),
put a copy of the [query repository](https://github.com/relicstack/relic-queries)
in `relic-queries/` beside `alloc-db`. Copy the helpers and data before
adding `my_malloc` so the original files stay unchanged.

```sh
mkdir alloc-demo &&
  cp -R relic-queries/lib relic-queries/data alloc-demo/ &&
  printf '%s\n' my_malloc >> alloc-demo/data/cpp/alloc_func.facts
./relic --query-library alloc-demo query get_alloc_sites.dl --db alloc-db
```

The query now finds all four allocators. An explicit `--input` for
`alloc_func` takes precedence over the list in the database. If neither
supplies a list, Relic uses `data/cpp/alloc_func.facts` from the selected
library.

## Build a precompiled header

Build `common.pch` with the same Clang build that Relic uses for
extraction. With Docker, use `clang-22` inside the same Relic image.
Clang can reject a PCH from the host even when the major version matches.
Use the same language standard, target and macro definitions when you
build and load the PCH. Keep `common.h`, its included headers and
`common.pch` available at the paths the compiler used.

From the project directory that contains `common.h`, run Clang in the
image. Give Docker the same physical working directory as the launcher.
For rootless Docker, use `--user 0:0`.

```sh
project=$(pwd -P)
docker run --rm --pull=never --platform linux/amd64 --network none \
  --user "$(id -u):$(id -g)" --cap-drop ALL --security-opt no-new-privileges \
  -v "$project:$project" -w "$project" --entrypoint clang-22 \
  "${RELIC_IMAGE:-ghcr.io/relicstack/relic:main}" -x c-header common.h -o common.pch
```

The command writes `common.pch` beside `common.h`. Use the
[precompiled header query](writing-a-query.md#precompiled-headers)
to find the files that loaded it.
