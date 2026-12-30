// `FactWriter` assigns IDs, removes duplicate rows and writes the `.facts` files.
// All compilation commands in one extraction share a `FactWriter`.
#pragma once

#include "rel.h"

#include "clang/Basic/FileManager.h"
#include "clang/Basic/SourceManager.h"
#include "clang/Lex/Lexer.h"
#include "llvm/ADT/SmallString.h"
#include "llvm/Support/JSON.h"
#include <array>
#include <chrono>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <optional>
#include <sstream>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

using namespace clang;

class FactWriter {
  std::filesystem::path project_root;
  std::string dir;
  std::unordered_map<std::string, std::ofstream> files;
  // Use the same ID for the same key across translation units. For example,
  // two source files can include the same header and refer to one file ID.
  std::unordered_map<std::string, uint32_t> labels;
  uint32_t next_id = 1; // An ID of `0` means no entity.

  std::ofstream &file(const std::string &table) {
    auto it = files.find(table);
    if (it == files.end())
      it = files.emplace(table, std::ofstream(dir + "/" + table + ".facts")).first;
    return it->second;
  }

  // A string constant can contain tabs, NUL bytes or consecutive newlines.
  // Use JSON for `const_values` so Soufflé reads each string as one value.
  // Write the comma between rows only when the next row is ready for disk.
  // A failed compilation can discard the next row.
  bool has_constants = false;
  void write_row(size_t index, const std::string &line) {
    auto &out = file(kRelName[index]);
    if (index == static_cast<size_t>(Rel::const_values)) {
      if (has_constants)
        out << ",\n";
      has_constants = true;
      out << line;
    } else {
      out << line << '\n';
    }
  }

public:
  uint32_t label(const std::string &key) {
    auto it = labels.find(key);
    if (it != labels.end())
      return it->second;
    uint32_t new_id = next_id++;
    auto entry = labels.emplace(key, new_id).first;
    if (staging)
      new_labels.push_back(&entry->first);
    return new_id;
  }

  uint32_t file_id(const std::filesystem::path &path) {
    std::string filename = path.string();
    // All locations in a file share the same directory path. Use `labels`
    // to find the file ID before creating folder records. If a command
    // fails, Relic can remove the new path and the new records together.
    std::string key = "file:" + filename;
    if (auto it = labels.find(key); it != labels.end())
      return it->second;
    uint32_t id = label(key);
    row(Rel::files, id, filename);
    auto folder = path.parent_path();
    auto folder_id = label("folder:" + folder.string());
    row(Rel::folders, folder_id, folder.string());
    row(Rel::file_folders, id, folder_id);

    // Record the directory of an external header. Record parent directories
    // only inside the project. For example, if the root is `/src`, a header
    // in `/src2` belongs to a different directory tree.
    auto relative = folder.lexically_relative(project_root);
    if (project_root.empty() || relative.empty() || *relative.begin() == "..")
      return id;
    while (folder != project_root && folder.has_relative_path()) {
      folder = folder.parent_path();
      auto parent = label("folder:" + folder.string());
      row(Rel::folders, parent, folder.string());
      row(Rel::folder_parents, folder_id, parent);
      folder_id = parent;
    }
    return id;
  }

  // Both durations stay at zero if Clang fails before the AST visit.
  std::chrono::microseconds ast_cpu{}, ast_elapsed{};

  void begin_compilation(const std::string &path, const std::string &directory, const std::vector<std::string> &args,
                         const std::vector<std::string> &written) {
    ast_cpu = ast_elapsed = {};
    compilation = next_id++;
    main_file = file_id(path);
    working_dir = directory;
    events.clear();
    nodes.clear();
    for (size_t i = 0; i < args.size(); ++i)
      row(Rel::compilation_args, compilation, i, fact_text(args[i]));

    for (size_t i = 0; i < written.size(); ++i)
      row(Rel::compilation_original_args, compilation, i, fact_text(written[i]));

    // Record the command, main file and arguments even if compilation fails.
    // Keep subsequent rows in memory until Clang finishes. The rows include
    // events from the preprocessor.
    staging = true;
  }

  uint32_t compilation_id() const { return compilation; }

  void precompiled_header(std::filesystem::path artifact, std::filesystem::path header, bool created) {
    headers.push_back({std::move(artifact), std::move(header), created});
  }

