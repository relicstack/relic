// `PPTracer` records preprocessor events and reads the source files.
// The source files also contain comments and directives that Clang
// can skip during preprocessing.
#pragma once

#include "fact_writer.h"
#include "util.h"

#include "clang/Basic/SourceManager.h"
#include "clang/Basic/SourceManagerInternals.h"
#include "clang/Lex/Lexer.h"
#include "clang/Lex/MacroArgs.h"
#include "clang/Lex/MacroInfo.h"
#include "clang/Lex/PPCallbacks.h"
#include "clang/Lex/Preprocessor.h"
#include "clang/Lex/TokenConcatenation.h"
#include "clang/Lex/VariadicMacroSupport.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/SmallString.h"
#include "llvm/ADT/SmallVector.h"
#include <algorithm>
#include <cstdint>
#include <filesystem>
#include <iterator>
#include <optional>
#include <sstream>
#include <string>
#include <vector>

using namespace clang;

class PPTracer : public PPCallbacks {
  FactWriter &writer;
  SourceManager &sm;
  const LangOptions &lang_opts;
  Preprocessor &pp;
  TokenConcatenation concat{pp};

  // After an invalid `#ifdef`, Clang can report `#else` and `#endif`
  // without reporting the `#ifdef`. Relic keeps the rows if the user
  // selects `--allow-partial`. Identify each block by the position of
  // its opening directive. Otherwise, a directive in the invalid block
  // could change the enclosing block.
  struct Conditional {
    uint32_t opener = 0;
    bool branch_selected = false;
    SourceLocation parent;
  };
  llvm::DenseMap<SourceLocation, Conditional> conditionals;
  struct Region {
    unsigned offset;
    SourceLocation opener;
  };
  llvm::DenseMap<FileID, std::vector<Region>> regions;

  // A skipped range can arrive after Clang closes the block. For example,
  // after `#if 1` the skipped range can start at `#elif 0` and include `#else`.
  // Save the opening directive ID before `Endif` removes the block so the
  // later rows in `preproc_conds` can still identify the opening directive.
  SourceLocation skipped_elif;
  uint32_t skipped_opener = 0;

  struct Lines {
    unsigned code = 0;
    unsigned comments = 0;
  };
  llvm::DenseMap<FileID, std::vector<Lines>> line_totals;

  // Read the token after `#include` as a header name. For example, the two
  // slashes in `#include <sys//types.h>` belong to the path. Restore the
  // normal lexer mode after the header name.
  class LineLexer : public Lexer {
  public:
    using Lexer::Lexer;
    void read(Token &tok, bool filename) {
      ParsingFilename = filename;
      LexFromRawLexer(tok);
      ParsingFilename = false;
    }
  };

  // Keep the offset of each documentation comment. Clang can group
  // adjacent `///` lines into one block. Relic gives each line a comment ID.
  llvm::DenseMap<FileID, std::vector<std::pair<unsigned, uint32_t>>> comments;
  // The GCC `noreturn` attribute changes the function type. Clang can
  // omit the `Attr` node. Save `name` at the attribute token and `following`
  // at the first token after a bracketed attribute list. Save the last
  // declaration separator in `comma` and the enclosing opening brace in
  // `brace`. The visitor uses these positions to exclude attributes of
  // other functions and fields. In `void f(void), g(void) __attribute__((noreturn));`,
  // the comma separates the functions. The trailing attribute belongs to `g`.
  struct NoreturnSite {
    SourceLocation name, following, comma, brace;
  };
  std::vector<NoreturnSite> noreturn_tokens;
  // Keep the end of each macro that supplies `__attribute__` or
  // `__declspec`. The visitor can skip the invocation when it looks for
  // a documentation comment after a field.
  llvm::DenseMap<SourceLocation, SourceLocation> attribute_macros;
  unsigned bracket_depth = 0;
  // Count names that still need the token after a bracketed list.
  // The flag `using_gnu` applies the GNU namespace to the entire list.
  size_t pending_sites = 0;
  bool left_bracket = false, using_gnu = false;
  // Find commas between declarations such as `int a, b;`. Clang can omit
  // the comma from the source range of each variable. Ignore commas in
  // parameter lists, attribute arguments and nested type definitions.
  // The last declaration separator tells the visitor which function
  // has a trailing attribute.
  struct Scope {
    SourceLocation comma, brace;
    unsigned parens = 0;
  };
  std::vector<Scope> scopes{Scope{}};
  unsigned attribute_depth = 0;
  unsigned name_depth = 0;
  bool gnu_namespace = false, gnu_scope = false;
  bool attribute_name = false;
  std::vector<FileID> project_files;
  unsigned header_position = 0;
  llvm::DenseMap<FileID, std::vector<SourceRange>> skipped_ranges;

public:
  PPTracer(FactWriter &w, SourceManager &sm, const LangOptions &lang_opts, Preprocessor &pp)
      : writer(w), sm(sm), lang_opts(lang_opts), pp(pp) {
    // Save the positions and spellings of macro tokens for
    // `macro_token_spellings`. Skip annotations and locations outside
    // the project. The visitor also needs the positions in type operands.
    // With `#define Q const`, Clang keeps `const` for the cast `(Q int)x`
    // but can omit the position of `Q`. The saved token identifies `Q`.
    // Ordinary tokens need no copy.
    pp.setTokenWatcher([this](const Token &token) {
      attribute_token(token);
      auto loc = token.getLocation();
      if (loc.isMacroID() && !token.isAnnotation() && !skip_location(loc)) {
        macro_tokens.push_back(loc);
        spellings.push_back(flatten_ws(Lexer::getSpelling(token, this->sm, this->lang_opts)));
      }
    });
  }

  // Find `noreturn` attributes and the surrounding commas and braces
  // so the visitor can match each attribute to its declaration. Check
  // `__attribute__((noreturn))`, `__declspec(noreturn)`, `[[gnu::noreturn]]`
  // and `[[using gnu: noreturn]]`.
  //
  // In `__attribute__((cold, noreturn))`, `name_depth` is `2`. At that
  // depth the second opening parenthesis and the comma each introduce
  // a name. In `aligned(noreturn)`, `noreturn` is an argument to `aligned`.
  // For bracketed lists, `bracket_depth` tracks nesting. Accept the GNU
  // namespace on the name or on the whole list. Standard `[[noreturn]]`
  // has its own attribute node. A name inside `__declspec` has depth `1`.
  void attribute_token(const Token &token) {
    auto name = token.is(tok::identifier) ? token.getIdentifierInfo()->getName() : StringRef();
    if (token.is(tok::l_brace))
      scopes.push_back({{}, token.getLocation()});
    else if (token.is(tok::r_brace) && scopes.size() > 1)
      scopes.pop_back();
    auto &scope = scopes.back();
    if (token.is(tok::l_paren))
      ++scope.parens;
    else if (token.is(tok::r_paren) && scope.parens)
      --scope.parens;
    else if (token.is(tok::comma) && !scope.parens && !bracket_depth)
      scope.comma = token.getLocation();

    // Find the declaration after a sequence of attribute lists. For example,
    // the range of `[[gnu::noreturn]] void stop();` can start at `void`.
    // Save the first token after the last list to identify the declaration.
    if (token.is(tok::l_square)) {
      if (bracket_depth)
        ++bracket_depth;
      else if (left_bracket)
        bracket_depth = 2;
    } else if (bracket_depth) {
      if (token.is(tok::r_square) && !--bracket_depth)
        using_gnu = false;
      if (gnu_namespace && token.is(tok::colon))
        using_gnu = true;
    } else if (pending_sites) {
      while (pending_sites)
        noreturn_tokens[noreturn_tokens.size() - pending_sites--].following = token.getLocation();
    }
    left_bracket = token.is(tok::l_square);
    if ((attribute_name || (name_depth == 1 && attribute_depth == 1) ||
         (bracket_depth == 2 && (gnu_scope || using_gnu) && !scope.parens)) &&
        (name == "noreturn" || name == "__noreturn__")) {
      noreturn_tokens.push_back({token.getLocation(), {}, scope.comma, scope.brace});
      if (bracket_depth)
        ++pending_sites;
    }
    gnu_scope = gnu_namespace && token.is(tok::coloncolon);
    gnu_namespace = name == "gnu" || name == "__gnu__";
    attribute_name = false;
    if (token.isOneOf(tok::kw___attribute, tok::kw___declspec)) {
      if (token.getLocation().isMacroID()) {
        auto range = sm.getExpansionRange(token.getLocation());
        attribute_macros[range.getBegin()] = range.getEnd();
      }
      name_depth = token.is(tok::kw___attribute) ? 2 : 1;
      attribute_depth = 0;
    } else if (name_depth) {
      if (token.is(tok::l_paren))
        attribute_name = ++attribute_depth == name_depth;
      else if (token.is(tok::comma))
        attribute_name = attribute_depth == name_depth;
      else if (token.is(tok::r_paren) && attribute_depth && !--attribute_depth)
        name_depth = 0;
    }
  }

