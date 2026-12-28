# Dockerized relic: builds the extractor + CLI with every dependency inside the
# image, so you can run relic without installing LLVM/Souffle/etc. on your host.
#
#   make docker                 # or: docker build -t relic:latest .
#   docker run --rm relic:latest --help
FROM ubuntu:22.04
ENV DEBIAN_FRONTEND=noninteractive

# Base toolchain. `bear` is needed only for `create-db --build`.
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake git curl ca-certificates gnupg bear python3 \
    && rm -rf /var/lib/apt/lists/*

# Clang/LLVM 22 - the extractor links libclang-cpp / LLVM 22. Not in the 22.04
# default repos, so pull from apt.llvm.org.
RUN curl -fsSL https://apt.llvm.org/llvm-snapshot.gpg.key \
        | gpg --dearmor -o /usr/share/keyrings/llvm.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/llvm.gpg] https://apt.llvm.org/jammy/ llvm-toolchain-jammy-22 main" \
        > /etc/apt/sources.list.d/llvm.list \
    && apt-get update && apt-get install -y --no-install-recommends \
        clang-22 libclang-22-dev llvm-22-dev \
    && rm -rf /var/lib/apt/lists/*

# Souffle - the Datalog engine the queries run on.
RUN curl -fsSL https://souffle-lang.github.io/ppa/souffle-key.public \
        | gpg --dearmor -o /usr/share/keyrings/souffle.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/souffle.gpg] https://souffle-lang.github.io/ppa/ubuntu/ stable main" \
        > /etc/apt/sources.list.d/souffle.list \
    && apt-get update && apt-get install -y --no-install-recommends souffle \
    && rm -rf /var/lib/apt/lists/*

# Rust via rustup (the 22.04 apt cargo is too old for our dependencies).
RUN curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal
ENV PATH="/root/.cargo/bin:/relic/target/release:${PATH}"

WORKDIR /relic
COPY . .

# Query CI supplies a local checkout. A standalone engine build uses the
# matching query release and discards the cloned history in the same layer.
ARG RELIC_QUERIES_REF=v0.1.0
RUN if [ ! -d queries ] || [ -z "$(ls -A queries)" ]; then \
        git clone --depth 1 --branch "$RELIC_QUERIES_REF" \
            https://github.com/relicstack/relic-queries queries && rm -rf queries/.git; \
    fi && test -f queries/lib/stdlib.dl && test -f queries/queries/get_loops.dl

# Point relic at the system souffle instead of the repo's local wrapper.
RUN sed -i 's|^souffle = .*|souffle = "souffle"|' relic.toml

# Build the extractor (cmake) and the CLI (cargo).
RUN cmake -S languages/cpp/extractor -B languages/cpp/extractor/build \
        -DCMAKE_BUILD_TYPE=Release -DCMAKE_EXPORT_COMPILE_COMMANDS=ON \
    && cmake --build languages/cpp/extractor/build -j"$(nproc)" \
    && cargo build --release --locked

ENTRYPOINT ["relic"]