  void diagnostic(const char *severity, std::string message, std::filesystem::path path = {}, unsigned line = 0,
                  unsigned column = 0) {
    diagnostics.push_back({severity, std::move(message), std::move(path), line, column});
  }

  void directive(std::filesystem::path path, unsigned line, unsigned column, std::string kind, std::string text,
                 bool skipped, std::optional<unsigned> next_line, std::string next_file) {
    directives.push_back(
        {std::move(path), line, column, std::move(kind), std::move(text), skipped, next_line, std::move(next_file)});
  }

  void end_compilation(bool success, bool allow_partial) {
    staging = false;
    bool keep = success || allow_partial;
    for (size_t i = 0; i < pending.size(); ++i) {
      if (pending[i].empty())
        continue;
      if (keep) {
        for (auto *line : pending[i])
          write_row(i, *line);
      } else {
        for (auto *line : pending[i])
          seen[i].erase(*line);
      }
      pending[i].clear();
    }
    if (!keep) {
      // Remove only the declarations that the failed command introduced.
      // A later command must be able to extract the same declarations again.
      for (auto *key : new_decls)
        extracted_decls.erase(*key);
      for (auto *key : new_labels)
        labels.erase(*key);
      nodes.clear();
    }
    new_decls.clear();
    new_labels.clear();
    row(Rel::compilations, compilation, main_file, fact_text(working_dir), success);
    // A header can cause an error even if Relic discards the header facts.
    // Get the file ID after removing the failed command's rows. Otherwise,
    // the diagnostic could refer to a file ID that no longer exists.
    for (size_t i = 0; i < diagnostics.size(); ++i) {
      const auto &d = diagnostics[i];
      row(Rel::diagnostics, compilation, i, d.severity, d.message, d.path.empty() ? 0 : file_id(d.path), d.line,
          d.column);
    }
    // Keep the directives from the source with the compilation record.
    // For example, a failed command can report `#error` without an AST.
    for (size_t i = 0; i < directives.size(); ++i) {
      const auto &d = directives[i];
      row(Rel::directives, compilation, i, file_id(d.path), d.line, d.column, d.kind, d.text, d.skipped);
      if (d.next_line)
        row(Rel::line_directives, compilation, i, *d.next_line, d.next_file);
    }
    // A syntax error can occur after Clang loads a precompiled header.
    // Keep the load record even if Relic discards the AST. Assign both
    // file IDs after the decision to discard the AST.
    for (const auto &h : headers)
      row(Rel::precompiled_headers, compilation, file_id(h.artifact), file_id(h.header), h.created ? "build" : "load");
    headers.clear();
    directives.clear();
    diagnostics.clear();
    // A shared header can add thousands of nodes to each command. Store
    // consecutive node IDs as ranges that include both ends. Start a new
    // range at each gap. An ID in a gap can identify an entity, not a node.
    auto &out = file("compilation_node_ranges");
    for (size_t i = 0; i < nodes.size();) {
      uint32_t first = nodes[i++], last = first;
      while (i < nodes.size() && nodes[i] == last + 1)
        last = nodes[i++];
      out << compilation << '\t' << first << '\t' << last << '\n';
    }
  }

  // Assign a new ID to a node and record the compilation that produced
  // the node. Two commands can read the same path. Each command keeps
  // its own occurrences. Entity and type IDs remain common to both.
  uint32_t fresh_id() {
    uint32_t id = next_id++;
    nodes.push_back(id);
    return id;
  }

  // Reuse the ID of an identical event across commands. Add the event
  // to the list of nodes only once per command.
  uint32_t event_id(const std::string &key) {
    auto id = label(key);
    if (events.insert(id).second)
      nodes.push_back(id);
    return id;
  }

  // Save the position in `nodes` before visiting a declaration. `finish_decl`
  // keeps all IDs from that position, including IDs for nested declarations.
  // When another command uses the same declaration, `reuse_decl` adds the
  // saved IDs to the new command without a second visit.
  size_t node_count() const { return nodes.size(); }

  bool reuse_decl(const std::string &key) {
    auto [it, inserted] = extracted_decls.try_emplace(key);
    if (inserted) {
      new_decls.push_back(&it->first);
      return false;
    }
    auto &decl = it->second;
    if (decl.last_compilation != compilation) {
      nodes.insert(nodes.end(), decl.ids.begin(), decl.ids.end());
      decl.last_compilation = compilation;
    }
    return true;
  }

