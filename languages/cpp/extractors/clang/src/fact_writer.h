// All compilation commands in one extraction share a `FactWriter`.
// It assigns IDs and writes the `.facts` files. The `record` function
// removes duplicate rows. The writer sends ranges of consecutive node
// IDs directly to `compilation_node_ranges`.
#pragma once

#include "rel.h"
#include "unit_facts.h"

#include "clang/Basic/FileManager.h"
#include "clang/Basic/SourceManager.h"
#include "clang/Lex/Lexer.h"
#include "llvm/ADT/SmallString.h"
#include "llvm/Support/ErrorHandling.h"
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
  incremental::IdState &ids;
  incremental::UnitFacts *recording = nullptr;
  std::unordered_set<uint32_t> command_files;

  // Reserve `0` for a missing entity. Stop before an ID exceeds the
  // range of the signed `number` type that Soufflé reads from the file.
  uint32_t allocate_id() {
    if (ids.next > incremental::IdState::limit)
      llvm::report_fatal_error("Relic ran out of IDs. Rebuild the database from scratch.");
    return ids.next++;
  }

  std::ofstream &file(const std::string &table) {
    auto it = files.find(table);
    if (it == files.end())
      it = files.emplace(table, std::ofstream(dir + "/" + table + ".facts")).first;
    return it->second;
  }

  // A string constant can contain tabs, NUL bytes or consecutive newlines.
  // Use JSON for `const_values` so Soufflé reads each string as one value.
  // Write the comma between rows only when the next row is ready for disk.
  // If a failed compilation discards that row, an earlier comma would
  // leave an invalid JSON array.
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
    auto [it, inserted] = ids.labels.try_emplace(key);
    if (inserted) {
      it->second = allocate_id();
      if (staging)
        new_labels.push_back(&it->first);
    }
    if (recording)
      recording->label(it->second);
    return it->second;
  }

  uint32_t file_id(const std::filesystem::path &path) {
    std::string filename = path.string();
    // All locations in a file share the same directory path. Record the
    // file and its folders once per command. For example, when two commands
    // read a header, either command must supply the file rows if the other
    // command is removed. Keep the path and the rows together so a failed
    // command can discard both.
    uint32_t id = label("file:" + filename);
    if (!command_files.insert(id).second)
      return id;
    row(Rel::files, id, filename);
    auto folder = path.parent_path();
    auto folder_id = label("folder:" + folder.string());
    row(Rel::folders, folder_id, folder.string());
    row(Rel::file_folders, id, folder_id);

    // Record the directory of an external header. Record parent directories
    // only inside the project. For example, if the root is `/src`, a header
    // in `/src2` adds `/src2` and no link from `/src2` to its parent.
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

  // Both durations stay at zero if Clang fails before the visit to
  // the abstract syntax tree (AST).
  std::chrono::microseconds ast_cpu{}, ast_elapsed{};

  // Give the command a compilation ID and record its arguments before
  // Clang starts. If the command fails, a query can still find the input.
  void begin_compilation(const std::string &path, const std::string &directory, const std::vector<std::string> &args,
                         const std::vector<std::string> &written) {
    ast_cpu = ast_elapsed = {};
    compilation = allocate_id();
    command_files.clear();
    main_file = file_id(path);
    working_dir = directory;
    events.clear();
    nodes.clear();
    for (size_t i = 0; i < args.size(); ++i)
      row(Rel::compilation_args, compilation, i, fact_text(args[i]));

    for (size_t i = 0; i < written.size(); ++i)
      row(Rel::compilation_original_args, compilation, i, fact_text(written[i]));

    // Keep the main file and arguments even if compilation fails.
    // Hold later rows, including preprocessor events, in memory so
    // `end_compilation` can discard them on failure. Once the result is
    // known, `end_compilation` writes the `compilations` row.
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

  // Keep the AST and preprocessor rows if the command succeeds or
  // `--allow-partial` is set. Otherwise, remove the new rows and keys
  // so the next command can record them. Keep the compilation result,
  // diagnostics, source directives and precompiled header records in
  // both cases.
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
      discard_declarations();
      for (auto *key : new_labels)
        ids.labels.erase(*key);
      command_files.clear();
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
    // Keep build and load records with the command. Assign both file
    // IDs after any discard so the writer cannot remove their file rows.
    for (const auto &h : headers)
      row(Rel::precompiled_headers, compilation, file_id(h.artifact), file_id(h.header), h.created ? "build" : "load");
    headers.clear();
    directives.clear();
    diagnostics.clear();
    write_ranges();
  }

  void write_ranges() {
    // A shared header can add thousands of nodes to each command. Store
    // consecutive node IDs in visit order as ranges that include both ends.
    // Start a new range at each gap. An ID in a gap can identify an entity.
    // A reused declaration can also return to a lower node ID. For example,
    // the visits `4, 5, 6, 9` give two rows in `compilation_node_ranges`.
    // The first covers `4` to `6`. The second covers only `9`.
    auto &out = file("compilation_node_ranges");
    for (size_t i = 0; i < nodes.size();) {
      uint32_t first = nodes[i++], last = first;
      while (i < nodes.size() && nodes[i] == last + 1)
        last = nodes[i++];
      out << compilation << '\t' << first << '\t' << last << '\n';
    }
  }

  // Assign an ID to a new node and add the node to the current compilation.
  // Two commands can read the same path. A new visit gets a fresh ID.
  // When `reuse_decl` skips a visit, both commands share the saved node IDs.
  // Entity and type IDs are common to commands that use the same keys.
  uint32_t fresh_id() {
    uint32_t id = allocate_id();
    if (recording)
      recording->node(id);
    nodes.push_back(id);
    return id;
  }

  // Reuse the ID of an identical preprocessor event across commands.
  // For example, the same directive, macro use or comment in a header
  // can occur in several commands. Count the event once per command.
  uint32_t event_id(const std::string &key) {
    auto id = label(key);
    if (events.insert(id).second) {
      if (recording)
        recording->node(id);
      nodes.push_back(id);
    }
    return id;
  }

  // Save the position in `nodes` before visiting a declaration. `finish_decl`
  // keeps all IDs from that position, including IDs for nested declarations.
  // When another command uses the same declaration, `reuse_decl` adds the
  // saved IDs to the new command without a second visit.
  size_t node_count() const { return nodes.size(); }

  // Check whether a previous visit already supplied the declaration.
  // On `true`, skip the visit. On `false`, the key is new. Save `node_count()`,
  // visit the declaration and call `finish_decl` to save its node IDs.
  bool reuse_decl(const std::string &key) {
    auto [it, inserted] = extracted_decls.try_emplace(key);
    if (recording)
      recording->declaration(key, !inserted);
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
    if (recording)
      recording->steps.put(incremental::UnitFacts::End);
    auto &decl = extracted_decls.at(key);
    decl.last_compilation = compilation;
    decl.ids.assign(nodes.begin() + start, nodes.end());
  }

  // Capture a single command from `begin_compilation` through its timing
  // rows. Pass `nullptr` to stop recording before the next command.
  void capture(incremental::UnitFacts *unit) { recording = unit; }

  // Check that the command still visits or reuses each declaration as
  // before. For example, after removing the first command that included
  // a header, Clang must visit the header declarations in the next command.
  // Commit the rows only when all declaration visits still agree.
  bool replay(uint32_t unit, llvm::StringRef steps, llvm::StringRef rows) {
    if (!unit || unit >= ids.next)
      return false;
    compilation = unit;
    nodes.clear();
    std::vector<uint32_t> used;
    if (!restore_nodes(steps, used) || !restore_rows(rows, false)) {
      discard_declarations();
      return false;
    }
    new_decls.clear();
    ids.used.insert(used.begin(), used.end());
    restore_rows(rows, true);
    write_ranges();
    return true;
  }

  // Finish the JSON array even if no command supplied a constant.
  // Check all output streams before the CLI marks the database complete.
  // Save the next available ID for the CLI to put in `relic-db.json`.
  // The value of `next_id` marks where a later extraction can start
  // without assigning an existing ID to a new entity.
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
    state << "{\"next_id\": " << ids.next << "}\n";
    state.close();
    if (!state)
      llvm::errs() << "Cannot finish writing id_state.json\n";
    return state.good();
  }

  FactWriter(std::string d, std::filesystem::path root, incremental::IdState &state)
      : project_root(std::move(root)), dir(std::move(d)), ids(state) {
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
      ids.used.insert(id);
      row(Rel::folders, id, project_root.string());
      row(Rel::project_roots, id);
    }
  }

  // Write the constant as a JSON string. Soufflé expects a symbol even
  // for an integer value. Replace invalid UTF-8 bytes with the replacement
  // character. The original bytes cannot be recovered from the row.
  // For example, `[12,"7",3]` links expression `12` to the value `"7"`
  // and the enclosing function `3`. A file-scope expression uses `0`
  // for the function.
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
    // complete row for duplicates in the same relation. Each caller must
    // remove or escape tabs and line breaks inside a field.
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
  void discard_declarations() {
    for (auto *key : new_decls)
      extracted_decls.erase(*key);
    new_decls.clear();
    nodes.clear();
  }

  // Repeat the visitor's calls to `reuse_decl` and `finish_decl` to
  // rebuild the list of nodes for each declaration. A declaration can
  // contain another declaration. Keep the start of each unfinished list.
  bool restore_nodes(llvm::StringRef steps, std::vector<uint32_t> &used) {
    using namespace incremental;
    Reader in{steps};
    std::vector<std::pair<std::string, size_t>> open;
    while (!in.bytes.empty()) {
      uint32_t step, id;
      llvm::StringRef key;
      if (!in.get(step))
        return false;
      switch (step) {
      case UnitFacts::Label:
      case UnitFacts::Node:
        if (!in.get(id) || !id || id >= ids.next)
          return false;
        if (step == UnitFacts::Label)
          used.push_back(id);
        else
          nodes.push_back(id);
        break;
      case UnitFacts::Begin:
      case UnitFacts::Reuse:
        if (!in.get(key) || reuse_decl(key.str()) != (step == UnitFacts::Reuse))
          return false;
        if (step == UnitFacts::Begin)
          open.emplace_back(key.str(), node_count());
        break;
      case UnitFacts::End:
        if (open.empty())
          return false;
        finish_decl(open.back().first, open.back().second);
        open.pop_back();
        break;
      default:
        return false;
      }
    }
    return open.empty();
  }

  // Check the entire row list before adding a row to the output. This
  // lets Clang replace an unreadable command without leaving partial rows.
  bool restore_rows(llvm::StringRef rows, bool emit) {
    incremental::Reader in{rows};
    while (!in.bytes.empty()) {
      uint32_t relation;
      llvm::StringRef line;
      if (!in.get(relation) || relation >= static_cast<uint32_t>(Rel::count) || !in.get(line))
        return false;
      if (emit)
        record(static_cast<Rel>(relation), line.str());
    }
    return true;
  }

  void record(Rel rel, std::string line) {
    // Save the row before removing duplicates across commands. For example,
    // if two commands emit the same type, either can be its only user later.
    if (recording)
      recording->row(rel, line);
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
  // Hold new rows until `end_compilation` decides which rows to keep.
  bool staging = false;
  // The sets in `seen` and the maps `ids.labels` and `extracted_decls` keep
  // element addresses valid as they grow. Save pointers only to new
  // entries. A failed command can then remove its own rows and keys
  // without losing data from earlier commands.
  std::array<std::vector<const std::string *>, static_cast<size_t>(Rel::count)> pending;
  std::vector<const std::string *> new_labels;
  std::vector<const std::string *> new_decls;

  // Escape field and line separators so a single command argument
  // cannot create another column or row in the fact file. Escape a
  // backslash as `\\` too. That way, the original characters `\t` give
  // `\\t` and a tab gives `\t`.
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

// Find the last byte to include in a source range. A token range ends
// at the start of the last token. For example, Clang points to `1` in
// `123`, but Relic needs the position of `3`. A character range, such as
// a comment, ends one byte after the text. For a macro, measure the
// invocation in the file that uses the macro.
// The last byte belongs to the range. If the end position is invalid,
// use the start position as the end.
inline SourceLocation last_character(SourceManager &sm, const LangOptions &lang, CharSourceRange range) {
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
// Use the absolute path for the filename that Clang reports after `#line`.
// Skip the row if the start position is invalid. By default, `emit_location`
// writes to `locations`. For a macro, `locations` records the full invocation.
// To write a row in `macro_arg_locations`, the caller must first find
// the file positions inside the argument and pass that range here.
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
  // an `#include` or a `#line` directive. Use the start position for both
  // ends if the end is invalid, in another file or before the start.
  if (!e.isValid() ||
      (llvm::StringRef(b.getFilename()) != e.getFilename() && normalized != absolute(e.getFilename())) ||
      e.getLine() < b.getLine() || (e.getLine() == b.getLine() && e.getColumn() < b.getColumn()))
    e = b;
  uint32_t file_id = writer.file_id(normalized);
  writer.row(relation, id, file_id, b.getLine(), b.getColumn(), e.getLine(), e.getColumn(), details...);
}

// Identify a preprocessor event by kind, presumed position and details.
// Include details that can change with compiler options. Two commands
// can process the same directive at the same position with different
// results. A `#line` directive can give two physical positions the same
// presumed position. Matching kinds and details then give the same ID.
// Queries that group by ID see one event. An invalid position gives `0`.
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
