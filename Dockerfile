# Dockerized relic: builds the extractor + CLI with every dependency inside the
# image, so you can run relic without installing LLVM/Souffle/etc. on your host.
#
#   make docker                 # or: docker build -t relic:latest .
#   docker run --rm relic:latest --help
FROM ubuntu:22.04@sha256:f8094bc50f643efc04935a4bc01e4050c7e117cfaefc6653c8215aa876f7762f AS toolchain
ENV DEBIAN_FRONTEND=noninteractive

# `create-db --build` and `scripts/relic-project-onboarding/tpm.sh` use
# `bear` to record compiler commands.
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake git curl ca-certificates gnupg bear=3.0.18-1 python3 \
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
    && apt-get update && apt-get install -y --no-install-recommends souffle=2.4 \
    && rm -rf /var/lib/apt/lists/*

# Rust via rustup (the 22.04 apt cargo is too old for our dependencies).
RUN curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain 1.101.0
ENV PATH="/root/.cargo/bin:/relic/target/release:${PATH}"

WORKDIR /relic

# Build each language independently. Query and fixture edits reuse both.
FROM toolchain AS extractor
COPY languages/cpp/extractors/clang/ languages/cpp/extractors/clang/
RUN cmake -S languages/cpp/extractors/clang -B languages/cpp/extractors/clang/build \
        -DCMAKE_BUILD_TYPE=Release -DCMAKE_EXPORT_COMPILE_COMMANDS=ON \
    && cmake --build languages/cpp/extractors/clang/build -j"$(nproc)"

FROM toolchain AS cli
COPY Cargo.toml Cargo.lock ./
COPY crates/ crates/
RUN cargo build --release --locked

# Keep the licenses of the linked dependencies readable by image users.
RUN for crate in /root/.cargo/registry/src/*/*; do \
        dest="/usr/share/doc/relic/crates/${crate##*/}"; \
        mkdir -p "$dest" && cp "$crate"/LICENSE* "$dest/" || exit 1; \
    done

FROM toolchain
COPY --from=extractor /relic/languages/cpp/extractors/clang/build/relic-cpp-extractor languages/cpp/extractors/clang/build/
COPY --from=cli /relic/target/release/relic target/release/
COPY --from=cli /usr/share/doc/relic/ /usr/share/doc/relic/
COPY . .

# Query CI supplies a local checkout. A standalone engine build uses the
# same revision as the gitlink and discards the cloned history in the same layer.
ARG RELIC_QUERIES_REF=910bd0448a0fe68ccdfe59c9606b410503fe9199
RUN if [ ! -d queries ] || [ -z "$(ls -A queries)" ]; then \
        git init -q queries \
        && git -C queries fetch --depth=1 https://github.com/relicstack/relic-queries.git "$RELIC_QUERIES_REF" \
        && git -C queries checkout -q --detach FETCH_HEAD \
        && rm -rf queries/.git; \
    fi && test -n "$(find queries/queries -maxdepth 1 -type f -name '*.dl' -print -quit)"

# Use the system `souffle` and let the launcher run from any project directory.
# A single path component such as `queries` points into the working directory.
RUN grep -Fxq 'include_dirs = ["queries"]' relic.toml \
    && sed -i -e 's|^souffle = .*|souffle = "souffle"|' \
              -e 's|^include_dirs = .*|include_dirs = ["/relic/queries"]|' relic.toml \
    && grep -Fxq 'include_dirs = ["/relic/queries"]' relic.toml \
    && grep -Fxq 'souffle = "souffle"' relic.toml

ENTRYPOINT ["relic"]