  SourceLocation attribute_macro_end(SourceLocation begin) const { return attribute_macros.lookup(begin); }

  llvm::ArrayRef<NoreturnSite> noreturn_sites() const { return noreturn_tokens; }

  bool skip_location(SourceLocation loc) {
    return loc.isInvalid() || sm.isWrittenInBuiltinFile(loc) || sm.isWrittenInCommandLineFile(loc) ||
           !in_project(loc, sm);
  }

  void emit_location(uint32_t id, SourceRange r) {
    ::emit_location(writer, sm, lang_opts, id, CharSourceRange::getTokenRange(r));
  }

  static std::string macro_name(const Token &tok) {
    return tok.getIdentifierInfo() ? tok.getIdentifierInfo()->getName().str() : "";
  }

  std::string cond_text(SourceRange r) {
    return flatten_ws(Lexer::getSourceText(CharSourceRange::getTokenRange(r), sm, lang_opts));
  }

  // Classify a preprocessor condition for `preproc_conds`. Use `1` for a
  // selected branch and `0` for a condition that evaluated to `false`.
  // Use `-1` if the preprocessor did not evaluate the condition.
  static int cond_taken(ConditionValueKind cvk) { return cvk == CVK_True ? 1 : cvk == CVK_False ? 0 : -1; }

  // Test whether the macro definition selects the branch. For `#ifdef` and
  // `#elifdef`, return `1` if the macro exists. For `#ifndef` and `#elifndef`,
  // return `1` if the macro does not exist. Otherwise, return `0`.
  static int def_taken(const MacroDefinition &MD, bool want_defined) {
    return (MD.getMacroInfo() != nullptr) == want_defined ? 1 : 0;
  }

  // Distinguish events at the same position in different compilations.
  // Include the fields that can change with the build options. Callers
  // must replace tabs and line breaks in argument text because `loc_id`
  // uses tabs to separate fields in the key.
  template <class... Fields> uint32_t loc_id(const char *kind, SourceLocation loc, const Fields &...fields) {
    std::ostringstream details;
    ((details << fields << '\t'), ...);
    return loc_key_id(writer, sm, kind, loc, details.str());
  }

  uint32_t macro_def_id(SourceLocation defloc) { return loc_id("macrodef", defloc); }

  void MacroDefined(const Token &tok, const MacroDirective *md) override {
    const MacroInfo *mi = md->getMacroInfo();
    SourceLocation loc = mi->getDefinitionLoc();
    if (mi->isBuiltinMacro() || skip_location(loc))
      return;

    uint32_t mid = macro_def_id(loc);
    if (!mid)
      return;
    auto name = tok.getIdentifierInfo()->getName().str();
    auto kind = mi->isFunctionLike() ? "function" : "object";
    std::string body;
    // Clang removes line continuations from replacement tokens. Separate
    // the tokens without adding spaces inside names or string literals.
    for (const Token &token : mi->tokens()) {
      if (!body.empty() && token.hasLeadingSpace())
        body += ' ';
      body += pp.getSpelling(token);
    }
    // The definition location points to the macro name after `#define`.
    SourceLocation begin = loc;
    if (auto define = Lexer::findPreviousToken(loc, sm, lang_opts, false)) {
      auto hash = Lexer::findPreviousToken(define->getLocation(), sm, lang_opts, false);
      if (hash && hash->is(tok::hash))
        begin = hash->getLocation();
    }
    SourceLocation end = mi->getDefinitionEndLoc();
    // Include all physical lines of the last token. A backslash can
    // continue the token on the next line.
    if (!mi->tokens().empty())
      end = mi->tokens().back().getLocation();
    emit_location(mid, SourceRange(begin, end));
    writer.row(Rel::macros, mid, name, kind, flatten_ws(body));
  }

  void InclusionDirective(SourceLocation HashLoc, const Token &IncludeTok, StringRef FileName, bool IsAngled,
                          CharSourceRange FilenameRange, OptionalFileEntryRef File, StringRef SearchPath,
                          StringRef RelativePath, const Module *SuggestedModule, bool ModuleImported,
                          SrcMgr::CharacteristicKind FileType) override {
    if (skip_location(HashLoc))
      return;
    std::string included_path;
    if (File) {
      llvm::SmallString<256> p(File->getName());
      sm.getFileManager().makeAbsolutePath(p);
      included_path = std::filesystem::path(std::string(p)).lexically_normal().string();
    }
    uint32_t id = loc_id("include", HashLoc, flatten_ws(FileName), IsAngled, included_path);
    if (!id)
      return;
    bool is_next = IncludeTok.getIdentifierInfo() && IncludeTok.getIdentifierInfo()->getName() == "include_next";
    emit_location(id, HashLoc);
    // Give even an empty header a file ID. A query can then join `includes`
    // to `files` by path. A missing header has no target file to register.
    if (!included_path.empty())
      writer.file_id(included_path);
    writer.row(Rel::includes, id, flatten_ws(FileName), IsAngled ? 1 : 0, included_path, is_next ? 1 : 0);
  }

  // Record one conditional directive. Return the directive ID or `0` if
  // Relic did not record the directive. Use `opens_id` to link each `#elif`,
  // `#else` and `#endif` to the opening directive. Use `0` for an opening
  // directive or when the opening directive has no ID.
  //
  // The `taken` column in `preproc_conds` has three values. Use `1` for a
  // selected branch and `0` for a rejected branch. Use `-1` for a condition
  // that the preprocessor did not evaluate and for `#endif`. For example,
  // after `#if 1` the matching `#else` has `0`. An entire nested block in
  // that inactive branch has `-1` on every directive, including its `#else`.
  uint32_t emit_cond(SourceLocation loc, const char *kind, const std::string &condition, uint32_t opens_id, int taken) {
    if (skip_location(loc))
      return 0;
    uint32_t id = loc_id("ppcond", loc, kind, condition, opens_id, taken);
    if (id) {
      emit_location(id, loc);
      writer.row(Rel::preproc_conds, id, kind, condition, opens_id, taken);
    }
    return id;
  }