  void finish_decl(const std::string &key, size_t start) {
    auto &decl = extracted_decls.at(key);
    decl.last_compilation = compilation;
    decl.ids.assign(nodes.begin() + start, nodes.end());
  }

  // Finish the JSON array even if no command supplied a constant.
  // Check all output streams before the CLI marks the database complete.
  // Save the next available ID for the CLI to put in `relic-db.json`.
  bool finish() {
    file("const_values") << "]\n";
    for (auto &[name, stream] : files) {
      stream.close();
      if (!stream) {
        llvm::errs() << "Cannot finish writing " << name << ".facts\n";
        return false;
      }
    }
    std::ofstream state(dir + "/id_state.json");
    state << "{\"next_id\": " << next_id << "}\n";
    state.close();
    if (!state)
      llvm::errs() << "Cannot finish writing id_state.json\n";
    return state.good();
  }

  FactWriter(std::string d, std::filesystem::path root) : project_root(std::move(root)), dir(std::move(d)) {
    if (!project_root.empty()) {
      project_root = std::filesystem::absolute(project_root).lexically_normal();
      if (project_root.filename().empty() && project_root.has_relative_path())
        project_root = project_root.parent_path();
    }
    std::filesystem::create_directories(dir);
    // Create a file for every relation. A query can read an empty file
    // when the project contains no examples of a relation.
    for (const char *name : kRelName)
      file(name);
    file("const_values") << '[';

    // An external header can have a directory without a parent record.
    // Record the project root explicitly so a query can identify the root
    // even if the project contributes no nodes.
    if (!project_root.empty()) {
      auto id = label("folder:" + project_root.string());
      row(Rel::folders, id, project_root.string());
      row(Rel::project_roots, id);
    }
  }

  // Write the value as a JSON string. Soufflé expects a symbol in the
  // value column even when the expression has an integer type.
  void constant(uint32_t expr, llvm::StringRef value, uint32_t function) {
    std::string line;
    llvm::raw_string_ostream out(line);
    llvm::json::Value text = llvm::json::isUTF8(value) ? value.str() : llvm::json::fixUTF8(value);
    out << llvm::json::Value(llvm::json::Array{expr, std::move(text), function});
    out.flush();
    record(Rel::const_values, std::move(line));
  }

  template <class... Cols> void row(Rel rel, const Cols &...cols) {
    // Separate the columns with tabs. The `record` function checks the
    // complete row for duplicates in the same relation.
    std::ostringstream oss;
    bool first = true;
    auto write_one = [&](const auto &c) {
      if (!first)
        oss << '\t';
      oss << c;
      first = false;
    };
    (write_one(cols), ...);
    record(rel, oss.str());
  }

private:
  void record(Rel rel, std::string line) {
    size_t index = static_cast<size_t>(rel);
    auto [it, inserted] = seen[index].insert(std::move(line));
    if (!inserted)
      return;
    if (staging)
      pending[index].push_back(&*it);
    else
      write_row(index, *it);
  }

  // Keep one set of rows per relation. Include rows that still await
  // the result of the current compilation.
  std::array<std::unordered_set<std::string>, static_cast<size_t>(Rel::count)> seen;
  // The sets keep element addresses valid when the sets grow. Store
  // pointers only to new entries. If a command fails, Relic can remove
  // the new entries without removing data from earlier commands.
  bool staging = false;
  std::array<std::vector<const std::string *>, static_cast<size_t>(Rel::count)> pending;
  std::vector<const std::string *> new_labels;
  std::vector<const std::string *> new_decls;

  // Escape field and line separators so a single command argument
  // cannot create another column or row in the fact file.
  static std::string fact_text(const std::string &text) {
    std::string out;
    for (char c : text) {
      switch (c) {
      case '\\':
        out += "\\\\";
        break;
      case '\n':
        out += "\\n";
        break;
      case '\r':
        out += "\\r";
        break;
      case '\t':
        out += "\\t";
        break;
      default:
        out += c;
      }
    }
    return out;
  }

