// Store the successful commands of one database generation. The Rust
// driver publishes the new directory only after all facts are complete.
#pragma once

#include "fact_writer.h"

#include "llvm/ADT/STLExtras.h"
#include "llvm/ADT/StringExtras.h"
#include "llvm/Object/BuildID.h"
#include "llvm/Object/ObjectFile.h"
#include "llvm/Support/BLAKE3.h"
#include "llvm/Support/Compression.h"
#include "llvm/Support/MemoryBuffer.h"
#include <dlfcn.h>
#include <filesystem>
#include <fstream>
#include <memory>
#include <system_error>
#include <unordered_map>
#include <vector>

namespace incremental {

class FactCache {
  using Path = std::filesystem::path;

  struct Entry {
    std::string key, dependencies, digest;
  };

  Path input, output;
  std::string identity;
  std::vector<std::string> order;
  std::unordered_map<std::string, Entry> previous;
  std::vector<Entry> current;
  bool complete = false;

  static std::string hash(llvm::StringRef bytes) {
    llvm::BLAKE3 digest;
    digest.update(bytes);
    return llvm::toHex(digest.final(), true);
  }

  // Read only regular files from an earlier database. A missing file,
  // a symbolic link or a read error invalidates the saved result.
  static std::unique_ptr<llvm::MemoryBuffer> load(const Path &path) {
    std::error_code error;
    if (!std::filesystem::is_regular_file(std::filesystem::symlink_status(path, error)))
      return {};
    auto file = llvm::MemoryBuffer::getFile(path.string(), false, false);
    return file ? std::move(*file) : nullptr;
  }

  static bool save(const Path &path, llvm::StringRef bytes) {
    std::ofstream out(path, std::ios::binary);
    out.write(bytes.data(), bytes.size());
    out.close();
    if (!out)
      llvm::errs() << "Cannot write " << path.string() << "\n";
    return out.good();
  }

  // Include all relations in `kRelName` order. Hash each file separately
  // so moving bytes from one relation to another changes the result.
  static std::string facts_hash(const Path &directory) {
    llvm::BLAKE3 digest;
    for (const char *name : kRelName) {
      auto file = load(directory / (std::string(name) + ".facts"));
      if (!file)
        return {};
      digest.update(hash(file->getBuffer()));
    }
    return llvm::toHex(digest.final(), true);
  }

  // Verify the index, the published facts and all command files before
  // using the saved IDs. A damaged database forces a clean extraction.
  bool read_index() {
    auto index = load(input / "index");
    if (!index)
      return false;
    Reader in{index->getBuffer()};
    llvm::StringRef checksum, version, facts;
    uint32_t all, count;
    // Leave room for new nodes. Start with fresh IDs when the previous
    // generation has already used half the range.
    if (!in.get(checksum) || checksum != hash(in.bytes) || !in.get(version) || version != identity || !in.get(facts) ||
        facts.empty() || facts != facts_hash(input.parent_path()) || !in.get(all) || !in.get(ids.next) || !ids.next ||
        ids.next > IdState::limit / 2 || !in.get(count))
      return false;
    complete = all;
    while (count--) {
      uint32_t id;
      llvm::StringRef key;
      if (!in.get(id) || !id || id >= ids.next || !in.get(key) || !ids.labels.emplace(key.str(), id).second)
        return false;
    }

    while (!in.bytes.empty()) {
      llvm::StringRef key, dependencies, digest;
      if (!in.get(key) || key.empty() || !in.get(dependencies) || dependencies.empty() || !in.get(digest) ||
          digest.size() != 64 || !llvm::all_of(digest, llvm::isHexDigit))
        return false;
      auto file = load(input / digest.str());
      if (!file || digest != hash(file->getBuffer()))
        return false;
      if (!previous.emplace(key.str(), Entry{key.str(), dependencies.str(), digest.str()}).second)
        return false;
      order.push_back(key.str());
    }
    return true;
  }

public:
  IdState ids;
  size_t reused = 0;

  // Identify the library that supplies a compiler function. The extractor
  // executable can stay unchanged when a package update replaces Clang or
  // LLVM. Use the build ID when available to avoid reading the entire library.
  static std::string library_build(const void *function) {
    Dl_info info{};
    if (!dladdr(function, &info) || !info.dli_fname)
      return {};
    auto file = llvm::MemoryBuffer::getFile(info.dli_fname, false, false);
    if (!file)
      return {};
    auto object = llvm::object::ObjectFile::createObjectFile((*file)->getMemBufferRef());
    if (object) {
      auto id = llvm::object::getBuildID(object->get());
      if (!id.empty())
        return llvm::toHex(id, true);
    } else {
      llvm::consumeError(object.takeError());
    }
    return hash((*file)->getBuffer());
  }

  FactCache(Path from, Path to, std::string version)
      : input(std::move(from)), output(std::move(to)), identity(std::move(version)) {
    if (enabled() && !input.empty() && !read_index()) {
      ids = {};
      previous.clear();
      order.clear();
      complete = false;
    }
  }

