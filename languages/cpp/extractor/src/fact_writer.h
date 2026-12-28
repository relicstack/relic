// FactWriter: interns ids, dedups rows, and writes the .facts files.
#pragma once

#include "rel.h"

#include "clang/Basic/FileManager.h"
#include "clang/Basic/SourceManager.h"
#include "llvm/ADT/SmallString.h"
#include <array>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <sstream>
#include <string>
#include <unordered_map>
#include <unordered_set>

using namespace clang;

class FactWriter {
  std::string dir;
  std::unordered_map<std::string, std::ofstream> files;
  // Shared id interner: the same key always maps to the same id across the
  // whole run, so entities are consistent across translation units.
  std::unordered_map<std::string, uint32_t> labels;
  uint32_t next_id = 1; // 0 is reserved as a null id

  std::ofstream &file(const std::string &table) {
    auto it = files.find(table);
    if (it == files.end())
      it = files.emplace(table, std::ofstream(dir + "/" + table + ".facts")).first;
    return it->second;
  }

public:
  uint32_t label(const std::string &key) {
    auto it = labels.find(key);
    if (it != labels.end())
      return it->second;
    uint32_t new_id = next_id++;
    labels[key] = new_id;
    return new_id;
  }

  // A fresh id for a one-off node (expression, statement, declaration site).
  // Shares the counter with label(), so the two id kinds never collide.
  uint32_t fresh_id() { return next_id++; }

  // True the first time a given source file is extracted this run, false on any
  // repeat. Lets the driver extract a file exactly once even if it is compiled
  // twice (listed twice on the command line, or under several compile-database
  // entries).
  bool first_time_extracting(const std::string &main_file) { return extracted_mains.insert(main_file).second; }

  // True the first time a given declaration is extracted this run. A header is
  // parsed once per file that includes it, and a second walk of the same
  // declaration would re-mint every node id inside it. See decl_key for what
  // makes two walks "the same".
  bool first_time_extracting_decl(const std::string &key) { return extracted_decls.insert(key).second; }

  // Dump the id high-water mark so a future incremental extraction can
  // continue from here instead of colliding with existing ids. The CLI folds
  // this into relic-db.json.
  void write_id_state() { std::ofstream(dir + "/id_state.json") << "{\"next_id\": " << next_id << "}\n"; }

  explicit FactWriter(std::string d) : dir(std::move(d)) {
    std::filesystem::create_directories(dir);
    // Pre-create every relation so a database always has the full set.
    for (const char *name : kRelName)
      file(name);
  }

  template <class... Cols> void row(Rel rel, const Cols &...cols) {
    // Build the row, then drop it if this relation already has it.
    std::ostringstream oss;
    bool first = true;
    auto write_one = [&](const auto &c) {
      if (!first)
        oss << '\t';
      oss << c;
      first = false;
    };
    (write_one(cols), ...);
    std::string line = oss.str();

    if (!seen[static_cast<size_t>(rel)].insert(line).second)
      return;
    file(kRelName[static_cast<int>(rel)]) << line << '\n';
  }

private:
  // Rows already written, per relation, so duplicates are dropped.
  std::array<std::unordered_set<std::string>, static_cast<size_t>(Rel::count)> seen;
  // Canonical paths of source files already extracted, for once-per-file dedup.
  std::unordered_set<std::string> extracted_mains;
  // Keys of declarations already extracted, for once-per-declaration dedup.
  std::unordered_set<std::string> extracted_decls;
};

// intern the file and write a `locations` row for `id` spanning begin..end.
inline void emit_location(FactWriter &writer, SourceManager &sm, uint32_t id, SourceLocation begin,
                          SourceLocation end) {
  PresumedLoc b = sm.getPresumedLoc(begin);
  if (b.isInvalid())
    return;
  PresumedLoc e = sm.getPresumedLoc(end);
  // Absolute + normalized so a file has one identity regardless of how it was spelled.
  llvm::SmallString<256> path(b.getFilename());
  sm.getFileManager().makeAbsolutePath(path);
  auto normalized = std::filesystem::path(std::string(path)).lexically_normal();
  std::string filename = normalized.string();
  uint32_t file_id = writer.label("file:" + filename);
  writer.row(Rel::files, file_id, filename);
  std::string folder = normalized.parent_path().string();
  writer.row(Rel::folders, writer.label("folder:" + folder), folder);
  writer.row(Rel::locations, id, file_id, b.getLine(), b.getColumn(), e.isValid() ? e.getLine() : b.getLine(),
             e.isValid() ? e.getColumn() : b.getColumn());
}

// A stable id keyed on a source location (absolute path + line + col), so the same spot in a
// header collapses to one id across translation units. 0 when the location has no file.
inline uint32_t loc_key_id(FactWriter &writer, SourceManager &sm, const char *kind, SourceLocation loc) {
  PresumedLoc pl = sm.getPresumedLoc(loc);
  if (pl.isInvalid())
    return 0;
  llvm::SmallString<256> path(pl.getFilename());
  sm.getFileManager().makeAbsolutePath(path);
  std::string where = std::filesystem::path(std::string(path)).lexically_normal().string() + ":" +
                      std::to_string(pl.getLine()) + ":" + std::to_string(pl.getColumn());
  return writer.label(std::string(kind) + ":" + where);
}