  struct PrecompiledHeader {
    std::filesystem::path artifact, header;
    bool created;
  };
  std::vector<PrecompiledHeader> headers;
  struct Directive {
    std::filesystem::path path;
    unsigned line, column;
    std::string kind, text;
    bool skipped;
    std::optional<unsigned> next_line;
    std::string next_file;
  };
  std::vector<Directive> directives;
  struct Message {
    const char *severity;
    std::string message;
    std::filesystem::path path;
    unsigned line, column;
  };
  std::vector<Message> diagnostics;
  uint32_t compilation = 0;
  uint32_t main_file = 0;
  std::string working_dir;
  std::unordered_set<uint32_t> events;
  std::vector<uint32_t> nodes;
  struct Declaration {
    uint32_t last_compilation = 0;
    std::vector<uint32_t> ids;
  };
  std::unordered_map<std::string, Declaration> extracted_decls;
};

inline SourceLocation last_character(SourceManager &sm, const LangOptions &lang, CharSourceRange range) {
  // Find the last byte to include in a source range. A token range ends
  // at the start of the last token. For example, Clang points to `1` in
  // `123`, but Relic needs the position of `3`. A character range, such as
  // a comment, ends one byte after the text. For a macro, measure the
  // invocation in the file that uses the macro.
  SourceLocation end = range.getBegin();
  if (range.getEnd().isValid()) {
    auto expansion = sm.getExpansionRange(range);
    end = expansion.getEnd();
    if (expansion.isTokenRange()) {
      if (unsigned length = Lexer::MeasureTokenLength(end, sm, lang))
        end = end.getLocWithOffset(length - 1);
    } else if (end != expansion.getBegin() && sm.getFileOffset(end) > 0) {
      end = end.getLocWithOffset(-1);
    }
  }
  return end;
}

// Record the file ID and the first and last positions of a node.
// Use the absolute path to find or create the file ID.
// By default, `emit_location` writes to the `locations` table.
// For a macro, `locations` records the full invocation.
// Use `macro_arg_locations` to record a range inside a macro argument.
// A relation can add columns after the range. For example, `field_accesses`
// includes the name of the field even if the declaration is outside the project.
template <class... Details>
inline void emit_location(FactWriter &writer, SourceManager &sm, const LangOptions &lang, uint32_t id,
                          CharSourceRange range, Rel relation = Rel::locations, const Details &...details) {
  PresumedLoc b = sm.getPresumedLoc(range.getBegin());
  if (b.isInvalid())
    return;

  SourceLocation end = last_character(sm, lang, range);
  PresumedLoc e = sm.getPresumedLoc(end);
  // Convert paths such as `./src/a.c` and `src/a.c` to the same absolute
  // path. Both names must give the same file ID.
  auto absolute = [&](const char *name) {
    llvm::SmallString<256> path(name);
    sm.getFileManager().makeAbsolutePath(path);
    return std::filesystem::path(std::string(path)).lexically_normal();
  };
  auto normalized = absolute(b.getFilename());
  // Each source range has only one file ID. A declaration can cross
  // an `#include` or a `#line` directive. If the file changes, use the
  // start position for both ends of the range.
  if (!e.isValid() ||
      (llvm::StringRef(b.getFilename()) != e.getFilename() && normalized != absolute(e.getFilename())) ||
      e.getLine() < b.getLine() || (e.getLine() == b.getLine() && e.getColumn() < b.getColumn()))
    e = b;
  uint32_t file_id = writer.file_id(normalized);
  writer.row(relation, id, file_id, b.getLine(), b.getColumn(), e.getLine(), e.getColumn(), details...);
}

// Identify a preprocessor event by kind, file position and details.
// Include details that can change with compiler options. Two commands
// can process the same directive at the same position with different results.
inline uint32_t loc_key_id(FactWriter &writer, SourceManager &sm, const char *kind, SourceLocation loc,
                           const std::string &details = {}) {
  PresumedLoc pl = sm.getPresumedLoc(loc);
  if (pl.isInvalid())
    return 0;
  llvm::SmallString<256> path(pl.getFilename());
  sm.getFileManager().makeAbsolutePath(path);
  std::string where = std::filesystem::path(std::string(path)).lexically_normal().string() + ":" +
                      std::to_string(pl.getLine()) + ":" + std::to_string(pl.getColumn());
  return writer.event_id(std::string(kind) + ":" + where + "\t" + details);
}