  // Find the condition around a token so a tag can keep its type ID
  // when a build omits an optional declarator. Only one branch of each
  // condition supplies tokens to the AST. Its opening directive suffices
  // to identify the branch within one reading of the file.
  SourceLocation conditional_region(SourceLocation loc) const {
    while (loc.isValid()) {
      auto [file, offset] = sm.getDecomposedExpansionLoc(loc);
      if (auto it = regions.find(file); it != regions.end()) {
        const auto &changes = it->second;
        // Use the last change before the token. For the opening
        // directive itself, this gives the enclosing condition.
        auto next = std::lower_bound(changes.begin(), changes.end(), offset,
                                     [](const Region &region, unsigned pos) { return region.offset < pos; });
        if (next != changes.begin() && std::prev(next)->opener.isValid())
          return std::prev(next)->opener;
      }
      // Outside a local condition, a header inherits the condition
      // around its `#include`, even through other headers.
      loc = sm.getIncludeLoc(file);
    }
    return {};
  }

  void open_cond(SourceLocation loc, const char *kind, const std::string &condition, int taken) {
    // Keep the condition result even if the `#if` lies outside the project.
    // A `#line` directive can give the matching `#else` a path in the project.
    auto [file, offset] = sm.getDecomposedLoc(loc);
    auto &changes = regions[file];
    auto parent = changes.empty() ? SourceLocation() : changes.back().opener;
    changes.push_back({offset, loc});
    conditionals[loc] = {emit_cond(loc, kind, condition, 0, taken), taken == 1, parent};
  }

  void emit_branch(SourceLocation loc, SourceLocation if_loc, const char *kind, const std::string &condition,
                   int taken) {
    auto &block = conditionals[if_loc];
    if (taken == 1)
      block.branch_selected = true;
    emit_cond(loc, kind, condition, block.opener, taken);
  }

  // Save the first skipped `#elif` and the opening directive. Read all
  // skipped conditions together from the source. The callback range
  // can include a comment after the first condition. Reading the source
  // later lets Relic separate the condition from the comment.
  void remember_skipped_elif(SourceLocation loc, SourceLocation if_loc) {
    skipped_elif = loc;
    skipped_opener = conditionals.lookup(if_loc).opener;
  }

  // Find the opening `#if` on the file lexer's stack. Clang omits the
  // opening location from callbacks for an evaluated `#elifdef` or `#elifndef`.
  SourceLocation current_opener() const {
    auto *lexer = pp.getCurrentFileLexer();
    if (!lexer || lexer->conditional_begin() == lexer->conditional_end())
      return {};
    return (lexer->conditional_end() - 1)->IfLoc;
  }

  void Ifdef(SourceLocation Loc, const Token &MacroNameTok, const MacroDefinition &MD) override {
    open_cond(Loc, "ifdef", macro_name(MacroNameTok), def_taken(MD, true));
    emit_macro_ref(MacroNameTok, MD);
  }

  void Ifndef(SourceLocation Loc, const Token &MacroNameTok, const MacroDefinition &MD) override {
    open_cond(Loc, "ifndef", macro_name(MacroNameTok), def_taken(MD, false));
    emit_macro_ref(MacroNameTok, MD);
  }

  void Defined(const Token &MacroNameTok, const MacroDefinition &MD, SourceRange) override {
    emit_macro_ref(MacroNameTok, MD);
  }

  void If(SourceLocation Loc, SourceRange ConditionRange, ConditionValueKind CVK) override {
    open_cond(Loc, "if", cond_text(ConditionRange), cond_taken(CVK));
  }

  void Elif(SourceLocation Loc, SourceRange ConditionRange, ConditionValueKind CVK, SourceLocation IfLoc) override {
    if (CVK == CVK_NotEvaluated)
      remember_skipped_elif(Loc, IfLoc);
    else
      emit_branch(Loc, IfLoc, "elif", cond_text(ConditionRange), cond_taken(CVK));
  }

  void Elifdef(SourceLocation Loc, const Token &MacroNameTok, const MacroDefinition &MD) override {
    emit_branch(Loc, current_opener(), "elifdef", macro_name(MacroNameTok), def_taken(MD, true));
    emit_macro_ref(MacroNameTok, MD);
  }

  void Elifdef(SourceLocation Loc, SourceRange, SourceLocation IfLoc) override { remember_skipped_elif(Loc, IfLoc); }

  void Elifndef(SourceLocation Loc, const Token &MacroNameTok, const MacroDefinition &MD) override {
    emit_branch(Loc, current_opener(), "elifndef", macro_name(MacroNameTok), def_taken(MD, false));
    emit_macro_ref(MacroNameTok, MD);
  }

  void Elifndef(SourceLocation Loc, SourceRange, SourceLocation IfLoc) override { remember_skipped_elif(Loc, IfLoc); }

  // Record whether `#else` selects the active branch. For example, in a
  // block with `#if 0`, `#elif 1` and `#else`, the preprocessor selects `#elif`.
  // Clang still reports `#else`. Check the earlier branches before
  // marking `#else` as active.
  void Else(SourceLocation Loc, SourceLocation IfLoc) override {
    int taken = conditionals[IfLoc].branch_selected ? 0 : 1;
    emit_branch(Loc, IfLoc, "else", "", taken);
  }

  void Endif(SourceLocation Loc, SourceLocation IfLoc) override {
    auto block = conditionals.lookup(IfLoc);
    emit_cond(Loc, "endif", "", block.opener, -1);
    // An invalid `#ifdef` can have no entry. Keep the outer condition
    // active until its own `#endif`.
    auto [file, offset] = sm.getDecomposedLoc(Loc);
    auto &changes = regions[file];
    if (!changes.empty() && changes.back().opener == IfLoc)
      changes.push_back({offset, block.parent});
    conditionals.erase(IfLoc);
  }

  // Read a skipped condition for `preproc_conds` without evaluating the
  // expression or expanding macros. Include continuation lines. For an
  // expression, `cond_text` replaces tabs and line breaks with spaces.
  // The backslash that continues the line remains in the text.
  std::string skipped_condition(Lexer &lexer, const std::string &kind) {
    Token first;
    lexer.LexFromRawLexer(first);
    if (first.isOneOf(tok::eod, tok::eof))
      return "";
    // Read one macro name for `#ifdef` and related directives. A backslash
    // can continue the name on the next line.
    if (kind != "if" && kind != "elif")
      return first.is(tok::raw_identifier) ? Lexer::getSpelling(first, sm, lang_opts) : "";

    SourceRange range(first.getLocation());
    Token tok;
    for (;;) {
      lexer.LexFromRawLexer(tok);
      if (tok.isOneOf(tok::eod, tok::eof))
        break;
      range.setEnd(tok.getLocation());
    }
    return cond_text(range);
  }

  bool is_skipped(FileID file, SourceLocation loc) {
    // Exclude the end position. After a successful `#elif`, the end position
    // can be the first byte of active code.
    for (auto range : skipped_ranges[file])
      if (range.getBegin() <= loc && loc < range.getEnd())
        return true;
    return false;
  }