  bool enabled() const { return !output.empty() && !identity.empty(); }

  // Check the inputs once per command. The order also matters because
  // the first command to visit a declaration supplies its node IDs.
  template <typename Inputs> bool valid(const std::string &key, Inputs &inputs) const {
    auto it = previous.find(key);
    return it != previous.end() && inputs.valid(it->second.dependencies);
  }

  bool unchanged(const std::vector<std::string> &commands) const { return complete && commands == order; }

  // Mark the current database for reuse without opening its facts for
  // writing. Only the Rust driver reads the marker in the new directory.
  static bool mark_unchanged(const Path &directory) { return save(directory / "unchanged", ""); }

  bool start() const {
    if (!enabled())
      return true;
    std::error_code error;
    if (std::filesystem::create_directories(output, error))
      return true;
    llvm::errs() << "Cannot create cache directory " << output.string() << "\n";
    return false;
  }

  // Restore one command into the current writer. A different owner of a
  // shared declaration can force a new visit even when the files agree.
  bool replay(const std::string &key, FactWriter &writer) {
    auto it = previous.find(key);
    if (it == previous.end())
      return false;
    auto &entry = it->second;
    auto file = load(input / entry.digest);
    if (!file || hash(file->getBuffer()) != entry.digest)
      return false;
    Reader in{file->getBuffer()};
    uint32_t length, unit;
    llvm::StringRef steps;
    if (!in.get(length))
      return false;
    llvm::SmallVector<uint8_t, 0> data;
    if (length) {
      if (!llvm::compression::zstd::isAvailable())
        return false;
      if (auto error = llvm::compression::zstd::decompress(llvm::arrayRefFromStringRef(in.bytes), data, length)) {
        llvm::consumeError(std::move(error));
        return false;
      }
      in.bytes = llvm::toStringRef(data);
    }
    if (!in.get(unit) || !in.get(steps) || !writer.replay(unit, steps, in.bytes))
      return false;
    current.push_back(std::move(entry));
    previous.erase(it);
    ++reused;
    return true;
  }

  // Preserve the original compilation ID and all its rows, including
  // timings. Use fast compression for repeated header and macro text.
  bool store(const std::string &key, std::string dependencies, uint32_t id, const UnitFacts &unit) {
    if (dependencies.empty() || !unit.steps.valid || !unit.rows.valid)
      return true;
    Buffer payload;
    payload.put(id);
    payload.put(unit.steps.bytes);
    payload.bytes += unit.rows.bytes;
    if (!payload.valid || payload.bytes.size() > std::numeric_limits<uint32_t>::max())
      return true;
    Buffer encoded;
    if (llvm::compression::zstd::isAvailable()) {
      llvm::SmallVector<uint8_t, 0> compressed;
      llvm::compression::zstd::compress(llvm::arrayRefFromStringRef(payload.bytes), compressed,
                                        llvm::compression::zstd::BestSpeedCompression);
      encoded.put(payload.bytes.size());
      encoded.bytes.append(reinterpret_cast<const char *>(compressed.data()), compressed.size());
    } else {
      encoded.put(0);
      encoded.bytes += payload.bytes;
    }
    auto digest = hash(encoded.bytes);
    if (!save(output / digest, encoded.bytes))
      return false;
    ids.used.insert(unit.labels.begin(), unit.labels.end());
    current.push_back({key, std::move(dependencies), std::move(digest)});
    return true;
  }

  // Save only the commands that still belong to the database. Keep the
  // old command files intact until the Rust driver switches `.relic-current`.
  bool finish(const Path &facts, bool successful, size_t commands) const {
    if (!enabled())
      return true;
    auto digest = facts_hash(facts);
    if (digest.empty())
      return false;
    Buffer index;
    index.put(identity);
    index.put(digest);
    index.put(successful && commands == current.size());
    index.put(ids.next);
    size_t count = 0;
    for (const auto &[key, id] : ids.labels)
      count += ids.used.count(id);
    index.put(count);
    for (const auto &[key, id] : ids.labels) {
      if (ids.used.count(id)) {
        index.put(id);
        index.put(key);
      }
    }
    for (const auto &entry : current) {
      auto target = output / entry.digest;
      std::error_code error;
      if (!std::filesystem::exists(target, error)) {
        std::filesystem::create_hard_link(input / entry.digest, target, error);
        if (error && !std::filesystem::copy_file(input / entry.digest, target, error)) {
          llvm::errs() << "Cannot save command file " << target.string() << "\n";
          return false;
        }
      }
      index.put(entry.key);
      index.put(entry.dependencies);
      index.put(entry.digest);
    }
    Buffer file;
    file.put(hash(index.bytes));
    file.bytes += index.bytes;
    return index.valid && save(output / "index", file.bytes);
  }
};

} // namespace incremental
