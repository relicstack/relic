// FactWriter: interns ids, dedups rows, and writes the .facts files.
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

  // A string can contain a tab, a NUL or several consecutive newlines.
  // Use Souffle's JSON reader for constants. Write the separator only
  // when a row is committed. A failed compilation can discard its rows.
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
    // Every location in a file has the same ancestors. Use the label
    // table as the cache so a failed command rolls back the path too.
    std::string key = "file:" + filename;
    if (auto it = labels.find(key); it != labels.end())
      return it->second;
    uint32_t id = label(key);
    row(Rel::files, id, filename);
    auto folder = path.parent_path();
    auto folder_id = label("folder:" + folder.string());
    row(Rel::folders, folder_id, folder.string());
    row(Rel::file_folders, id, folder_id);

    // Keep the immediate directory of an external header. Only walk up
    // the project tree. A sibling such as /src2 is outside /src.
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

  // Zero for a command that fails before Clang produces an AST.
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

    // Keep the command, main file and arguments even on failure. Stage all
    // subsequent rows until Clang returns, including preprocessor events.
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
      // A later command must re-emit declarations first seen in this one.
      for (auto *key : new_decls)
        extracted_decls.erase(*key);
      for (auto *key : new_labels)
        labels.erase(*key);
      nodes.clear();
    }
    new_decls.clear();
    new_labels.clear();
    row(Rel::compilations, compilation, main_file, fact_text(working_dir), success);
    // A discarded header can still be the source of the error. Intern
    // its path after rollback so the diagnostic never points to a lost ID.
    for (size_t i = 0; i < diagnostics.size(); ++i) {
      const auto &d = diagnostics[i];
      row(Rel::diagnostics, compilation, i, d.severity, d.message, d.path.empty() ? 0 : file_id(d.path), d.line,
          d.column);
    }
    // Keep written directives as command metadata. In particular,
    // #error must survive even when its command contributes no AST.
    for (size_t i = 0; i < directives.size(); ++i) {
      const auto &d = directives[i];
      row(Rel::directives, compilation, i, file_id(d.path), d.line, d.column, d.kind, d.text, d.skipped);
      if (d.next_line)
        row(Rel::line_directives, compilation, i, *d.next_line, d.next_file);
    }
    // A syntax error after a PCH load discards the AST. Keep the load
    // and allocate both file IDs here so they survive the rollback.
    for (const auto &h : headers)
      row(Rel::precompiled_headers, compilation, file_id(h.artifact), file_id(h.header), h.created ? "build" : "load");
    headers.clear();
    directives.clear();
    diagnostics.clear();
    // A shared header can contribute thousands of nodes to every command.
    // Store consecutive IDs as inclusive ranges. Preserve gaps for entity IDs.
    auto &out = file("compilation_node_ranges");
    for (size_t i = 0; i < nodes.size();) {
      uint32_t first = nodes[i++], last = first;
      while (i < nodes.size() && nodes[i] == last + 1)
        last = nodes[i++];
      out << compilation << '\t' << first << '\t' << last << '\n';
    }
  }

  // Entity and type labels stay global. Each occurrence belongs to the
  // command that produced it, even when two commands use the same path.
  uint32_t fresh_id() {
    uint32_t id = next_id++;
    nodes.push_back(id);
    return id;
  }

  // Reuse an identical event across commands, recording its membership once.
  uint32_t event_id(const std::string &key) {
    auto id = label(key);
    if (events.insert(id).second)
      nodes.push_back(id);
    return id;
  }

  // Reuse a declaration subtree without losing its membership in later commands.
  // Nested declarations contribute their nodes to the enclosing range too.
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

  // Close the JSON array even when no constants were committed. Check
  // each stream before the CLI records the database as complete.
  // Save the next unused ID for the CLI to include in relic-db.json.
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
    // Pre-create every relation so a database always has the full set.
    for (const char *name : kRelName)
      file(name);
    file("const_values") << '[';

    // An external header also has a folder with no parent. Record
    // the requested root even when no command produces project nodes.
    if (!project_root.empty()) {
      auto id = label("folder:" + project_root.string());
      row(Rel::folders, id, project_root.string());
      row(Rel::project_roots, id);
    }
  }

  // The value column is a symbol even when the expression is an integer.
  void constant(uint32_t expr, llvm::StringRef value, uint32_t function) {
    std::string line;
    llvm::raw_string_ostream out(line);
    llvm::json::Value text = llvm::json::isUTF8(value) ? value.str() : llvm::json::fixUTF8(value);
    out << llvm::json::Value(llvm::json::Array{expr, std::move(text), function});
    out.flush();
    record(Rel::const_values, std::move(line));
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

  // Rows already written, per relation, so duplicates are dropped.
  std::array<std::unordered_set<std::string>, static_cast<size_t>(Rel::count)> seen;
  // Unordered containers preserve element addresses across rehashes. Only
  // log new entries, so discarding a command cannot erase earlier facts.
  bool staging = false;
  std::array<std::vector<const std::string *>, static_cast<size_t>(Rel::count)> pending;
  std::vector<const std::string *> new_labels;
  std::vector<const std::string *> new_decls;

  // Escape separators without combining different argv entries or lines.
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
  // Token ranges end at the first byte of the final token (the 1 in 123).
  // Character ranges, such as comments, end just past the last byte.
  // For a macro, measure the invocation in the file that contains the use.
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
// By default, emit_location writes to the locations table.
// For a macro, locations records the full invocation.
// Use macro_arg_locations to record a range inside a macro argument.
inline void emit_location(FactWriter &writer, SourceManager &sm, const LangOptions &lang, uint32_t id,
                          CharSourceRange range, Rel relation = Rel::locations) {
  PresumedLoc b = sm.getPresumedLoc(range.getBegin());
  if (b.isInvalid())
    return;

  SourceLocation end = last_character(sm, lang, range);
  PresumedLoc e = sm.getPresumedLoc(end);
  // Convert paths such as ./src/a.c and src/a.c to the same absolute
  // path. Both names must give the same file ID.
  auto absolute = [&](const char *name) {
    llvm::SmallString<256> path(name);
    sm.getFileManager().makeAbsolutePath(path);
    return std::filesystem::path(std::string(path)).lexically_normal();
  };
  auto normalized = absolute(b.getFilename());
  // Each source range has only one file ID. A declaration can cross
  // an #include or a #line directive. If the file changes, use the
  // start position for both ends of the range.
  if (!e.isValid() ||
      (llvm::StringRef(b.getFilename()) != e.getFilename() && normalized != absolute(e.getFilename())) ||
      e.getLine() < b.getLine() || (e.getLine() == b.getLine() && e.getColumn() < b.getColumn()))
    e = b;
  uint32_t file_id = writer.file_id(normalized);
  writer.row(relation, id, file_id, b.getLine(), b.getColumn(), e.getLine(), e.getColumn());
}

// Key an event on its location and configuration-dependent fields.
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