  // Count lines and record `comments`, including those in skipped branches.
  // Save documentation offsets so `bind_comment` can find each comment.
  // A line with code and a comment contributes to both counts. Save the
  // running totals so each declaration can use the same scan of the file.
  const std::vector<Lines> &count_lines(FileID file) {
    auto buf = sm.getBufferDataOrNone(file);
    if (!buf) {
      static const std::vector<Lines> empty;
      return empty;
    }
    // A header can have different `#line` mappings in two inclusions.
    // Keep the comment positions and skipped ranges for each inclusion
    // together to avoid applying one mapping to the other inclusion.
    auto &lines = line_totals[file];
    if (!lines.empty())
      return lines;
    unsigned last = buf->empty() ? 0 : sm.getLineNumber(file, buf->size() - 1);
    lines.resize(last + 1);
    auto start = sm.getLocForStartOfFile(file);
    auto &sites = comments[file];
    LineLexer lexer(start, lang_opts, buf->begin(), buf->begin(), buf->end());
    lexer.SetCommentRetentionState(true);
    Token tok;
    bool directive = false, filename = false, pragma = false;
    bool condition = false, header_test = false;
    for (;;) {
      lexer.read(tok, filename);
      if (tok.is(tok::eof))
        break;
      unsigned offset = sm.getFileOffset(tok.getLocation());
      if (!tok.getLength())
        continue;
      if (tok.isAtStartOfLine())
        directive = filename = pragma = condition = header_test = false;
      unsigned limit = offset + tok.getLength();
      if (tok.is(tok::comment)) {
        // Read comments in the source file, including comments under `#if 0`.
        // The preprocessor skips inactive code. Keep the comment tokens out
        // of the parser.
        auto begin = tok.getLocation();
        auto range = CharSourceRange::getCharRange(begin, begin.getLocWithOffset(tok.getLength()));
        if (auto id = skip_location(begin) ? 0 : loc_key_id(writer, sm, "comment", begin)) {
          auto text = flatten_ws(buf->substr(offset, tok.getLength()));
          ::emit_location(writer, sm, lang_opts, id, range);
          writer.row(Rel::comments, id, text, comment_kind(text));
          // With `-fparse-all-comments`, Clang can combine ordinary comments and
          // documentation in one `RawComment`. Link only the documentation tokens
          // to the declaration.
          if (StringRef(comment_kind(text)) == "doc")
            sites.emplace_back(offset, id);
        }
      } else {
        auto word = (directive || pragma || condition) && tok.is(tok::raw_identifier)
                        ? Lexer::getSpelling(tok, sm, lang_opts)
                        : "";
        filename = directive && (word == "include" || word == "include_next" || word == "import" || word == "embed");
        // Read the file name in `#if __has_include(<...>)` as a header name too.
        if (directive)
          condition = word == "if" || word == "elif";
        if (header_test && tok.is(tok::l_paren))
          filename = true;
        header_test = condition && (word == "__has_include" || word == "__has_include_next" || word == "__has_embed");
        // A diagnostic message or a `#pragma mark` title can contain `/*` as
        // ordinary text. Skip the message so the lexer reads the next line.
        if (((directive && (word == "warning" || word == "error")) || (pragma && word == "mark")) &&
            !is_skipped(file, tok.getLocation())) {
          lexer.setParsingPreprocessorDirective(true);
          lexer.ReadToEndOfLine();
          limit = std::max(limit, sm.getFileOffset(lexer.getSourceLocation()) - 1);
        }
        pragma = directive && word == "pragma";
        directive = tok.is(tok::hash) && tok.isAtStartOfLine();
      }
      auto end = sm.getLineNumber(file, limit - 1);
      for (auto i = sm.getLineNumber(file, offset); i <= end && i <= last; ++i) {
        if (tok.is(tok::comment))
          lines[i].comments = 1;
        else
          lines[i].code = 1;
      }
    }
    for (unsigned i = 1; i <= last; ++i) {
      lines[i].comments += lines[i - 1].comments;
      lines[i].code += lines[i - 1].code;
    }
    llvm::SmallString<256> path(sm.getFilename(start));
    sm.getFileManager().makeAbsolutePath(path);
    auto id = writer.file_id(std::filesystem::path(std::string(path)).lexically_normal());
    writer.row(Rel::line_counts, id, last, lines.back().code, lines.back().comments);
    return lines;
  }

  void bind_comment(SourceRange range, uint32_t entity) {
    if (range.isInvalid() || skip_location(range.getBegin()))
      return;
    auto [file, first] = sm.getDecomposedLoc(range.getBegin());
    auto buf = sm.getBufferDataOrNone(file);
    if (!buf || !sm.isWrittenInSameFile(range.getBegin(), range.getEnd()))
      return;
    count_lines(file);
    auto &sites = comments[file];
    auto it = std::lower_bound(sites.begin(), sites.end(), first,
                               [](auto site, unsigned offset) { return site.first < offset; });
    for (; it != sites.end() && it->first < sm.getFileOffset(range.getEnd()); ++it)
      writer.row(Rel::comment_binding, it->second, entity);
  }

  void declaration_lines(uint32_t id, const Decl *decl) {
    auto begin = sm.getExpansionLoc(decl->getBeginLoc());
    auto end = last_character(sm, lang_opts, CharSourceRange::getTokenRange(decl->getSourceRange()));
    if (begin.isInvalid() || end.isInvalid() || !sm.isWrittenInSameFile(begin, end) || skip_location(begin))
      return;
    auto file = sm.getFileID(begin);
    if (!sm.getFileEntryRefForID(file))
      return;
    auto &lines = count_lines(file);
    unsigned first = sm.getSpellingLineNumber(begin);
    unsigned last = sm.getSpellingLineNumber(end);
    if (!first || last < first || last >= lines.size())
      return;
    writer.row(Rel::line_counts, id, last - first + 1, lines[last].code - lines[first - 1].code,
               lines[last].comments - lines[first - 1].comments);
  }

  void LexedFileChanged(FileID file, LexedFileChangeReason reason, SrcMgr::CharacteristicKind, FileID,
                        SourceLocation) override {
    if (reason != LexedFileChangeReason::EnterFile || file.isInvalid() || !sm.getFileEntryRefForID(file))
      return;
    auto start = sm.getLocForStartOfFile(file);
    if (skip_location(start))
      return;
    project_files.push_back(file);

    // Count each time the preprocessor starts to read a project header.
    // For example, two directives can name the same header. If the
    // compiler skips the second read because of an include guard,
    // `includes` has two rows and `header_entries` has one.
    if (file != sm.getMainFileID()) {
      llvm::SmallString<256> path(sm.getFilename(start));
      sm.getFileManager().makeAbsolutePath(path);
      auto id = writer.file_id(std::filesystem::path(std::string(path)).lexically_normal());
      writer.row(Rel::header_entries, writer.compilation_id(), header_position++, id);
    }
  }

