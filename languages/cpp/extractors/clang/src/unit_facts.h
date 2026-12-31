// Keep the facts from one compilation separate until the writer combines
// the current commands. A removed command must leave no rows behind.
#pragma once

#include "rel.h"

#include "llvm/ADT/StringRef.h"
#include "llvm/Support/Endian.h"
#include <cstdint>
#include <limits>
#include <string>
#include <unordered_map>
#include <unordered_set>

namespace incremental {

// Keep the IDs that occur inside keys as well as the IDs in fact columns.
// For example, a field key includes the IDs of its parent and its type.
// Only labels used in the current extraction pass to the next database.
struct IdState {
  // The Soufflé schema uses signed `number` values for identifiers.
  static constexpr uint32_t limit = std::numeric_limits<int32_t>::max();
  uint32_t next = 1;
  std::unordered_map<std::string, uint32_t> labels;
  std::unordered_set<uint32_t> used;
};

// Store lengths before strings so paths and fact rows can contain arbitrary
// bytes. An oversized value makes the command ineligible for reuse.
struct Buffer {
  std::string bytes;
  bool valid = true;

  void put(uint32_t value) {
    char field[4];
    llvm::support::endian::write32le(field, value);
    bytes.append(field, sizeof(field));
  }

  void put(llvm::StringRef value) {
    if (value.size() > std::numeric_limits<uint32_t>::max()) {
      valid = false;
      return;
    }
    put(value.size());
    bytes.append(value.data(), value.size());
  }
};

// Check lengths before reading a saved command or its index. An incomplete
// record cannot supply any facts for the new database.
struct Reader {
  llvm::StringRef bytes;

  bool get(uint32_t &value) {
    if (bytes.size() < 4)
      return false;
    value = llvm::support::endian::read32le(bytes.data());
    bytes = bytes.drop_front(4);
    return true;
  }

  bool get(llvm::StringRef &value) {
    uint32_t length;
    if (!get(length) || length > bytes.size())
      return false;
    value = bytes.take_front(length);
    bytes = bytes.drop_front(length);
    return true;
  }
};

// Save the steps that give a command its nodes. For example, if `a.c`
// and `b.c` include the same function, `b.c` records a reference to the
// declaration key. If `a.c` changes, the function can get new node IDs.
// The writer can then use those IDs for `b.c` without parsing `b.c`.
struct UnitFacts {
  enum Step : uint32_t { Node, Begin, End, Reuse, Label };
  Buffer steps, rows;
  std::unordered_set<uint32_t> labels;

  void label(uint32_t id) {
    if (labels.insert(id).second) {
      steps.put(Label);
      steps.put(id);
    }
  }

  void node(uint32_t id) {
    steps.put(Node);
    steps.put(id);
  }

  void declaration(const std::string &key, bool reused) {
    steps.put(reused ? Reuse : Begin);
    steps.put(key);
  }

  void row(Rel rel, const std::string &line) {
    rows.put(static_cast<uint32_t>(rel));
    rows.put(line);
  }
};

} // namespace incremental
