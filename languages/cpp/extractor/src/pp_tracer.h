// Preprocessor callbacks and physical source scans.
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
#include "llvm/ADT/SmallString.h"
#include <algorithm>
#include <cstdint>
#include <filesystem>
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

  // With --allow-partial, Clang can report #else and #endif after an invalid
  // #ifdef without reporting the #ifdef itself. Match each directive to its
  // opening location so it cannot change the enclosing block.
  struct Conditional {
    uint32_t opener = 0;
    bool branch_selected = false;
  };
  llvm::DenseMap<SourceLocation, Conditional> conditionals;

  // In #if 1 / #elif ... / #else, the skipped range starts at #elif.
  // The #endif callback closes the block before we see that range.
  SourceLocation skipped_elif;
  uint32_t skipped_opener = 0;

  struct Lines {
    unsigned code = 0;
    unsigned comments = 0;
  };
  llvm::DenseMap<FileID, std::vector<Lines>> line_totals;

  // In #include <sys//types.h>, the slashes belong to the filename.
  // Use Clang's header-name mode for the next raw token only.
  class LineLexer : public Lexer {
  public:
    using Lexer::Lexer;
    void read(Token &tok, bool filename) {
      ParsingFilename = filename;
      LexFromRawLexer(tok);
      ParsingFilename = false;
    }
  };

  // Keep the offset of each documentation comment. A documentation block
  // can span several adjacent /// tokens, each with its own comment ID.
  llvm::DenseMap<FileID, std::vector<std::pair<unsigned, uint32_t>>> comments;
  // GCC's noreturn changes the function type. It leaves no Attr
  // node, so remember where its name occurs in the expanded tokens.
  struct NoreturnSite {
    SourceLocation name, following, comma, brace;
  };
  std::vector<NoreturnSite> noreturn_tokens;
  llvm::DenseMap<SourceLocation, SourceLocation> attribute_macros;
  unsigned bracket_depth = 0;
  size_t pending_sites = 0;
  bool left_bracket = false, using_gnu = false;
  // A comma between declarators need not be part of either AST range.
  // Ignore parameter lists, attribute arguments and nested tag bodies.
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
  llvm::DenseMap<FileID, std::vector<SourceRange>> skipped_ranges;