  // Record `#error`, `#warning` and `#line` from the source file, including
  // inactive branches. For example, Clang issues no diagnostic for
  // `#warning` under `#if 0`. Use the raw lexer to skip `#` characters
  // inside strings and comments. Skip `#pragma` here because
  // `PragmaDirective` handles active pragmas. Use physical positions
  // in `directives`. The positions in `locations` can change after `#line`.
  void read_directives(FileID file) {
    auto buf = sm.getBufferDataOrNone(file);
    if (!buf)
      return;
    auto start = sm.getLocForStartOfFile(file);
    llvm::SmallString<256> path(sm.getFilename(start));
    sm.getFileManager().makeAbsolutePath(path);
    auto physical = std::filesystem::path(std::string(path)).lexically_normal();
    Lexer lexer(start, lang_opts, buf->begin(), buf->begin(), buf->end());
    Token tok;
    for (;;) {
      lexer.LexFromRawLexer(tok);
      if (tok.is(tok::eof))
        break;
      if (tok.isNot(tok::hash) || !tok.isAtStartOfLine())
        continue;
      auto hash = tok.getLocation();
      lexer.setParsingPreprocessorDirective(true);
      lexer.LexFromRawLexer(tok);
      if (tok.isNot(tok::raw_identifier))
        continue;
      auto name = Lexer::getSpelling(tok, sm, lang_opts);
      if (name != "error" && name != "warning" && name != "line" && name != "pragma")
        continue;
      bool skipped = is_skipped(file, hash);
      if (name == "pragma") {
        // A `#pragma mark` title ends at the end of the line. An opening `/*`
        // in the title must not hide a directive on the next line.
        if (!skipped) {
          lexer.LexFromRawLexer(tok);
          if (tok.is(tok::raw_identifier) && Lexer::getSpelling(tok, sm, lang_opts) == "mark")
            lexer.ReadToEndOfLine();
        }
        continue;
      }
      llvm::SmallString<128> text;
      if (!skipped && name != "line") {
        // Read the rest of an active `#error` or `#warning` as a message.
        // For example, the apostrophe in `#warning don't use x` is ordinary text.
        lexer.ReadToEndOfLine(&text);
      } else {
        // A comment in a `#line` directive or a skipped branch can continue
        // on the next line. Read the full comment before looking for another `#`.
        auto first = sm.getFileOffset(lexer.getSourceLocation());
        do {
          lexer.LexFromRawLexer(tok);
        } while (!tok.isOneOf(tok::eod, tok::eof));
        auto last = sm.getFileOffset(tok.getLocation());
        while (first < last) {
          auto ch = Lexer::getCharAndSizeNoWarn(buf->data() + first, lang_opts);
          first += ch.Size;
          if (first <= last)
            text.push_back(ch.Char);
        }
      }

      // Read the requested number from Clang's line table. A final
      // `#line 52` can still have a mapping even if no source text
      // follows the directive. Record that number and the reported
      // file name in `line_directives`.
      std::optional<unsigned> next_line;
      std::string next_file;
      if (name == "line" && !skipped && sm.getSLocEntry(file).getFile().hasLineDirectives()) {
        auto after = lexer.getSourceLocation();
        auto *entry = sm.getLineTable().FindNearestLineEntry(file, sm.getFileOffset(after));
        if (entry && entry->FileOffset > sm.getFileOffset(hash)) {
          auto pos = sm.getPresumedLoc(after);
          if (pos.isValid()) {
            next_line = entry->LineNo;
            next_file = flatten_ws(pos.getFilename());
          }
        }
      }
      writer.directive(physical, sm.getSpellingLineNumber(hash), sm.getSpellingColumnNumber(hash), name,
                       flatten_ws(StringRef(text).trim()), skipped, next_line, next_file);
    }
  }

  void SourceRangeSkipped(SourceRange range, SourceLocation end) override {
    SourceLocation begin = range.getBegin();
    if (begin.isValid() && range.getEnd().isValid() && sm.isWrittenInSameFile(begin, range.getEnd()))
      skipped_ranges[sm.getFileID(begin)].push_back(range);
    if (skip_location(begin) || end.isInvalid() || !sm.isWrittenInSameFile(begin, end))
      return;
    auto [file, offset] = sm.getDecomposedLoc(begin);
    auto buffer = sm.getBufferDataOrNone(file);
    if (!buffer)
      return;

    // If the skipped range starts at an unevaluated `#elif`, read all
    // remaining branches. For other ranges, Clang already reported the
    // directives at the current level. Read nested blocks in inactive code
    // because Clang gives no callbacks for those blocks.
    Lexer lexer(sm.getLocForStartOfFile(file), lang_opts, buffer->begin(), buffer->begin() + offset, buffer->end());
    std::vector<uint32_t> nested;
    bool after_elif = false;
    Token tok;
    while (true) {
      lexer.LexFromRawLexer(tok);
      if (tok.is(tok::eof) || tok.getLocation() >= end)
        break;
      if (tok.isNot(tok::hash) || !tok.isAtStartOfLine())
        continue;
      bool first = tok.getLocation() == begin;
      lexer.setParsingPreprocessorDirective(true);
      lexer.LexFromRawLexer(tok);
      SourceLocation loc = tok.getLocation();
      if (loc >= end)
        break;
      if (tok.isNot(tok::raw_identifier))
        continue;
      if (first) {
        after_elif = loc == skipped_elif;
        if (!after_elif)
          continue;
      }
      std::string name = Lexer::getSpelling(tok, sm, lang_opts);
      if (name == "if" || name == "ifdef" || name == "ifndef") {
        nested.push_back(emit_cond(loc, name.c_str(), skipped_condition(lexer, name), 0, -1));
      } else if (name == "endif" && !nested.empty()) {
        emit_cond(loc, "endif", "", nested.back(), -1);
        nested.pop_back();
      } else if (after_elif || !nested.empty()) {
        uint32_t opener = nested.empty() ? skipped_opener : nested.back();
        if (name == "else")
          emit_cond(loc, "else", "", opener, nested.empty() ? 0 : -1);
        else if (name == "elif" || name == "elifdef" || name == "elifndef")
          emit_cond(loc, name.c_str(), skipped_condition(lexer, name), opener, -1);
      }
    }
  }

  // Record a macro name that the preprocessor tests without expansion.
  // Use `"reference"` in `macro_uses` for `#ifdef`, `#ifndef`, `#elifdef`,
  // `#elifndef` and `defined`. Use a definition ID of `0` for a name with
  // no definition or a definition outside the project. Skip built-ins.
  void emit_macro_ref(const Token &tok, const MacroDefinition &MD) {
    SourceLocation loc = tok.getLocation();
    const MacroInfo *mi = MD.getMacroInfo();
    if ((mi && mi->isBuiltinMacro()) || skip_location(loc))
      return;
    uint32_t def_id = (mi && !skip_location(mi->getDefinitionLoc())) ? macro_def_id(mi->getDefinitionLoc()) : 0;
    uint32_t use_id = loc_id("macrouse", loc, macro_name(tok), def_id, "reference");
    if (!use_id)
      return;
    emit_location(use_id, loc);
    writer.row(Rel::macro_uses, use_id, macro_name(tok), def_id, "reference");
  }

  std::string unexpanded_argument(const Token *first, unsigned len) {
    // Preserve comments and spaces between the first and last tokens
    // when the source contains the full argument. For example, use
    // `#define PASS(x) B(x)`, `#define B(x) x` and `#define NUM 3`.
    // In `PASS(NUM)`, `macro_args_pre` records `"NUM"` for `PASS` and
    // `"3"` for `B` because `PASS` expands the argument first. For
    // `PASS(NUM /* limit */ + 1)`, the row for `PASS` still contains
    // `"NUM /* limit */ + 1"`.
    if (std::all_of(first, first + len, [](const Token &t) { return t.getLocation().isFileID(); })) {
      SourceRange r(first[0].getLocation(), first[len - 1].getLocation());
      auto text = Lexer::getSourceText(CharSourceRange::getTokenRange(r), sm, lang_opts);
      if (!text.empty())
        return flatten_ws(text);
    }

    // A nested argument can combine tokens from the definition and the
    // caller. With `#define SIGN(x) B(-x)` and `#define B(x) x`, `SIGN(-1)`
    // passes `- -1` to `B`. Keep the space so the two minus signs cannot
    // form the `--` operator.
    std::string text;
    Token missing;
    missing.startToken();
    for (unsigned i = 0; i < len; ++i) {
      const Token &tok = first[i];
      if (i && (tok.hasLeadingSpace() || tok.isAtStartOfLine() ||
                concat.AvoidConcat(i > 1 ? first[i - 2] : missing, first[i - 1], tok)))
        text += ' ';
      text += pp.getSpelling(tok);
    }
    return flatten_ws(text);
  }

