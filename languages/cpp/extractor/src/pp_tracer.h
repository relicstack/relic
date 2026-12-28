// Preprocessor and comment callbacks: PPTracer + CommentTracer.
#pragma once

#include "fact_writer.h"
#include "util.h"

#include "clang/Basic/SourceManager.h"
#include "clang/Lex/Lexer.h"
#include "clang/Lex/MacroArgs.h"
#include "clang/Lex/MacroInfo.h"
#include "clang/Lex/PPCallbacks.h"
#include "clang/Lex/Preprocessor.h"
#include "llvm/ADT/SmallString.h"
#include <cstdint>
#include <filesystem>
#include <string>
#include <vector>

using namespace clang;

class PPTracer : public PPCallbacks {
  FactWriter &writer;
  SourceManager &sm;
  const LangOptions &lang_opts;
  Preprocessor &pp;
  std::vector<uint32_t> cond_stack;

public:
  PPTracer(FactWriter &w, SourceManager &sm, const LangOptions &lang_opts, Preprocessor &pp)
      : writer(w), sm(sm), lang_opts(lang_opts), pp(pp) {}

  bool skip_location(SourceLocation loc) {
    return loc.isInvalid() || sm.isWrittenInBuiltinFile(loc) || sm.isWrittenInCommandLineFile(loc) ||
           !in_project(loc, sm);
  }

  void emit_location(uint32_t id, SourceRange r) { ::emit_location(writer, sm, id, r.getBegin(), r.getEnd()); }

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

  // Stable id for a macro definition, keyed on its definition location, so a #define,
  // its uses, and its #undef all resolve to the same id. 0 when the location has no file.
  uint32_t loc_id(const char *kind, SourceLocation loc) {
    PresumedLoc pl = sm.getPresumedLoc(loc);
    if (pl.isInvalid())
      return 0;
    llvm::SmallString<256> path(pl.getFilename());
    sm.getFileManager().makeAbsolutePath(path);
    std::string where = std::filesystem::path(std::string(path)).lexically_normal().string() + ":" +
                        std::to_string(pl.getLine()) + ":" + std::to_string(pl.getColumn());
    return writer.label(std::string(kind) + ":" + where);
  }