public:
  PPTracer(FactWriter &w, SourceManager &sm, const LangOptions &lang_opts, Preprocessor &pp)
      : writer(w), sm(sm), lang_opts(lang_opts), pp(pp) {
    // In (Q int)x, Q can expand to const. Clang stores the qualifier
    // on the type without its source location. Keep just macro tokens
    // from the expanded stream, including those inside type operands.
    pp.setTokenWatcher([this](const Token &token) {
      attribute_token(token);
      auto loc = token.getLocation();
      if (loc.isMacroID() && !token.isAnnotation() && !skip_location(loc)) {
        macro_tokens.push_back(loc);
        spellings.push_back(flatten_ws(Lexer::getSpelling(token, this->sm, this->lang_opts)));
      }
    });
  }

  // At depth two in __attribute__((cold, noreturn)), a name after
  // the opening parenthesis or a comma starts a new attribute. Ignore
  // arguments such as the identifier in aligned(noreturn).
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

    // In [[gnu::noreturn]] void stop(), the declaration range starts
    // at void. Keep the token after the last adjacent attribute list.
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

  // returns 1 if a conditional branch was selected, 0 if evaluated and rejected, -1 if the
  // preprocessor did not evaluate it.
  static int cond_taken(ConditionValueKind cvk) { return cvk == CVK_True ? 1 : cvk == CVK_False ? 0 : -1; }

  // returns 1 if the macro's defined state matches what the branch wants (defined for
  // #ifdef/#elifdef, not defined for #ifndef/#elifndef), else 0.
  static int def_taken(const MacroDefinition &MD, bool want_defined) {
    return (MD.getMacroInfo() != nullptr) == want_defined ? 1 : 0;
  }

  // Add fields that can vary at one directive across compilations. Use
  // flattened text so tabs separate fields even for complex macro arguments.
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
    // Replacement tokens have line continuations removed. Keep token
    // boundaries without adding spaces inside names or string literals.
    for (const Token &token : mi->tokens()) {
      if (!body.empty() && token.hasLeadingSpace())
        body += ' ';
      body += pp.getSpelling(token);
    }
    // The definition location points to the name after `#define`.
    SourceLocation begin = loc;
    if (auto define = Lexer::findPreviousToken(loc, sm, lang_opts, false)) {
      auto hash = Lexer::findPreviousToken(define->getLocation(), sm, lang_opts, false);
      if (hash && hash->is(tok::hash))
        begin = hash->getLocation();
    }
    SourceLocation end = mi->getDefinitionEndLoc();
    // The last token can itself span a line continuation.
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
    // Even an empty header needs a file ID so includes can join files
    // by path. A missing header has no target to register.
    if (!included_path.empty())
      writer.file_id(included_path);
    writer.row(Rel::includes, id, flatten_ws(FileName), IsAngled ? 1 : 0, included_path, is_next ? 1 : 0);
  }

  // opens_id links each #elif, #else and #endif to the directive that started
  // the block. It is 0 for the opener itself or if the opener has no fact.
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

  void open_cond(SourceLocation loc, const char *kind, const std::string &condition, int taken) {
    // A #line directive can move the #else into the project even if the #if
    // was outside it. We still need the result of that #if.
    conditionals[loc] = {emit_cond(loc, kind, condition, 0, taken), taken == 1};
  }

  void emit_branch(SourceLocation loc, SourceLocation if_loc, const char *kind, const std::string &condition,
                   int taken) {
    auto &block = conditionals[if_loc];
    if (taken == 1)
      block.branch_selected = true;
    emit_cond(loc, kind, condition, block.opener, taken);
  }

  // Read all skipped #elif conditions together. The callback range for
  // the first one can include a trailing comment after the expression.
  void remember_skipped_elif(SourceLocation loc, SourceLocation if_loc) {
    skipped_elif = loc;
    skipped_opener = conditionals.lookup(if_loc).opener;
  }

  // The callbacks for an evaluated #elifdef or #elifndef omit the opening
  // location. The file lexer still has the matching #if on its stack.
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

  // In `#if 0 ... #elif 1 ... #else`, the #elif wins. The #else callback
  // still runs, so check the whole block before marking #else as taken.
  void Else(SourceLocation Loc, SourceLocation IfLoc) override {
    int taken = conditionals[IfLoc].branch_selected ? 0 : 1;
    emit_branch(Loc, IfLoc, "else", "", taken);
  }

  void Endif(SourceLocation Loc, SourceLocation IfLoc) override {
    emit_cond(Loc, "endif", "", conditionals.lookup(IfLoc).opener, -1);
    conditionals.erase(IfLoc);
  }

  // Read through the end of the logical line, including any continuations.
  // Keep the condition as written, without evaluating it or expanding macros.
  std::string skipped_condition(Lexer &lexer, const std::string &kind) {
    Token first;
    lexer.LexFromRawLexer(first);
    if (first.isOneOf(tok::eod, tok::eof))
      return "";
    // #ifdef and its variants name one macro, even across a line splice.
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
    // After a taken #elif the end can be the first byte of live code.
    for (auto range : skipped_ranges[file])
      if (range.getBegin() <= loc && loc < range.getEnd())
        return true;
    return false;
  }

  // Count tokens in the physical file, including skipped branches.
  // A line with both code and a comment contributes to both totals.
  // Prefix sums let every declaration reuse the same scan of its file.
  const std::vector<Lines> &count_lines(FileID file) {
    auto buf = sm.getBufferDataOrNone(file);
    if (!buf) {
      static const std::vector<Lines> empty;
      return empty;
    }
    // A header can be read under different #line mappings. Keep the
    // comment locations and skipped ranges of each inclusion together.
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
        // The preprocessor skips comments in #if 0. Read them here,
        // without exposing comment tokens to the parser.
        auto begin = tok.getLocation();
        auto range = CharSourceRange::getCharRange(begin, begin.getLocWithOffset(tok.getLength()));
        if (auto id = skip_location(begin) ? 0 : loc_key_id(writer, sm, "comment", begin)) {
          auto text = flatten_ws(buf->substr(offset, tok.getLength()));
          ::emit_location(writer, sm, lang_opts, id, range);
          writer.row(Rel::comments, id, text, comment_kind(text));
          // A merged RawComment can include ordinary comments under
          // -fparse-all-comments. Only bind the documentation tokens.
          if (StringRef(comment_kind(text)) == "doc")
            sites.emplace_back(offset, id);
        }
      } else {
        auto word = (directive || pragma || condition) && tok.is(tok::raw_identifier)
                        ? Lexer::getSpelling(tok, sm, lang_opts)
                        : "";
        filename = directive && (word == "include" || word == "include_next" || word == "import" || word == "embed");
        // #if __has_include(<...>) also reads a header name.
        if (directive)
          condition = word == "if" || word == "elif";
        if (header_test && tok.is(tok::l_paren))
          filename = true;
        header_test = condition && (word == "__has_include" || word == "__has_include_next" || word == "__has_embed");
        // Free text in a diagnostic or pragma mark can contain an
        // unmatched comment opener. Do not lose the following lines.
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
    if (reason == LexedFileChangeReason::EnterFile && file.isValid() && sm.getFileEntryRefForID(file) &&
        !skip_location(sm.getLocForStartOfFile(file)))
      project_files.push_back(file);
  }

  // A suppressed #warning has no diagnostic. Read directives from the
  // physical file, including inactive branches. A raw lexer keeps hashes
  // inside strings and comments out of the results.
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
        // A section title in #pragma mark is free text. Even an opening
        // /* in the title cannot start a comment on the following line.
        if (!skipped) {
          lexer.LexFromRawLexer(tok);
          if (tok.is(tok::raw_identifier) && Lexer::getSpelling(tok, sm, lang_opts) == "mark")
            lexer.ReadToEndOfLine();
        }
        continue;
      }
      llvm::SmallString<128> text;
      if (!skipped && name != "line") {
        // An active #error or #warning takes the rest of the line as
        // a message. An apostrophe in "don't" does not start a literal.
        lexer.ReadToEndOfLine(&text);
      } else {
        // In a #line or a skipped branch, a comment can span several
        // lines. Consume the whole comment before looking for another #.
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

      // Read the requested line from the mapping itself. At EOF there
      // may be no following line whose presumed location we can ask for.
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

    // A range starting at an unevaluated #elif includes every remaining
    // alternative. Other ranges already have callbacks for that level.
    // A block entirely inside inactive code has no callbacks of its own.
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

  // A macro named without expanding it (#ifdef / #ifndef / defined). Recorded as a
  // macro_uses row with kind "reference".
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
    // Keep comments and spacing when the caller wrote the whole argument.
    // In PASS(NUM) with PASS(x) defined as B(x), the source still says
    // NUM even though B receives the value of NUM.
    if (std::all_of(first, first + len, [](const Token &t) { return t.getLocation().isFileID(); })) {
      SourceRange r(first[0].getLocation(), first[len - 1].getLocation());
      auto text = Lexer::getSourceText(CharSourceRange::getTokenRange(r), sm, lang_opts);
      if (!text.empty())
        return flatten_ws(text);
    }

    // A nested argument can mix tokens from the caller and the macro body.
    // Substituting -1 into B(-x) needs a space between the minus signs
    // so they cannot become a decrement operator.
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

  // Only keep the name and argument text until the outer callback
  // returns. Later callbacks need just the ID of an earlier expansion.
  // In `B( ... #if OBJ ... )`, a call in the body of OBJ can arrive
  // before the callback for OBJ. Keep only unresolved calls until EOF.
  std::vector<Expansion> delayed;
  std::vector<Expansion> pending;
  std::vector<uint32_t> expansion_ids{0}; // index 0 means no parent

  llvm::DenseMap<uint32_t, unsigned> occurrences;
  llvm::DenseMap<uint32_t, unsigned> expansion_depth;
  std::vector<std::string> spellings;
  std::vector<SourceLocation> macro_tokens;
  llvm::DenseMap<SourceLocation, uint32_t> expansion_at;
  llvm::DenseMap<SourceLocation, uint32_t> argument_at;

  uint32_t expansion_parent(SourceLocation loc) {
    // Pre-expanding PASS(NUM) visits NUM before PASS has its final ID.
    // For a call produced by a macro body, follow the expansion site
    // instead. A substituted function name can pass through several
    // parameter locations before reaching the macro that invoked it.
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
    // Even identical calls in `#define PAIR B(1) + B(1)` are two uses.
    // A preceding token may expand only under -D flags. Use the offset
    // of the written token, not the order in which callbacks arrived.
    auto loc = use.range.getBegin();
    for (auto token = loc; token.isMacroID(); token = sm.getImmediateExpansionRange(token).getBegin()) {
      // Measure within the expansion. An unrelated -D option can shift
      // the spelling of a command-line definition in the predefines buffer.
      details << '@' << sm.getDecomposedLoc(token).second;
    }
    auto &id = expansion_ids[use.index];
    id = loc_id("macrouse", loc, use.name, use.definition, "expansion", parent, details.str());
    if (!id)
      return;
    // A header without a guard can be included twice in one command.
    // Separate the two invocations even if their arguments are identical.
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

  // Asking Clang for an expanded argument can itself expand a macro.
  // Visit parameters in replacement order, not declaration order. In
  // REVERSE(x,y) defined as (y,x), y sees __COUNTER__ first.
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

      // A directive inside an argument list can also expand a macro.
      // Only the argument's own tokens belong to this invocation.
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
    VAOptDefinitionContext opt(pp);
    for (unsigned i = 0; i < body.size(); ++i) {
      const auto &token = body[i];
      if (mi.isVariadic() && opt.isVAOptToken(token) && i + 1 < body.size() && body[i + 1].is(tok::l_paren)) {
        opt.sawVAOptFollowedByOpeningParens(body[++i].getLocation());
        continue;
      }
      if (opt.isInVAOpt()) {
        if (token.is(tok::l_paren))
          opt.sawOpeningParen(token.getLocation());
        if (token.is(tok::r_paren) && opt.sawClosingParen())
          continue;
        // An empty __VA_OPT__() needs no test. Otherwise expand the
        // variadic argument before deciding whether to substitute the body.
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
      // #x and a ## x use the original tokens. A separate occurrence
      // of x without either operator still requests expansion.
      if ((i && body[i - 1].isOneOf(tok::hash, tok::hashat, tok::hashhash)) ||
          (i + 1 < body.size() && body[i + 1].is(tok::hashhash)))
        continue;
      expand(param);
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
        // In SECOND(, 42), slot 0 has no tokens to spell, but it still
        // needs a row before and after expansion. Slot 1 contains 42.
        pending[slot].args.push_back({a, len ? unexpanded_argument(first, len) : "", ""});
      }
      if (mi)
        expand_arguments(*mi, *const_cast<MacroArgs *>(Args), slot, index);
    }
    // The parent's key includes the expanded arguments. Once they are
    // known, assign IDs in callback order so every parent precedes its children.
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

  // In ID(NUM), a substituted token can already come from another
  // expansion. Follow the argument back to NUM. For ID(3), the argument
  // was written directly, so the receiving invocation is ID.
  uint32_t expansion_id(SourceLocation loc, bool *argument = nullptr) const {
    if (!loc.isMacroID())
      return 0;
    // WRAP(ID(3)) and a WRAP(x) defined as ID(x) both pass 3 through
    // two argument slots, in opposite orders. Keep the deeper invocation.
    uint32_t best = 0;
    while (loc.isMacroID()) {
      auto call = sm.getImmediateExpansionRange(loc).getBegin();
      while (call.isMacroID() && !expansion_at.count(call))
        call = sm.getImmediateExpansionRange(call).getBegin();
      if (auto index = expansion_at.lookup(call)) {
        uint32_t id = expansion_ids[index];
        if (!sm.isMacroArgExpansion(loc)) {
          // DUP(ADD(n)) substitutes all of ADD's tokens, but the plus
          // still belongs to ADD's body. Only n is an argument of ADD.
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

  // In ADD(n), the plus sign comes from the definition and n comes
  // from the caller. Keep the output order before sorting by location.
  // Two copies of n in DUP(n) have one spelling but distinct positions.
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
      // Pasting and stringification produce a token in scratch space.
      // Like a -D definition it has no single spelling in a source file.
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

  // Argument substitution can reorder tokens relative to the source.
  // Search in the same order used to compare the expression endpoints.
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
    for (; it != macro_tokens.end() && !before(range.getEnd(), *it); ++it)
      if (auto use = expansion_id(*it))
        record(use);
  }

  void EndOfMainFile() override {
    finish_expansions();
    for (auto file : project_files) {
      count_lines(file);
      read_directives(file);
    }
  }

  void finish_expansions() {
    // Resolve the missing argument-list callbacks before emitting their
    // children. If a parent was outside the project it has no use ID.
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

  // A macro #undef at a project site. macro_id links to the definition being removed
  // (0 if it was not a project macro).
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