  struct Argument {
    unsigned index;
    std::string before, after;
  };

  struct Expansion {
    SourceRange range;
    std::string name;
    uint32_t definition, parent;
    std::vector<Argument> args;
    uint32_t index;
  };

  // Keep names and arguments in `pending` until the outer callback
  // finishes. Later callbacks usually need only the expansion ID.
  // A directive inside an argument can change the order. For example,
  // use `#define N 1`, `#define OBJ N` and `#define B(x) x`.
  // The argument in this example contains a directive.
  //
  //   `int v = B(`
  //   `#if OBJ`
  //   `1`
  //   `#endif`
  //   `);`
  //
  // Clang can report `N` before `OBJ`. Store expansions that have no
  // known parent in `delayed` until `finish_expansions` can link `N`
  // to `OBJ`.
  std::vector<Expansion> delayed;
  std::vector<Expansion> pending;
  std::vector<uint32_t> expansion_ids{0}; // Index `0` means no parent.

  llvm::DenseMap<uint32_t, unsigned> occurrences;
  llvm::DenseMap<uint32_t, unsigned> expansion_depth;
  std::vector<std::string> spellings;
  std::vector<SourceLocation> macro_tokens;
  // Both maps hold indexes into `expansion_ids`. A callback can refer
  // to a parent by index before the parent has an expansion ID.
  llvm::DenseMap<SourceLocation, uint32_t> expansion_at;
  llvm::DenseMap<SourceLocation, uint32_t> argument_at;

  // Trace a new token back to the arguments that supplied its text.
  // The operators `#` and `##` change the spelling, so save the input
  // tokens before the preprocessor replaces them.
  //
  // For example, define three macros.
  //
  //   `#define N 7`
  //   `#define JOIN(a, b) a##b`
  //   `#define CAT(a, b) JOIN(a, b)`
  //
  // In `CAT(value_, N)`, the preprocessor expands `N` before it calls
  // `JOIN(value_, 7)`. The resulting name `value_7` depends on `N`.
  // One macro can join several pairs of tokens. Keep the position of
  // each parameter so each result refers only to the inputs for that pair.
  struct TokenInput {
    SourceLocation parameter, first, last;
  };
  llvm::DenseMap<uint32_t, std::vector<TokenInput>> token_inputs;

  // Find the parent of a nested macro expansion. With `#define PASS(x) x`
  // and `#define NUM 3`, Clang can report `NUM` in `PASS(NUM)` before
  // `PASS` has an ID. Check which argument contains `NUM` to link the
  // expansion to `PASS`. For a call from a macro definition, follow the
  // expansion locations. A macro name can pass through several parameters
  // before the call. Return the parent index or `0` if there is no match.
  uint32_t expansion_parent(SourceLocation loc) {
    if (auto parent = argument_at.lookup(loc))
      return parent;
    while (loc.isMacroID()) {
      loc = sm.getImmediateExpansionRange(loc).getBegin();
      if (auto parent = expansion_at.lookup(loc))
        return parent;
    }
    return 0;
  }

  void emit_expansion(Expansion &use) {
    uint32_t parent = expansion_ids[use.parent];
    std::ostringstream details;
    for (const auto &arg : use.args)
      details << arg.index << '\t' << arg.before << '\t' << arg.after << '\t';
    // Distinguish repeated uses of one macro. With `#define B(x) x` and
    // `#define PAIR B(1) + B(1)`, expanding `PAIR` produces two calls to `B`
    // at the same invocation. Use the token offsets to give the calls
    // separate IDs. A `-D` option can add earlier expansions and change
    // the order of the callbacks. A callback counter would give an
    // unchanged invocation a different ID.
    auto loc = use.range.getBegin();
    for (auto token = loc; token.isMacroID(); token = sm.getImmediateExpansionRange(token).getBegin()) {
      // Measure the offset from the start of the expansion. An unrelated
      // `-D` option can move the definition in Clang's predefined text.
      details << '@' << sm.getDecomposedLoc(token).second;
    }
    auto &id = expansion_ids[use.index];
    id = loc_id("macrouse", loc, use.name, use.definition, "expansion", parent, details.str());
    if (!id)
      return;
    // A command can include an unguarded header twice. Keep both macro
    // uses even when the file position and arguments are identical.
    if (unsigned occurrence = occurrences[id]++)
      id = loc_id("macrouse", loc, use.name, use.definition, "expansion", parent, details.str(), occurrence);
    expansion_depth[id] = 1 + expansion_depth.lookup(parent);
    emit_location(id, use.range);
    writer.row(Rel::macro_uses, id, use.name, use.definition, "expansion");
    if (parent)
      writer.row(Rel::macro_parents, id, parent);
    for (const auto &arg : use.args) {
      writer.row(Rel::macro_args_pre, id, arg.index, arg.before);
      writer.row(Rel::macro_args_post, id, arg.index, arg.after);
    }
  }

  // Expand arguments in the order of use in the macro definition.
  // For example, define `#define REVERSE(x, y) (y, x)`. In
  // `REVERSE(__COUNTER__, __COUNTER__)`, `y` gets the first value.
  // A request to Clang for the expanded argument can advance the
  // counter. Expand each argument only once, starting with `y`.
  void expand_arguments(const MacroInfo &mi, MacroArgs &args, size_t slot, uint32_t index) {
    std::vector<bool> expanded(args.getNumMacroArguments());
    auto expand = [&](unsigned a) {
      if (expanded[a])
        return;
      expanded[a] = true;
      const Token *first = args.getUnexpArgument(a);
      unsigned len = MacroArgs::getArgLength(first);
      if (!len)
        return;

      // A directive in an argument list can also expand a macro. Associate
      // only the argument tokens with the current invocation.
      for (unsigned i = 0; i < len; ++i)
        argument_at[first[i].getLocation()] = index;
      const auto &tokens = args.getPreExpArgument(a, pp);
      for (unsigned i = 0; i < len; ++i)
        argument_at.erase(first[i].getLocation());

      std::string post;
      for (const Token &token : tokens) {
        if (token.is(tok::eof))
          break;
        if (!post.empty())
          post += ' ';
        post += pp.getSpelling(token);
      }
      pending[slot].args[a].after = flatten_ws(post);
    };

    auto body = mi.tokens();
    bool stringify_optional = false;
    VAOptDefinitionContext opt(pp);
    for (unsigned i = 0; i < body.size(); ++i) {
      const auto &token = body[i];
      if (mi.isVariadic() && opt.isVAOptToken(token) && i + 1 < body.size() && body[i + 1].is(tok::l_paren)) {
        stringify_optional = i && body[i - 1].isOneOf(tok::hash, tok::hashat);
        opt.sawVAOptFollowedByOpeningParens(body[++i].getLocation());
        continue;
      }
      if (opt.isInVAOpt()) {
        if (token.is(tok::l_paren))
          opt.sawOpeningParen(token.getLocation());
        if (token.is(tok::r_paren) && opt.sawClosingParen())
          continue;
        // Skip the test for an empty `__VA_OPT__()`. Otherwise, expand the
        // variadic argument before deciding whether to include the contents
        // of `__VA_OPT__`.
        unsigned last = args.getNumMacroArguments() - 1;
        expand(last);
        if (pending[slot].args[last].after.empty())
          continue;
      }

      if (!token.getIdentifierInfo())
        continue;
      int param = mi.getParameterNum(token.getIdentifierInfo());
      if (param < 0)
        continue;
      // Use the original tokens for `#x` and `a ## x`. If the definition also
      // uses `x` without either operator, expand `x` for the separate use.
      bool stringify = i && body[i - 1].isOneOf(tok::hash, tok::hashat);
      bool paste = (i && body[i - 1].is(tok::hashhash)) || (i + 1 < body.size() && body[i + 1].is(tok::hashhash));
      const auto *first = args.getUnexpArgument(param);
      if (!paste && !stringify) {
        expand(param);
        if (!opt.isInVAOpt())
          continue;
        // Look inside `__VA_OPT__` for the argument that supplies a token.
        // For example, use `#define APPEND(...) 1 ## __VA_OPT__(__VA_ARGS__)`
        // and `#define N 7`. In `APPEND(N)`, the preprocessor expands `N`
        // before joining `7` to `1`. The number `17` depends on `N`.
        first = args.getPreExpArgument(param, pp).data();
      }
      auto len = MacroArgs::getArgLength(first);
      auto &operands = token_inputs[index];
      if (stringify || (opt.isInVAOpt() && stringify_optional)) {
        // Every token in the argument contributes to the string. Use
        // `#define STR(x) #x`, `#define TEXT(x) STR(x)` and `#define N 7`.
        // In `TEXT(1 + N + 2)`, the middle token comes from `N`. In
        // `STR(1 + N + 2)`, the preprocessor copies the name `N` as text.
        // A paste can also add a prefix to the string, as in `L ## #x`.
        for (unsigned j = 0; j < len; ++j) {
          auto loc = first[j].getLocation();
          if (loc.isMacroID())
            operands.push_back({token.getLocation(), loc, loc});
        }
      } else if (len) {
        operands.push_back({token.getLocation(), first->getLocation(), first[len - 1].getLocation()});
      }
    }
  }