  // A macro definition's stable id
  uint32_t macro_def_id(SourceLocation defloc) { return loc_id("macrodef", defloc); }
  uint32_t include_id(SourceLocation loc) { return loc_id("include", loc); }
  uint32_t cond_id(SourceLocation loc) { return loc_id("ppcond", loc); }
  uint32_t macro_use_id(SourceLocation loc) { return loc_id("macrouse", loc); }
  uint32_t macro_undef_id(SourceLocation loc) { return loc_id("macroundef", loc); }
  uint32_t pragma_id(SourceLocation loc) { return loc_id("pragma", loc); }
  uint32_t embed_id(SourceLocation loc) { return loc_id("embed", loc); }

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
    if (!mi->tokens().empty()) {
      const Token &last = mi->tokens().back();
      if (last.getLength())
        end = last.getLocation().getLocWithOffset(last.getLength() - 1);
    }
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
    uint32_t id = include_id(HashLoc);
    if (!id)
      return;
    bool is_next = IncludeTok.getIdentifierInfo() && IncludeTok.getIdentifierInfo()->getName() == "include_next";
    emit_location(id, HashLoc);
    writer.row(Rel::includes, id, flatten_ws(FileName), IsAngled ? 1 : 0, included_path, is_next ? 1 : 0);
  }

  // One conditional directive. `opener` (#if/#ifdef/#ifndef) starts a block; otherwise it
  // links to the current open block, and `closer` (#endif) closes it. opens_id is the
  // block's opening directive (0 for an opener itself). `taken` is the branch outcome
  // (1 selected, 0 rejected, -1 not evaluated). Skips non-project directives; a file's #if
  // and #endif share an in_project result, so the stack stays balanced.
  void emit_cond(SourceLocation loc, const char *kind, const std::string &condition, bool opener, bool closer,
                 int taken) {
    if (skip_location(loc))
      return;
    uint32_t id = cond_id(loc);
    if (!id)
      return;
    uint32_t opens_id = 0;
    if (opener) {
      cond_stack.push_back(id);
    } else {
      opens_id = cond_stack.empty() ? 0 : cond_stack.back();
      if (closer && !cond_stack.empty())
        cond_stack.pop_back();
    }
    emit_location(id, loc);
    writer.row(Rel::preproc_conds, id, kind, condition, opens_id, taken);
  }

  void Ifdef(SourceLocation Loc, const Token &MacroNameTok, const MacroDefinition &MD) override {
    emit_cond(Loc, "ifdef", macro_name(MacroNameTok), true, false, def_taken(MD, true));
    emit_macro_ref(MacroNameTok, MD);
  }

  void Ifndef(SourceLocation Loc, const Token &MacroNameTok, const MacroDefinition &MD) override {
    emit_cond(Loc, "ifndef", macro_name(MacroNameTok), true, false, def_taken(MD, false));
    emit_macro_ref(MacroNameTok, MD);
  }

  void Defined(const Token &MacroNameTok, const MacroDefinition &MD, SourceRange) override {
    emit_macro_ref(MacroNameTok, MD);
  }

  void If(SourceLocation Loc, SourceRange ConditionRange, ConditionValueKind CVK) override {
    emit_cond(Loc, "if", cond_text(ConditionRange), true, false, cond_taken(CVK));
  }

  void Elif(SourceLocation Loc, SourceRange ConditionRange, ConditionValueKind CVK, SourceLocation) override {
    emit_cond(Loc, "elif", cond_text(ConditionRange), false, false, cond_taken(CVK));
  }

  void Elifdef(SourceLocation Loc, const Token &MacroNameTok, const MacroDefinition &MD) override {
    emit_cond(Loc, "elifdef", macro_name(MacroNameTok), false, false, def_taken(MD, true));
    emit_macro_ref(MacroNameTok, MD);
  }

  void Elifdef(SourceLocation Loc, SourceRange ConditionRange, SourceLocation) override {
    emit_cond(Loc, "elifdef", cond_text(ConditionRange), false, false, -1);
  }

  void Elifndef(SourceLocation Loc, const Token &MacroNameTok, const MacroDefinition &MD) override {
    emit_cond(Loc, "elifndef", macro_name(MacroNameTok), false, false, def_taken(MD, false));
    emit_macro_ref(MacroNameTok, MD);
  }

  void Elifndef(SourceLocation Loc, SourceRange ConditionRange, SourceLocation) override {
    emit_cond(Loc, "elifndef", cond_text(ConditionRange), false, false, -1);
  }
  // Clang has no skipped-Else callback, so Else fires only for a taken #else; a dead
  // one produces no row. So taken is always 1 here.
  void Else(SourceLocation Loc, SourceLocation) override { emit_cond(Loc, "else", "", false, false, 1); }

  void Endif(SourceLocation Loc, SourceLocation) override { emit_cond(Loc, "endif", "", false, true, -1); }

  // A macro named without expanding it (#ifdef / #ifndef / defined). Recorded as a
  // macro_uses row with kind "reference".
  void emit_macro_ref(const Token &tok, const MacroDefinition &MD) {
    SourceLocation loc = tok.getLocation();
    const MacroInfo *mi = MD.getMacroInfo();
    if ((mi && mi->isBuiltinMacro()) || skip_location(loc))
      return;
    uint32_t def_id = (mi && !skip_location(mi->getDefinitionLoc())) ? macro_def_id(mi->getDefinitionLoc()) : 0;
    uint32_t use_id = macro_use_id(loc);
    if (!use_id)
      return;
    emit_location(use_id, loc);
    writer.row(Rel::macro_uses, use_id, macro_name(tok), def_id, "reference");
  }

  void MacroExpands(const Token &MacroNameTok, const MacroDefinition &MD, SourceRange Range,
                    const MacroArgs *Args) override {
    const MacroInfo *mi = MD.getMacroInfo();
    if ((mi && mi->isBuiltinMacro()) || skip_location(MacroNameTok.getLocation()))
      return;
    uint32_t def_id = (mi && !skip_location(mi->getDefinitionLoc())) ? macro_def_id(mi->getDefinitionLoc()) : 0;
    uint32_t use_id = macro_use_id(MacroNameTok.getLocation());
    if (!use_id)
      return;
    emit_location(use_id, Range);
    writer.row(Rel::macro_uses, use_id, macro_name(MacroNameTok), def_id, "expansion");
    if (Args) {
      for (unsigned a = 0; a < Args->getNumMacroArguments(); a++) {
        const Token *first = Args->getUnexpArgument(a);
        unsigned len = MacroArgs::getArgLength(first);
        if (!len)
          continue;
        SourceRange r(first[0].getLocation(), first[len - 1].getLocation());
        std::string text = flatten_ws(Lexer::getSourceText(CharSourceRange::getTokenRange(r), sm, lang_opts));
        writer.row(Rel::macro_args_pre, use_id, a, text);

        // Same argument after its own macros are expanded
        const std::vector<Token> &exp = const_cast<MacroArgs *>(Args)->getPreExpArgument(a, pp);
        std::string post;
        for (const Token &tok : exp) {
          if (tok.is(tok::eof))
            break;
          if (!post.empty())
            post += ' ';
          post += pp.getSpelling(tok);
        }
        writer.row(Rel::macro_args_post, use_id, a, flatten_ws(post));
      }
    }
  }

  // A macro #undef at a project site. macro_id links to the definition being removed
  // (0 if it was not a project macro).
  void MacroUndefined(const Token &MacroNameTok, const MacroDefinition &MD, const MacroDirective *Undef) override {
    SourceLocation loc = MacroNameTok.getLocation();
    if (skip_location(loc))
      return;
    const MacroInfo *mi = MD.getMacroInfo();
    uint32_t def_id = (mi && !skip_location(mi->getDefinitionLoc())) ? macro_def_id(mi->getDefinitionLoc()) : 0;
    uint32_t undef_id = macro_undef_id(loc);
    if (!undef_id)
      return;
    emit_location(undef_id, loc);
    writer.row(Rel::macro_undefs, undef_id, macro_name(MacroNameTok), def_id);
  }

  void PragmaDirective(SourceLocation Loc, PragmaIntroducerKind) override {
    if (skip_location(Loc))
      return;
    uint32_t id = pragma_id(Loc);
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
    uint32_t id = embed_id(HashLoc);
    if (!id)
      return;
    emit_location(id, HashLoc);
    writer.row(Rel::embeds, id, flatten_ws(FileName), IsAngled ? 1 : 0, resolved);
  }
};

// Emits one `comments` row per comment in the project. Registered on the preprocessor as a
// CommentHandler, so HandleComment fires for every comment (main file + headers) as it lexes.
class CommentTracer : public CommentHandler {
  FactWriter &writer;
  SourceManager &sm;
  const LangOptions &lang_opts;

public:
  CommentTracer(FactWriter &w, SourceManager &sm, const LangOptions &lang_opts)
      : writer(w), sm(sm), lang_opts(lang_opts) {}

  bool HandleComment(Preprocessor &, SourceRange r) override {
    SourceLocation begin = r.getBegin();
    if (begin.isInvalid() || sm.isWrittenInBuiltinFile(begin) || sm.isWrittenInCommandLineFile(begin) ||
        !in_project(begin, sm))
      return false;
    uint32_t id = loc_key_id(writer, sm, "comment", begin);
    if (!id)
      return false;
    std::string text = flatten_ws(Lexer::getSourceText(CharSourceRange::getTokenRange(r), sm, lang_opts));
    emit_location(writer, sm, id, r.getBegin(), r.getEnd());
    writer.row(Rel::comments, id, text, comment_kind(text));
    return false;
  }
};
