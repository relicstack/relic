# relic build.

EXTRACTOR_DIR := languages/cpp/extractors/clang
BUILD         := $(EXTRACTOR_DIR)/build

CLANG_FORMAT := clang-format-22
IMAGE ?= relic:latest

.PHONY: all build extractor relic fmt test docker clean

all: build

build: extractor relic

# Format the extractor sources in place (skipped if clang-format isn't installed).
fmt:
	@command -v $(CLANG_FORMAT) >/dev/null && $(CLANG_FORMAT) -i $(EXTRACTOR_DIR)/src/*.cpp $(EXTRACTOR_DIR)/src/*.h \
		|| echo "$(CLANG_FORMAT) not found, skipping format"

# Format, then configure cmake once and build the extractor (incremental after).
extractor: fmt
	@[ -f $(BUILD)/CMakeCache.txt ] || cmake -S $(EXTRACTOR_DIR) -B $(BUILD) \
		-DCMAKE_BUILD_TYPE=Release -DCMAKE_EXPORT_COMPILE_COMMANDS=ON
	cmake --build $(BUILD) -j$(shell nproc)

relic:
	cargo build --release --locked

test:
	cargo test --locked

# Build the all-in-one relic image
docker:
	docker build -t $(IMAGE) .

clean:
	cargo clean
	rm -rf $(BUILD)