  void MacroExpands(const Token &MacroNameTok, const MacroDefinition &MD, SourceRange Range,
                    const MacroArgs *Args) override {
    const MacroInfo *mi = MD.getMacroInfo();
    if ((mi && mi->isBuiltinMacro()) || skip_location(MacroNameTok.getLocation()))
      return;
    uint32_t def_id = (mi && !skip_location(mi->getDefinitionLoc())) ? macro_def_id(mi->getDefinitionLoc()) : 0;
    auto loc = MacroNameTok.getLocation();
    uint32_t parent = expansion_parent(loc);
    uint32_t index = expansion_ids.size();
    expansion_ids.push_back(0);
    expansion_at[loc] = index;
    size_t slot = pending.size();
    pending.push_back({Range, macro_name(MacroNameTok), def_id, parent, {}, index});
    if (Args) {
      for (unsigned a = 0; a < Args->getNumMacroArguments(); a++) {
        const Token *first = Args->getUnexpArgument(a);
        unsigned len = MacroArgs::getArgLength(first);
        // Keep empty arguments in `macro_args_pre` and `macro_args_post`.
        // For example, define `#define SECOND(a, b) b`. In `SECOND(, 42)`,
        // argument `0` has no tokens before or after expansion. Argument
        // `1` contains `42` in both rows.
        pending[slot].args.push_back({a, len ? unexpanded_argument(first, len) : "", ""});
      }
      if (mi)
        expand_arguments(*mi, *const_cast<MacroArgs *>(Args), slot, index);
    }
    // The parent ID depends on the expanded arguments. Once the arguments
    // are available, assign IDs in callback order. If a parent still has
    // no ID or a macro location has no known parent, delay the whole
    // expansion. The child ID depends on the parent ID.
    // The function `finish_expansions` records the parent before its children.
    if (slot == 0) {
      for (auto &use : pending) {
        if (use.parent ? !expansion_ids[use.parent] : use.range.getBegin().isMacroID())
          delayed.push_back(std::move(use));
        else
          emit_expansion(use);
      }
      pending.clear();
    }
  }

  // Find the invocation that supplied a macro token so a query can
  // distinguish a replacement token from an argument. With `#define ID(x) x`
  // and `#define NUM 3`, the value `3` in `ID(NUM)` comes from `NUM`.
  // Return the invocation ID of `NUM` and set `*argument` to `false` if
  // the caller requested the flag. In `ID(3)` the caller supplied `3`.
  // Return the invocation ID of `ID` and set the flag to `true`.
  uint32_t expansion_id(SourceLocation loc, bool *argument = nullptr) const {
    if (!loc.isMacroID())
      return 0;
    // Choose the more deeply nested invocation. For `#define ID(x) x` and
    // `#define WRAP(x) x`, `WRAP(ID(3))` passes `3` through `ID` before `WRAP`.
    // With `#define WRAP(x) ID(x)` instead, `WRAP(3)` passes `3` through `WRAP`
    // before `ID`. The order of substitution changes. In both examples
    // `ID` is the inner invocation.
    uint32_t best = 0;
    while (loc.isMacroID()) {
      auto call = sm.getImmediateExpansionRange(loc).getBegin();
      while (call.isMacroID() && !expansion_at.count(call))
        call = sm.getImmediateExpansionRange(call).getBegin();
      if (auto index = expansion_at.lookup(call)) {
        uint32_t id = expansion_ids[index];
        if (!sm.isMacroArgExpansion(loc)) {
          // An outer macro can copy all tokens of an inner expansion.
          // For `#define ADD(x) x + 1` and `#define DUP(x) ((x) + (x))`,
          // both copies of `+` from `ADD(n)` in `DUP(ADD(n))` still belong
          // to `ADD`. Only `n` is an argument of `ADD`.
          if (argument)
            *argument = false;
          return id;
        }
        if (!best || expansion_depth.lookup(id) > expansion_depth.lookup(best))
          best = id;
      }
      if (!sm.isMacroArgExpansion(loc))
        break;
      loc = sm.getImmediateSpellingLoc(loc);
    }
    if (argument)
      *argument = true;
    return best;
  }

  // Cache the macro inputs for each token. An expression and its
  // parent can start at the same token. Wait until each expansion has
  // an ID before the first lookup so both expressions get the full set.
  mutable llvm::DenseMap<SourceLocation, llvm::SmallVector<uint32_t, 2>> inputs_by_token;

  // Find the expansions that supplied a string or a token made with
  // `##`. The new token can also name a macro. Follow that name back to
  // the original inputs even when the parser sees only the final value.
  template <typename Record> void generated_inputs(SourceLocation loc, Record record) const {
    if (!loc.isMacroID() || token_inputs.empty())
      return;
    auto [entry, fresh] = inputs_by_token.try_emplace(loc);
    auto &uses = entry->second;
    if (fresh)
      collect_inputs(loc, uses);
    for (auto use : uses)
      record(use);
  }

