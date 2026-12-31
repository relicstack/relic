# relic build.

EXTRACTOR_DIR := languages/cpp/extractors/clang
BUILD         := $(EXTRACTOR_DIR)/build

CLANG_FORMAT := clang-format-22
IMAGE ?= relic:latest

.PHONY: all build extractor build-extractor relic fmt test test-native test-image docker clean

all: build

build: extractor relic

# Format the extractor sources in place (skipped if clang-format isn't installed).
fmt:
	@command -v $(CLANG_FORMAT) >/dev/null && $(CLANG_FORMAT) -i $(EXTRACTOR_DIR)/src/*.cpp $(EXTRACTOR_DIR)/src/*.h \
		|| echo "$(CLANG_FORMAT) not found, skipping format"

extractor: fmt

# Configure CMake once. Later builds reuse the cache and object files.
extractor build-extractor:
	@[ -f $(BUILD)/CMakeCache.txt ] || cmake -S $(EXTRACTOR_DIR) -B $(BUILD) \
		-DCMAKE_BUILD_TYPE=Release -DCMAKE_EXPORT_COMPILE_COMMANDS=ON
	cmake --build $(BUILD) -j$(shell nproc)

relic:
	cargo build --release --locked

test: test-native docker

test-native: build-extractor relic
	cargo test --all --locked
	RELIC_SKIP_BUILD=1 ./scripts/test.sh

# CI uses `make test-image` to check each image it already built.
test test-image:
	docker run --rm --pull=never --network none --cap-drop ALL --user 65534:65534 \
		--read-only --tmpfs /tmp:rw,nosuid,nodev,size=1g \
		--security-opt no-new-privileges --pids-limit 512 --memory 4g \
		--env RELIC_SKIP_BUILD=1 --entrypoint /relic/scripts/test.sh "$(IMAGE)"
	RELIC_IMAGE="$(IMAGE)" ./tests/check_docker.sh

# Build the all-in-one relic image
docker:
	docker build -t "$(IMAGE)" .

clean:
	cargo clean
	rm -rf $(BUILD)