  void collect_inputs(SourceLocation loc, llvm::SmallVectorImpl<uint32_t> &uses) const {
    llvm::SmallDenseSet<uint32_t, 8> recorded;
    llvm::SmallVector<SourceLocation, 4> todo{loc};
    llvm::SmallDenseSet<SourceLocation, 8> visited;
    while (!todo.empty()) {
      auto token = todo.pop_back_val();
      while (token.isMacroID() && visited.insert(token).second) {
        auto spelling = sm.getImmediateSpellingLoc(token);
        if (sm.isMacroArgExpansion(token)) {
          token = spelling;
          continue;
        }
        auto range = sm.getImmediateExpansionRange(token);
        token = range.getBegin();
        if (!token.isMacroID() || !sm.isWrittenInScratchSpace(spelling))
          continue;
        auto call = sm.getImmediateExpansionRange(token).getBegin();
        auto it = token_inputs.find(expansion_at.lookup(call));
        if (it == token_inputs.end())
          continue;

        // Only two tokens take part in each join. For example, use
        // `#define A 1 + 2`, `#define JOIN(a, b) a##b` and
        // `#define CAT(a, b) JOIN(a, b)`. In `CAT(A, 3)`, the last token of
        // `A` joins the first token of the right argument. The result is
        // `1 + 23`. Only `23` comes from the join.
        auto begin = sm.getSpellingLoc(token);
        auto end = sm.getSpellingLoc(range.getEnd());
        // A definition can produce several strings or pasted tokens.
        // The entries in `operands` follow definition order. Use a binary
        // search to find the first parameter in the range of this token.
        const auto &operands = it->second;
        auto at =
            std::lower_bound(operands.begin(), operands.end(), begin, [&](const TokenInput &op, SourceLocation pos) {
              return sm.isBeforeInTranslationUnit(op.parameter, pos);
            });
        for (; at != operands.end() && !sm.isBeforeInTranslationUnit(end, at->parameter); ++at) {
          auto source = at->parameter == begin ? at->last : at->first;
          if (auto use = expansion_id(source); use && recorded.insert(use).second)
            uses.push_back(use);
          if (source.isMacroID())
            todo.push_back(source);
        }
      }
    }
  }

  // Save the order of the expanded tokens before sorting by position.
  // For `#define ADD(x) x + 1`, the caller supplies `n` in `ADD(n)` and
  // the definition supplies `+`. For `#define DUP(x) ((x) + (x))`, the
  // two copies of `n` in `DUP(n)` have one source position. Keep their
  // different indexes in `macro_token_spellings`.
  void emit_macro_spellings() {
    llvm::DenseMap<uint32_t, unsigned> positions;
    for (size_t i = 0; i < macro_tokens.size(); ++i) {
      auto loc = macro_tokens[i];
      bool argument = false;
      auto use = expansion_id(loc, &argument);
      if (!use)
        continue;
      auto written = sm.getSpellingLoc(loc);
      uint32_t file = 0;
      unsigned line = 0, column = 0;
      // Clang creates a temporary token when a macro joins two tokens or
      // converts an argument to a string. Like a definition from `-D`, the
      // new token has no single position in a source file. Use `0` for
      // the file ID, line and column in `macro_token_spellings`.
      if (sm.getFileEntryRefForID(sm.getFileID(written))) {
        llvm::SmallString<256> path(sm.getFilename(written));
        sm.getFileManager().makeAbsolutePath(path);
        file = writer.file_id(std::filesystem::path(std::string(path)).lexically_normal());
        line = sm.getSpellingLineNumber(written);
        column = sm.getSpellingColumnNumber(written);
      }
      writer.row(Rel::macro_token_spellings, writer.compilation_id(), use, positions[use]++, spellings[i], file, line,
                 column, argument);
    }
    spellings.clear();
  }

  // A macro can change the order of the argument tokens. Sort the index
  // in the same order that the visitor uses to compare the first and
  // last positions of an expression.
  void index_macro_tokens() {
    emit_macro_spellings();
    auto before = [&](SourceLocation a, SourceLocation b) { return sm.isBeforeInTranslationUnit(a, b); };
    if (!std::is_sorted(macro_tokens.begin(), macro_tokens.end(), before))
      std::sort(macro_tokens.begin(), macro_tokens.end(), before);
  }

  template <typename Record> void type_operand_macros(SourceRange range, Record record) const {
    if (range.isInvalid() || macro_tokens.empty())
      return;
    auto before = [&](SourceLocation a, SourceLocation b) { return sm.isBeforeInTranslationUnit(a, b); };
    auto it = std::lower_bound(macro_tokens.begin(), macro_tokens.end(), range.getBegin(), before);
    for (; it != macro_tokens.end() && !before(range.getEnd(), *it); ++it) {
      if (auto use = expansion_id(*it))
        record(use);
      generated_inputs(*it, record);
    }
  }

  void EndOfMainFile() override {
    finish_expansions();
    for (auto file : project_files) {
      count_lines(file);
      read_directives(file);
    }
  }

  void finish_expansions() {
    // Resolve delayed callbacks for macro arguments before recording
    // the nested expansions. A parent outside the project has ID `0`.
    // The child then has no row in `macro_parents`.
    llvm::DenseMap<uint32_t, Expansion *> waiting;
    for (auto &use : delayed) {
      if (!use.parent)
        use.parent = expansion_parent(use.range.getBegin());
      waiting[use.index] = &use;
    }
    for (auto &use : delayed)
      emit_delayed(use, waiting);
    delayed.clear();
  }

  void emit_delayed(Expansion &use, llvm::DenseMap<uint32_t, Expansion *> &waiting) {
    if (!waiting.erase(use.index))
      return;
    if (auto *parent = waiting.lookup(use.parent))
      emit_delayed(*parent, waiting);
    emit_expansion(use);
  }

  // Record a `#undef` directive in the project. Set `def_id` to the ID
  // of the definition that `#undef` removes. Use `0` if the definition is
  // outside the project or does not exist.
  void MacroUndefined(const Token &MacroNameTok, const MacroDefinition &MD, const MacroDirective *Undef) override {
    SourceLocation loc = MacroNameTok.getLocation();
    if (skip_location(loc))
      return;
    const MacroInfo *mi = MD.getMacroInfo();
    uint32_t def_id = (mi && !skip_location(mi->getDefinitionLoc())) ? macro_def_id(mi->getDefinitionLoc()) : 0;
    uint32_t undef_id = loc_id("macroundef", loc, def_id);
    if (!undef_id)
      return;
    emit_location(undef_id, loc);
    writer.row(Rel::macro_undefs, undef_id, macro_name(MacroNameTok), def_id);
  }

  // Record the pragma text from the reported position to the first
  // newline. For a continued directive, `pragmas` has only the first
  // physical line. An operator such as `_Pragma("once") int v;`
  // can include the following declaration in the recorded text.
  void PragmaDirective(SourceLocation Loc, PragmaIntroducerKind) override {
    if (skip_location(Loc))
      return;
    uint32_t id = loc_id("pragma", Loc);
    if (!id)
      return;
    auto [fid, off] = sm.getDecomposedLoc(Loc);
    bool invalid = false;
    StringRef buf = sm.getBufferData(fid, &invalid);
    if (invalid)
      return;
    size_t eol = buf.find('\n', off);
    std::string text = flatten_ws(buf.slice(off, eol == StringRef::npos ? buf.size() : eol));
    emit_location(id, Loc);
    writer.row(Rel::pragmas, id, text);
  }

  void EmbedDirective(SourceLocation HashLoc, StringRef FileName, bool IsAngled, OptionalFileEntryRef File,
                      const LexEmbedParametersResult &) override {
    if (skip_location(HashLoc))
      return;
    std::string resolved;
    if (File) {
      llvm::SmallString<256> p(File->getName());
      sm.getFileManager().makeAbsolutePath(p);
      resolved = std::filesystem::path(std::string(p)).lexically_normal().string();
    }
    uint32_t id = loc_id("embed", HashLoc, flatten_ws(FileName), IsAngled, resolved);
    if (!id)
      return;
    emit_location(id, HashLoc);
    writer.row(Rel::embeds, id, flatten_ws(FileName), IsAngled ? 1 : 0, resolved);
  }
};
