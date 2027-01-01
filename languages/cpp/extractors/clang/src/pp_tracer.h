// `PPTracer` records preprocessor events and reads the source files.
// The source files also contain comments and directives that Clang
// can skip during preprocessing.
#pragma once

#include "fact_writer.h"
#include "util.h"

#include "clang/AST/TypeLoc.h"
#include "clang/Basic/AttributeCommonInfo.h"
#include "clang/Basic/ParsedAttrInfo.h"
#include "clang/Basic/SourceManager.h"
#include "clang/Basic/SourceManagerInternals.h"
#include "clang/Basic/TargetInfo.h"
#include "clang/Lex/Lexer.h"
#include "clang/Lex/MacroArgs.h"
#include "clang/Lex/MacroInfo.h"
#include "clang/Lex/PPCallbacks.h"
#include "clang/Lex/Preprocessor.h"
#include "clang/Lex/TokenConcatenation.h"
#include "clang/Lex/VariadicMacroSupport.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/STLExtras.h"
#include "llvm/ADT/STLFunctionalExtras.h"
#include "llvm/ADT/SmallString.h"
#include "llvm/ADT/SmallVector.h"
#include <algorithm>
#include <cstdint>
#include <filesystem>
#include <iterator>
#include <memory>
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
  SourceLocation previous_token, before_attribute, before_brackets;
  size_t previous_invocations = 0;
  llvm::DenseMap<SourceLocation, SourceLocation> possible_gaps;
  SourceLocation first_bracket, pending_prefix;
  llvm::DenseMap<SourceLocation, SourceLocation> leading_attributes;
  struct WrittenQualifier {
    SourceLocation token;
    unsigned mask;
  };
  struct Specifiers {
    llvm::SmallVector<WrittenQualifier, 2> qualifiers;
    llvm::SmallVector<SourceLocation, 4> modifiers;
    SourceLocation scalar, identifier, first_attribute;
    SourceRange vector;
  };
  Specifiers specifiers;
  llvm::DenseMap<SourceLocation, SourceLocation> leading_type_attributes;
  llvm::DenseMap<SourceLocation, llvm::SmallVector<WrittenQualifier, 2>> leading_qualifiers;
  llvm::DenseMap<SourceLocation, llvm::SmallVector<SourceLocation, 4>> scalar_modifiers;
  llvm::DenseMap<SourceLocation, SourceLocation> scalar_anchors;
  llvm::DenseMap<SourceLocation, SourceRange> vector_attributes, mode_attributes;
  llvm::SmallVector<SourceLocation, 8> open_delimiters;
  llvm::DenseMap<SourceLocation, SourceLocation> opening_parens;
  struct TypeofSource {
    SourceRange parens;
    TypeOfKind kind;
    size_t begin = 0, end = 0;
  };
  std::vector<Token> typeof_tokens;
  llvm::DenseMap<SourceLocation, TypeofSource> typeof_sources;
  llvm::SmallVector<SourceLocation, 2> open_typeofs;
  llvm::DenseMap<SourceLocation, SourceLocation> declaration_keywords;
  struct AttributeList {
    SourceRange range;
    llvm::SmallVector<SourceLocation, 2> names;
  };
  llvm::DenseMap<SourceLocation, AttributeList> attribute_lists;
  struct AttributeItem {
    SourceRange range;
    SourceLocation brace, list;
    AttributeCommonInfo::Kind kind = AttributeCommonInfo::UnknownAttribute;
    bool declaration = true;
  };
  std::vector<AttributeItem> attribute_items;
  enum class GroupKind { Attribute, Alignment, Width };
  struct SpecifierGroup {
    SourceLocation begin, brace;
    unsigned depth;
    bool bracketed;
    GroupKind kind;
    Specifiers outer;
    unsigned item_depth;
    bool next_item = true;
    llvm::SmallVector<SourceLocation, 2> names{};
    bool vector = false;
    SourceLocation mode{};
    AttributeCommonInfo::Kind attribute = AttributeCommonInfo::UnknownAttribute;
    bool declaration_item = true;
    const IdentifierInfo *scope = nullptr;
    bool qualified = false;
  };
  std::vector<SpecifierGroup> specifier_groups;
  SourceLocation group_keyword;
  GroupKind group_kind = GroupKind::Attribute;
  llvm::DenseMap<SourceLocation, SourceLocation> alignment_ends, width_ends;
  SourceLocation bit_field_colon;
  llvm::DenseMap<SourceLocation, SourceLocation> width_colons, parameter_ends, delimiters, closing_braces;
  llvm::DenseSet<SourceLocation> directive_macros;
  llvm::DenseMap<SourceLocation, SourceLocation> pragma_tokens;
  std::vector<SourceLocation> pragma_invocations;
  llvm::DenseMap<SourceLocation, SourceLocation> pragma_operators;
  struct QuotedToken {
    SourceLocation source;
    llvm::SmallVector<uint32_t, 2> uses;
  };
  struct PragmaSources {
    llvm::SmallVector<uint32_t, 2> suppliers, indirect, operands;
    size_t operator_suppliers = 0;
    std::vector<QuotedToken> quoted;
    llvm::SmallVector<std::pair<size_t, uint32_t>, 1> gaps;
    mutable std::vector<SourceLocation> decoded;
    mutable bool checked = false;
  };
  llvm::DenseMap<SourceLocation, PragmaSources> pragma_sources;
  // Keep the position of each string in a replacement list so a
  // later macro can consume one string and leave the others in place.
  // For a parameter that passes on a string, `forwarded` identifies
  // the argument token that supplied the string.
  struct StringOutput {
    SourceLocation position, forwarded;
  };
  llvm::DenseMap<SourceLocation, llvm::SmallVector<StringOutput, 1>> string_replacements;
  llvm::DenseMap<SourceLocation, llvm::SmallVector<SourceLocation, 4>> pragma_replacements;
  llvm::DenseMap<SourceLocation, llvm::SmallVector<SourceLocation, 1>> replacement_children;
  llvm::DenseMap<SourceLocation, SourceLocation> trailing_attributes;
  unsigned label_depth = 0;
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
    // Keep positions around C attributes and declaration delimiters.
    // Keep the tokens of a C `typeof` operand for a type that an
    // attribute can replace.
    // Other ordinary tokens need no copy.
    pp.setTokenWatcher([this](const Token &token) {
      auto loc = token.getLocation();
      if (!this->lang_opts.CPlusPlus && loc.isValid() && !token.isAnnotation()) {
        // Remember adjacent tokens around a possible empty invocation.
        // With `#define E` and `#define T int`, the parser sees
        // `const int` in `const E T *p;`. Clang can put the empty
        // macro flag on `T` instead of `int`. Check for expansion
        // callbacks between tokens too. The invocation index later
        // identifies the expansions that supplied no tokens.
        if (token.hasLeadingEmptyMacro() || previous_invocations != invocations.size())
          possible_gaps[loc] = previous_token;
        previous_invocations = invocations.size();
        if (bit_field_colon.isValid())
          width_colons[loc] = bit_field_colon;
        bit_field_colon = token.is(tok::colon) ? loc : SourceLocation();
        if (token.isOneOf(tok::comma, tok::r_paren))
          parameter_ends[loc] = previous_token;
        if (token.isOneOf(tok::comma, tok::semi, tok::r_paren))
          delimiters[previous_token] = loc;
        if (token.is(tok::r_brace))
          closing_braces[previous_token] = loc;
        index_typeof(token);
        index_specifiers(token);
        index_declarator_attributes(token);
      }
      attribute_token(token);
      if (loc.isMacroID() && !token.isAnnotation() && !skip_location(loc)) {
        macro_tokens.push_back(loc);
        spellings.push_back(flatten_ws(Lexer::getSpelling(token, this->sm, this->lang_opts)));
      }
    });
  }

  // Match a `typeof` keyword to the tokens that Clang received after
  // macro expansion. With `typedef void Task(int);` and `#define T Task`,
  // an attribute can leave only the keyword in `typeof(T *)`. Keep the
  // positions of `Task` and `*` to check against the original type.
  void index_typeof(const Token &token) {
    auto loc = token.getLocation();
    if (!open_typeofs.empty()) {
      // Share the tokens of nested operators. In
      // `typeof(void (*)(int n, typeof(int[n]) *p))`, Clang must
      // read the inner operand while the parameter `n` is in scope.
      typeof_tokens.push_back(token);
      auto &source = typeof_sources[open_typeofs.back()];
      if (source.parens.getBegin().isInvalid()) {
        if (token.is(tok::l_paren)) {
          source.parens.setBegin(loc);
          source.begin = typeof_tokens.size();
        } else
          open_typeofs.pop_back();
      } else if (token.is(tok::r_paren) && !open_delimiters.empty() &&
                 source.parens.getBegin() == open_delimiters.back()) {
        source.parens.setEnd(loc);
        source.end = typeof_tokens.size() - 1;
        open_typeofs.pop_back();
      }
    }
    if (token.isOneOf(tok::kw_typeof, tok::kw_typeof_unqual)) {
      typeof_sources[loc].kind = token.is(tok::kw_typeof) ? TypeOfKind::Qualified : TypeOfKind::Unqualified;
      open_typeofs.push_back(loc);
    }
  }

  bool has_typeof_sources() const { return !typeof_sources.empty(); }

  const TypeofSource *typeof_source(SourceLocation keyword) const {
    auto it = typeof_sources.find(keyword);
    return it != typeof_sources.end() && it->second.parens.isValid() ? &it->second : nullptr;
  }

  // Give the parser all tokens between the two parentheses,
  // including the parentheses of each nested operator.
  ArrayRef<Token> typeof_operand(const TypeofSource &source) const {
    return ArrayRef<Token>(typeof_tokens).slice(source.begin, source.end - source.begin);
  }

  // Give Clang a separate token stream for a type that an attribute
  // removed. Reuse the target and source files. Keep the token watcher
  // and diagnostics of the original compilation separate.
  std::unique_ptr<Preprocessor> type_preprocessor(DiagnosticsEngine &diagnostics) const {
    diagnostics.setSourceManager(&sm);
    auto parser = std::make_unique<Preprocessor>(pp.getPreprocessorOpts(), diagnostics, lang_opts, sm,
                                                 pp.getHeaderSearchInfo(), pp.getModuleLoader());
    parser->Initialize(pp.getTargetInfo(), pp.getAuxTargetInfo());
    return parser;
  }

  // Use Clang's identifier lookup after it joins continued lines
  // and converts universal character names to UTF-8. An alias in the
  // source can have a different spelling from the name in the AST.
  IdentifierInfo *identifier(SourceLocation loc) const {
    Token token;
    if (Lexer::getRawToken(sm.getSpellingLoc(loc), token, sm, lang_opts) || !token.is(tok::raw_identifier))
      return nullptr;
    return pp.LookUpIdentifierInfo(token);
  }

  // Keep the positions of qualifiers before the first type specifier.
  // With `#define Q const` and `#define S static`, Clang starts the
  // pointer type of `Q S int *p;` at `int`. Only `Q` belongs to the
  // type. Skip storage classes and attributes between `Q` and `int`.
  void index_specifiers(const Token &token) {
    auto loc = token.getLocation();
    // Keep the delimiter around a storage keyword. With `#define S static`,
    // the pointer in `int S *p;` has no link to `S`. In
    // `void f(int a[S 4]);`, the opening bracket places `S` inside
    // both the array type and the function type.
    if (token.isOneOf(tok::l_paren, tok::l_square, tok::l_brace))
      open_delimiters.push_back(loc);
    else if (!open_delimiters.empty() && token.isOneOf(tok::r_paren, tok::r_square, tok::r_brace)) {
      if (token.is(tok::r_paren))
        opening_parens[previous_token] = open_delimiters.back();
      open_delimiters.pop_back();
    }
    // An alignment expression can contain a separate type. With
    // `#define Q const` and `#define V volatile`, the declaration
    // `Q _Alignas(_Alignof(V int *)) int *p;` uses `V` inside the
    // expression. Restore `Q` for the type of `p` at the matching
    // parenthesis. GNU and bracketed attribute lists can also
    // contain types. The call to `attribute_token` updates the
    // parenthesis and bracket depths after this check.
    const auto &scope = scopes.back();
    // Keep the first list across qualifiers and consecutive lists.
    // A group saves its outer specifiers, so a type in an attribute
    // argument starts with its own list.
    if (specifiers.first_attribute.isValid())
      leading_type_attributes[loc] = specifiers.first_attribute;
    if (token.isOneOf(tok::kw__Alignas, tok::kw_alignas, tok::kw___attribute, tok::kw___declspec, tok::kw__BitInt,
                      tok::kw__ExtInt)) {
      group_keyword = loc;
      if (token.isOneOf(tok::kw__BitInt, tok::kw__ExtInt)) {
        group_kind = GroupKind::Width;
        if (!specifiers.qualifiers.empty())
          leading_qualifiers[loc] = specifiers.qualifiers;
        specifiers.qualifiers.clear();
        specifiers.scalar = loc;
      } else
        group_kind = token.isOneOf(tok::kw__Alignas, tok::kw_alignas) ? GroupKind::Alignment : GroupKind::Attribute;
      return;
    }
    bool bracketed = token.is(tok::l_square);
    if (bracketed && !left_bracket)
      return;
    if (bracketed || (token.is(tok::l_paren) && previous_token.isValid() && previous_token == group_keyword)) {
      unsigned depth = bracketed ? std::max(1u, bracket_depth) : scope.parens + 1;
      auto item_depth = bracketed ? scope.parens : scope.parens + name_depth;
      auto kind = bracketed ? GroupKind::Attribute : group_kind;
      specifier_groups.push_back(
          {previous_token, scope.brace, depth, bracketed, kind, std::move(specifiers), item_depth});
      specifiers = {};
      return;
    }
    if (!specifier_groups.empty()) {
      auto &group = specifier_groups.back();
      bool item = group.kind == GroupKind::Attribute && scope.brace == group.brace &&
                  scope.parens == group.item_depth && (!group.bracketed || bracket_depth == group.depth + 1);
      if (item && !group.next_item && token.isOneOf(tok::comma, tok::r_paren, tok::r_square)) {
        attribute_items.push_back({{group.names.back(), previous_token},
                                   group.brace,
                                   group.names.front(),
                                   group.attribute,
                                   group.declaration_item});
        group.attribute = AttributeCommonInfo::UnknownAttribute;
        group.declaration_item = true;
      }
      if (scope.brace == group.brace && token.is(group.bracketed ? tok::r_square : tok::r_paren) &&
          (group.bracketed ? bracket_depth : scope.parens) == group.depth) {
        if (group.kind == GroupKind::Width)
          width_ends[group.begin] = loc;
        else if (group.kind == GroupKind::Alignment)
          alignment_ends[group.begin] = loc;
        else if (group.names.empty())
          attribute_items.push_back({{group.begin, loc}, group.brace, {}});
        else {
          auto first = group.names.front();
          attribute_lists[first] = {{group.begin, loc}, std::move(group.names)};
          if (group.outer.first_attribute.isInvalid())
            group.outer.first_attribute = group.begin;
          if (group.vector) {
            group.outer.vector = {group.begin, loc};
            vector_attributes[loc] = group.outer.vector;
          }
          if (group.mode.isValid())
            mode_attributes[group.mode] = {group.begin, loc};
        }
        specifiers = std::move(group.outer);
        specifier_groups.pop_back();
        return;
      }
      // Only a comma at the depth of the attribute names separates
      // items. A comma in `__attribute__((nonnull(1,2)))` separates
      // arguments of the same item.
      if (item) {
        if (token.is(tok::comma))
          group.next_item = true;
        else if (group.bracketed && token.is(tok::coloncolon) && group.scope)
          group.qualified = true;
        else if ((group.next_item || group.qualified) && !token.isOneOf(tok::r_paren, tok::r_square)) {
          if (group.next_item) {
            group.names.push_back(loc);
            group.scope = token.is(tok::identifier) ? token.getIdentifierInfo() : nullptr;
          }
          group.next_item = false;
          // A keyword can name an attribute. For example, in
          // `void f(int x __attribute__((const)));`, the keyword
          // `const` belongs to the declaration of `x` alone.
          if (token.isNot(tok::raw_identifier) && token.getIdentifierInfo()) {
            // Clang can omit the attribute from the declaration after
            // building the vector type. Match the parsed kind so that
            // `vector_size` and `__vector_size__` have the same effect.
            using Form = AttributeCommonInfo::Form;
            auto syntax = group.bracketed && !using_gnu                         ? Form::C23()
                          : !group.bracketed && group.item_depth == group.depth ? Form::Declspec()
                                                                                : Form::GNU();
            auto prefix = group.qualified ? AttributeScopeInfo(group.scope, group.names.back()) : AttributeScopeInfo();
            AttributeCommonInfo attr(token.getIdentifierInfo(), prefix, loc, syntax);
            auto kind = attr.getParsedKind();
            // Clang can also discard a recognized declaration attribute.
            // For example, `noinline` has no effect in
            // `int __attribute__((noinline)) *p;`. Check the parsed kind
            // before Clang discards the attribute. A machine mode can
            // change the type. Check function attributes such as
            // `noreturn` against the type that Clang built.
            group.attribute = kind;
            // `IsType` describes where an attribute can apply. In
            // `void __attribute__((ms_abi)) g(void), *r;` on x86-64
            // Linux, only the function type uses the convention.
            // Require a matching function before including the item.
            group.declaration_item = kind != AttributeCommonInfo::AT_Mode &&
                                     (!ParsedAttrInfo::get(attr).IsType || function_flag(kind, {}).has_value() ||
                                      function_effect_attribute(kind));
            if (kind == AttributeCommonInfo::AT_VectorSize || kind == AttributeCommonInfo::AT_ExtVectorType)
              group.vector = true;
            else if (kind == AttributeCommonInfo::AT_Mode)
              group.mode = loc;
          }
          group.qualified = false;
        }
      }
    }
    bool declaration = token.isOneOf(tok::kw_static, tok::kw_extern, tok::kw___private_extern__, tok::kw_register,
                                     tok::kw_typedef, tok::kw__Thread_local, tok::kw_thread_local, tok::kw___thread,
                                     tok::kw_inline, tok::kw___forceinline, tok::kw__Noreturn, tok::kw_constexpr);
    if (loc.isMacroID() && (declaration || token.is(tok::kw_auto)))
      declaration_keywords[loc] = open_delimiters.empty() ? SourceLocation() : open_delimiters.back();
    auto &pending = specifiers.qualifiers;
    if (token.is(tok::kw_const))
      pending.push_back({loc, Qualifiers::Const});
    else if (token.is(tok::kw_volatile))
      pending.push_back({loc, Qualifiers::Volatile});
    else if (token.is(tok::kw_restrict))
      pending.push_back({loc, Qualifiers::Restrict});
    else if (!declaration) {
      // Let the component's `TypeLoc` select its first token. In C23,
      // `auto` can name a placeholder or specify storage. Clang can
      // also start `const _Complex double` at `double`. Keep the
      // qualifiers available at both possible starts.
      if (!pending.empty())
        leading_qualifiers[loc] = pending;
      // A qualifier can separate the complex modifier and its scalar
      // in `_Complex _Atomic double x;`. The opening parenthesis in
      // `_Atomic(double) x;` starts a separate type.
      if (token.isOneOf(tok::kw_auto, tok::kw__Atomic))
        return;
      // Clang can keep only the scalar token in `ComplexTypeLoc`.
      // With `#define C _Complex` and `#define D double`, both
      // `C long D a;` and `long D C b;` start at `D` in the AST.
      // Save the modifiers on both sides so that `C` and `D` each
      // supply part of the type. Without an explicit scalar token,
      // use the start of the declarator in `C long *p;`.
      if (token.isOneOf(tok::kw__Complex, tok::kw__Imaginary, tok::kw_unsigned, tok::kw_signed, tok::kw_long,
                        tok::kw_short)) {
        specifiers.modifiers.push_back(loc);
        return;
      }
      pending.clear();
      if (token.isSimpleTypeSpecifier(lang_opts))
        specifiers.scalar = loc;
      else {
        auto anchor = specifiers.scalar.isValid() ? specifiers.scalar : loc;
        if (!specifiers.modifiers.empty()) {
          // With `#define L long`, Clang can start the type of
          // `L unsigned int n;` at `unsigned`. Find all three
          // specifiers from any one of their positions. In
          // `L unsigned *p;`, the star only identifies the group.
          for (auto modifier : specifiers.modifiers)
            scalar_anchors[modifier] = anchor;
          if (specifiers.scalar.isValid())
            specifiers.modifiers.push_back(specifiers.scalar);
          scalar_modifiers[anchor] = std::move(specifiers.modifiers);
        }
        if (specifiers.vector.isValid()) {
          // A vector attribute can precede a type or follow an
          // identifier. With `#define V __attribute__((vector_size(16)))`
          // and `typedef int T;`, both `V T a;` and `T V b;` put the
          // vector type at `T`. Keep the identifier on either side
          // so the visitor can find the attribute in both orders.
          vector_attributes[anchor] = specifiers.vector;
          if (specifiers.identifier.isValid())
            vector_attributes[specifiers.identifier] = specifiers.vector;
        }
        specifiers = {};
        if (token.is(tok::identifier))
          specifiers.identifier = loc;
      }
    }
  }

  // Include the operand in the dependencies of an alignment attribute.
  // With `#define SIZE 16`, Clang can end the attribute in
  // `_Alignas(SIZE) int x;` at the keyword. Keep the reported location
  // and use the closing parenthesis to find the contribution from `SIZE`.
  SourceRange attribute_range(SourceRange range) const {
    if (auto end = alignment_ends.lookup(range.getBegin()); end.isValid())
      range.setEnd(end);
    return range;
  }

  // Match C attribute lists to the adjacent declaration tokens.
  // Save the next token for a prefix and the previous token for a suffix.
  // With `#define OPEN __attribute__((` and `#define CLOSE ))`, Clang
  // ends the declaration at `a` in `int a OPEN used CLOSE, b;`. The
  // attribute ends at `used`. Keep both delimiters with `a` so that
  // neither macro reaches `b`. Check the nesting depths before
  // `attribute_token` processes the closing delimiter.
  void index_declarator_attributes(const Token &token) {
    auto loc = token.getLocation();
    if (pending_prefix.isValid()) {
      leading_attributes[loc] = pending_prefix;
      pending_prefix = {};
    }
    if (token.isOneOf(tok::kw___attribute, tok::kw___declspec, tok::kw_asm)) {
      before_attribute = previous_token;
      label_depth = token.is(tok::kw_asm) ? 1 : 0;
    } else if (label_depth) {
      // An `asm` label also follows a declarator. Count the keyword
      // until the opening parenthesis in `int n asm("value");`.
      if (token.is(tok::l_paren))
        ++label_depth;
      else if (label_depth == 1)
        label_depth = 0;
      else if (token.is(tok::r_paren) && --label_depth == 1) {
        trailing_attributes[before_attribute] = loc;
        label_depth = 0;
      }
    } else if (token.is(tok::r_paren) && name_depth && attribute_depth == 1)
      trailing_attributes[before_attribute] = loc;
    else if (token.is(tok::l_square) && !bracket_depth && !left_bracket) {
      before_brackets = previous_token;
      first_bracket = loc;
    } else if (token.is(tok::r_square) && bracket_depth == 1) {
      trailing_attributes[before_brackets] = loc;
      pending_prefix = declaration_begin(first_bracket);
    }
    previous_token = loc;
  }

  // Include all leading C attribute lists. With `#define NR [[gnu::noreturn]]`,
  // Clang can start `NR [[deprecated]] void stop(void);` at `void` and
  // keep `noreturn` only in the function type. The first bracket
  // connects the declaration to `NR` even without an attribute node.
  SourceLocation declaration_begin(SourceLocation begin) const {
    auto first = leading_attributes.lookup(begin);
    return first.isValid() ? first : begin;
  }

  // Find attributes before the first token of a type operand.
  // With `#define NR __attribute__((noreturn))`, Clang starts the
  // type in `(NR void (*)(void))0` at `void`. Include `NR` when
  // checking the function flags. Keep the original type location.
  SourceLocation type_operand_begin(SourceLocation begin) const {
    auto first = leading_type_attributes.lookup(begin);
    return first.isValid() ? first : begin;
  }

  // Find the colon of an unnamed bit-field. In `unsigned :3, value;`,
  // Clang gives the first field the location of `unsigned`. The colon
  // before `3` starts the part that applies to the first field alone.
  SourceLocation width_colon(SourceLocation width) const { return width_colons.lookup(width); }

  // Include trailing qualifiers in an unnamed parameter. For example,
  // with `#define R restrict`, Clang ends the type in `int f(int *R);`
  // at `*`. The last token before the closing parenthesis is `R`.
  SourceLocation parameter_end(SourceLocation delimiter) const { return parameter_ends.lookup(delimiter); }

  // Find the token after a trailing empty annotation. An enumerator
  // can end at a comma or a closing brace. With `#define EMPTY`, both
  // names in `enum E { X EMPTY, Y EMPTY };` depend on their own invocation.
  SourceLocation following_delimiter(SourceLocation end, bool enumerator = false) const {
    auto delimiter = delimiters.lookup(end);
    return enumerator && delimiter.isInvalid() ? closing_braces.lookup(end) : delimiter;
  }

  // Follow the parentheses around a name when Clang ends a declaration
  // at the name. With `#define V __attribute__((vector_size(16)))`,
  // the last parenthesis in `int ((a)) V, b;` connects `V` to `a`.
  // Stop before the enclosing parameter list in `void f(int (a));`.
  SourceRange declarator_name(SourceLocation begin, SourceLocation name) const {
    SourceRange range(name);
    if (begin.isInvalid() || name.isInvalid())
      return range;
    for (auto left = opening_parens.lookup(name); left.isValid() && sm.isBeforeInTranslationUnit(begin, left);
         left = opening_parens.lookup(range.getEnd()))
      range = {left, delimiters.lookup(range.getEnd())};
    return range;
  }

  // Include consecutive lists in the same declarator. For example,
  // `int a __attribute__((used)) __attribute__((aligned(4))), b;`
  // has two lists between `a` and the comma that introduces `b`.
  // With `#define V __attribute__((vector_size(16)))`, the attribute
  // in `int a V, b;` belongs to `a` alone. Follow the lists from the
  // name to find the vector attribute even when both types start at
  // the same `int`. In `int x __asm__("value") V;`, follow the label
  // too. Only `V` contributes to the vector type.
  SourceLocation declarator_end(SourceLocation end, SourceRange *vector = nullptr) const {
    for (auto next = trailing_attributes.lookup(end); next.isValid() && next != end;
         next = trailing_attributes.lookup(end)) {
      end = next;
      if (vector)
        if (auto attr = vector_attributes.lookup(end); attr.isValid())
          *vector = attr;
    }
    return end;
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
    bool directive = false, filename = false, pragma = false, in_directive = false, line_start = true;
    bool condition = false, header_test = false;
    for (;;) {
      lexer.read(tok, filename);
      if (tok.is(tok::eof))
        break;
      unsigned offset = sm.getFileOffset(tok.getLocation());
      if (!tok.getLength())
        continue;
      if (tok.isAtStartOfLine()) {
        directive = filename = pragma = condition = header_test = in_directive = false;
        line_start = true;
      }
      // The lexer can mark a leading comment as the first token of
      // the line. In `/* note */ #include "body.inc"`, the directive
      // still starts with the first token after the comment.
      bool hash = line_start && tok.is(tok::hash);
      if (tok.isNot(tok::comment))
        line_start = false;
      if (hash)
        in_directive = true;
      // With `#define HDR "body.inc"`, the name in `#include HDR`
      // selects a file. The invocation belongs to the directive, even
      // if the compiler includes the file inside a function body.
      if (in_directive && expansion_at.contains(tok.getLocation()))
        directive_macros.insert(tok.getLocation());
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
        directive = hash;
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
  llvm::DenseMap<uint32_t, uint32_t> expansion_parents;
  struct MacroCall {
    uint32_t index, closing_parent;
    SourceLocation name;
  };
  std::vector<MacroCall> mixed_calls;
  llvm::DenseMap<uint32_t, uint32_t> enclosing_calls;
  llvm::DenseMap<uint32_t, llvm::SmallVector<uint32_t, 1>> name_inputs;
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

  // Match written arguments to their uses in the replacement list.
  // In `#define CALL(x) f(x)`, the position of `x` identifies where
  // an empty argument would go, even when no argument token survives.
  struct Substitution {
    uint32_t index;
    SourceLocation parameter;
    SourceRange argument;
    std::optional<size_t> outer;
    bool forwarded = false;
  };
  std::vector<Substitution> substitutions;
  llvm::DenseMap<uint32_t, llvm::SmallVector<size_t, 2>> by_expansion;
  struct Receiver {
    uint32_t index;
    SourceLocation parameter, begin, end;
  };
  llvm::DenseMap<uint32_t, llvm::SmallVector<Receiver, 2>> receivers;

  // Keep the position of an argument that passes through two macros.
  // With `#define EMPTY`, `#define FWD(x) CALL(x)` and `#define CALL(y) f(y)`,
  // the preprocessor sees `CALL()` after it expands `FWD(EMPTY)`. Find
  // `x` between the argument delimiters in the definition of `FWD`.
  // Its position at `y` is now between the parentheses of `f()`.
  void record_receiver(const Expansion &use, MacroArgs &args, unsigned param, SourceLocation parameter) {
    auto delimiter = [&](unsigned a) {
      if (a + 1 == args.getNumMacroArguments())
        return use.range.getEnd();
      auto *first = args.getUnexpArgument(a);
      return first[MacroArgs::getArgLength(first)].getLocation();
    };
    auto left = param ? delimiter(param - 1) : use.range.getBegin();
    auto right = delimiter(param);
    if (!left.isMacroID() || !right.isMacroID() || sm.getFileID(left) != sm.getFileID(right))
      return;
    auto call = sm.getImmediateExpansionRange(left).getBegin();
    if (auto outer = expansion_at.lookup(call); outer && outer != use.index)
      receivers[outer].push_back(
          {use.index, parameter, sm.getImmediateSpellingLoc(left), sm.getImmediateSpellingLoc(right)});
  }

  // Match substitutions after all nested arguments have expanded.
  // With `#define ID(x) x`, `#define CALL(x) f(1 x, 2)` and
  // `#define FWD(x) ID(CALL(x))`, both calls surround the parameter
  // in `FWD`. Only `CALL` receives the argument directly. Keep each
  // occurrence if the receiving macro copies its parameter.
  void forward_arguments() {
    for (size_t pos = 0; pos < substitutions.size(); ++pos) {
      auto source = substitutions[pos];
      auto it = receivers.find(source.index);
      if (it == receivers.end())
        continue;
      const Receiver *inner = nullptr;
      for (const auto &receiver : it->second)
        if (sm.isBeforeInTranslationUnit(receiver.begin, source.parameter) &&
            sm.isBeforeInTranslationUnit(source.parameter, receiver.end) &&
            (!inner || sm.isBeforeInTranslationUnit(inner->begin, receiver.begin)))
          inner = &receiver;
      if (!inner)
        continue;
      substitutions[pos].forwarded = true;
      for (const auto &receiver : it->second) {
        if (receiver.begin != inner->begin || receiver.end != inner->end)
          continue;
        by_expansion[receiver.index].push_back(substitutions.size());
        substitutions.push_back({receiver.index, receiver.parameter, source.argument, pos});
      }
    }
    receivers.clear();
  }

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
    if (parent) {
      expansion_parents[id] = parent;
      writer.row(Rel::macro_parents, id, parent);
    }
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
    auto call = pending[slot].range.getBegin();
    bool pragma = pragma_replacements.contains(call);
    std::vector<bool> expanded(args.getNumMacroArguments());
    llvm::SmallVector<SourceRange, 4> changed(args.getNumMacroArguments());
    llvm::SmallVector<SourceLocation, 4> string_arguments(args.getNumMacroArguments());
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

      // Check the whole argument. With `#define E` and `#define M E 1`,
      // the argument `2 + M + 3` keeps both ends and the same number
      // of tokens. Only the position of `1` reveals the substitution.
      // Clang appends an end marker after the expanded tokens.
      if (!lang_opts.CPlusPlus) {
        auto n = MacroArgs::getArgLength(tokens.data());
        // A later expansion can pass the string to `_Pragma`.
        // Keep its supplier separate from an adjacent empty invocation.
        if (n == 1 && tok::isStringLiteral(tokens[0].getKind()))
          string_arguments[a] = tokens[0].getLocation();
        if (pragma || n != len || !std::equal(first, first + len, tokens.begin(), [](const Token &a, const Token &b) {
              return a.getLocation() == b.getLocation();
            }))
          changed[a] = SourceRange(first[0].getLocation(), first[len - 1].getLocation());
      }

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

      // Only the active body of `__VA_OPT__` supplies tokens. With
      // `#define DEBUG(...) __VA_OPT__("debug")`, the expansion of
      // `DEBUG()` in a pragma is empty. `DEBUG(x)` supplies a string.
      if (pragma)
        pragma_replacements[call].push_back(token.getLocation());
      if (!lang_opts.CPlusPlus && tok::isStringLiteral(token.getKind()))
        string_replacements[call].push_back({token.getLocation(), {}});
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
        // An empty argument leaves no token at the parameter. For
        // `#define ID(x) x` and `#define NIL`, the invocation `ID(NIL)`
        // supplies no part of a pragma attribute.
        if (pragma && pending[slot].args[param].after.empty())
          pragma_replacements[call].pop_back();
        if (changed[param].isValid()) {
          by_expansion[index].push_back(substitutions.size());
          substitutions.push_back({index, token.getLocation(), changed[param], {}});
        }
        if (!lang_opts.CPlusPlus) {
          if (string_arguments[param].isValid())
            string_replacements[call].push_back({token.getLocation(), string_arguments[param]});
          record_receiver(pending[slot], args, param, token.getLocation());
        }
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
        if (!lang_opts.CPlusPlus)
          string_replacements[call].push_back({token.getLocation(), {}});
        // Every token in the argument contributes to the string. Use
        // `#define STR(x) #x`, `#define TEXT(x) STR(x)` and `#define N 7`.
        // In `TEXT(1 + N + 2)`, the middle token comes from `N`. In
        // `STR(1 + N + 2)`, the preprocessor copies the name `N` as text.
        // A paste can also add a prefix to the string, as in `L ## #x`.
        // Keep the ordinary C tokens too. A later `_Pragma` can turn
        // the string back into separate tokens at these positions.
        for (unsigned j = 0; j < len; ++j) {
          auto loc = first[j].getLocation();
          if (!lang_opts.CPlusPlus || loc.isMacroID())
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
    if (!lang_opts.CPlusPlus && !pp.isParsingIfOrElifDirective()) {
      if (loc.isMacroID()) {
        if (Range.getEnd() != loc) {
          auto closing_parent = expansion_parent(Range.getEnd());
          if (closing_parent != parent || sm.isMacroArgExpansion(loc))
            mixed_calls.push_back({index, closing_parent, loc});
        }
        auto call = sm.getImmediateExpansionRange(loc).getBegin();
        if (expansion_at.contains(call))
          replacement_children[call].push_back(loc);
        // A nested invocation consumes its arguments. With
        // `#define FORWARD(a,b) PICK(a,b)` and `#define PICK(a,b) #a`,
        // a string passed at `b` never reaches the output of `FORWARD`.
        // Only the replacement of `PICK` can supply the final string.
        if (auto it = string_replacements.find(call); it != string_replacements.end()) {
          auto first = sm.getSpellingLoc(loc), last = sm.getSpellingLoc(Range.getEnd());
          llvm::erase_if(it->second, [&](StringOutput out) { return sm.isPointWithin(out.position, first, last); });
        }
      }
      if (mi && mi->isObjectLike())
        for (const auto &token : mi->tokens())
          if (tok::isStringLiteral(token.getKind()))
            string_replacements[loc].push_back({token.getLocation(), {}});
      if (in_pragma(loc)) {
        pragma_invocations.push_back(loc);
        if (mi)
          index_pragma_replacement(Range, *mi);
      } else
        invocations.push_back(loc);
    }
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
    if (!loc.isMacroID() || (token_inputs.empty() && pragma_sources.empty()))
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
        if (auto op = pragma_sources.find(token); op != pragma_sources.end() && sm.isWrittenInScratchSpace(spelling)) {
          // All decoded tokens depend on the complete string and its
          // operator. Check the spelling position for each quoted input.
          auto add = [&](uint32_t id) {
            if (recorded.insert(id).second)
              uses.push_back(id);
          };
          for (auto id : op->second.suppliers)
            add(id);
          for (auto id : op->second.indirect)
            add(id);
          quoted_inputs(op->second, spelling, add);
          continue;
        }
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

  // Keep the sources of each parser token together. For example, use
  // `#define JOIN(a, b) a##b`, `#define CAT(a, b) JOIN(a, b)` and
  // `#define N 7`. In `CAT(1, N)`, `JOIN` supplies the token `17`.
  // The argument `N` contributes to the spelling. Only the suppliers
  // can enclose a complete node.
  struct TokenSources {
    size_t first, past_suppliers, end;
    SourceLocation pragma;
  };
  std::vector<TokenSources> sources;
  std::vector<uint32_t> source_ids;
  std::vector<SourceLocation> invocations;
  llvm::DenseMap<uint32_t, llvm::SmallVector<uint32_t, 1>> empty_descendants;
  llvm::DenseMap<size_t, llvm::SmallVector<uint32_t, 1>> argument_gaps;
  struct Edge {
    uint32_t owner, use;
    SourceLocation after;
  };
  llvm::DenseMap<SourceLocation, llvm::SmallVector<Edge, 1>> edge_invocations;
  llvm::DenseSet<uint32_t> relocated;

  // Find each invocation that contributes to a token. A parent can
  // forward an expanded argument to another macro. For example, with
  // `#define ID(x) x`, `#define SEND(x) ID(x)` and `#define N 1`,
  // the token in `SEND(N)` passes through both `N` and `ID`. They
  // share the parent `SEND`. Keep both paths to the token.
  template <typename Add> void token_suppliers(SourceLocation loc, Add add) const {
    add(expansion_id(loc));
    for (auto arg = loc; arg.isMacroID() && sm.isMacroArgExpansion(arg); arg = sm.getImmediateSpellingLoc(arg))
      add(expansion_id(sm.getImmediateExpansionRange(arg).getBegin()));
  }

  // Distinguish the name of a macro from the invocation that encloses
  // its arguments. With `#define ADD(a,b) a + b`, `#define ALIAS ADD` and
  // `#define OUT(a,b) ALIAS(a,b)`, the closing parenthesis in `OUT(1,2)`
  // comes from `OUT`. Only `OUT` and `ADD` enclose both operands. Keep
  // `ALIAS` as an input to the plus sign in the replacement of `ADD`.
  void index_call_names() {
    for (auto call : mixed_calls) {
      auto id = expansion_ids[call.index];
      if (!id)
        continue;
      auto parent = expansion_parents.lookup(id);
      auto enclosing = parent;
      auto close = expansion_ids[call.closing_parent];
      // Start at the name and the closing parenthesis. The first
      // common invocation encloses the complete argument list.
      while (enclosing != close) {
        if (expansion_depth.lookup(enclosing) >= expansion_depth.lookup(close))
          enclosing = expansion_parents.lookup(enclosing);
        else
          close = expansion_parents.lookup(close);
      }
      if (enclosing != parent)
        enclosing_calls[id] = enclosing;
      // The name can also come from a parameter. With
      // `#define CALL(m,a,b) m(a,b)`, `#define ALIAS ADD` and
      // `#define ADD(a,b) a + b`, the invocation `CALL(ALIAS,1,2)`
      // passes the name `ADD` through the parameter `m`.
      token_suppliers(call.name, [&](uint32_t source) {
        while (source && source != enclosing) {
          name_inputs[id].push_back(source);
          source = expansion_parents.lookup(source);
        }
      });
    }
    mixed_calls.clear();
  }

  // Find the parent that supplied the complete invocation. A macro
  // that supplies only the name cannot enclose the arguments.
  uint32_t enclosing_expansion(uint32_t id) const {
    auto it = enclosing_calls.find(id);
    return it == enclosing_calls.end() ? expansion_parents.lookup(id) : it->second;
  }

  // Find the indirect inputs to a parser token or directive token.
  // With `#define SUM ADD` and `#define ADD(a,b) a + b`, only the plus
  // sign in `SUM(2,3)` depends on the name from `SUM`. Keep that
  // distinction when a directive quotes the entire expression.
  template <typename Add> void token_name_inputs(SourceLocation loc, Add add) const {
    if (!name_inputs.empty()) {
      // Follow each argument back to its own spelling. A token from
      // the replacement list also depends on the expanded macro name.
      for (auto token = loc; token.isMacroID();) {
        if (sm.isMacroArgExpansion(token)) {
          token = sm.getImmediateSpellingLoc(token);
          continue;
        }
        token = sm.getImmediateExpansionRange(token).getBegin();
        auto use = expansion_ids[expansion_at.lookup(token)];
        if (auto names = name_inputs.find(use); names != name_inputs.end())
          for (auto id : names->second)
            add(id);
      }
    }
  }

  template <typename Add> void indirect_inputs(SourceLocation loc, Add add) const {
    token_name_inputs(loc, add);
    generated_inputs(loc, add);
  }

  // Index the suppliers before the spelling inputs. A macro that
  // contributes to a pasted name can affect only part of the name.
  void index_sources(SourceLocation loc, llvm::DenseSet<uint32_t> &used) {
    size_t first = source_ids.size();
    auto add = [&](uint32_t id) {
      while (id && std::find(source_ids.begin() + first, source_ids.end(), id) == source_ids.end()) {
        source_ids.push_back(id);
        used.insert(id);
        id = enclosing_expansion(id);
      }
    };
    token_suppliers(loc, add);
    // With `#define TEXT "omp parallel num_threads(2 + 3)"`, the parser
    // reads the addition in `_Pragma(TEXT)` from a temporary buffer.
    // The operator identifies the expansion that supplied the string.
    auto pragma = pragma_of(loc);
    auto it = pragma_sources.find(pragma);
    if (it != pragma_sources.end())
      for (auto id : it->second.suppliers)
        add(id);
    size_t past_suppliers = source_ids.size();
    indirect_inputs(loc, add);
    sources.push_back({first, past_suppliers, source_ids.size(), pragma});
  }

  // A macro can change the order of the argument tokens. Sort the index
  // in the same order that the visitor uses to compare the first and
  // last positions of an expression.
  void index_macro_tokens() {
    emit_macro_spellings();
    auto before = [&](SourceLocation a, SourceLocation b) { return sm.isBeforeInTranslationUnit(a, b); };
    if (!std::is_sorted(macro_tokens.begin(), macro_tokens.end(), before))
      std::sort(macro_tokens.begin(), macro_tokens.end(), before);
    if (lang_opts.CPlusPlus)
      return;
    // A nested list closes before its parent. Search for attributes
    // in the order of their first tokens, as for the macro tokens.
    llvm::sort(attribute_items,
               [&](const auto &a, const auto &b) { return before(a.range.getBegin(), b.range.getBegin()); });
    forward_arguments();
    index_call_names();
    llvm::DenseSet<uint32_t> used;
    std::sort(pragma_invocations.begin(), pragma_invocations.end(), before);
    if (!pragma_operators.empty()) {
      std::sort(invocations.begin(), invocations.end(), before);
      index_pragma_sources(used);
    }
    sources.reserve(macro_tokens.size());
    for (auto loc : macro_tokens)
      index_sources(loc, used);

    // An empty expansion has no parser token. Keep its invocation
    // position separately. Exclude every invocation that contributed
    // a token, even if a macro moved that token to another argument.
    llvm::DenseSet<uint32_t> empty;
    llvm::erase_if(invocations, [&](SourceLocation loc) {
      auto id = expansion_ids[expansion_at.lookup(loc)];
      if (!id || used.contains(id))
        return true;
      auto file_loc = sm.getExpansionLoc(loc);
      count_lines(sm.getFileID(file_loc));
      if (directive_macros.contains(file_loc))
        return true;
      empty.insert(id);
      return false;
    });
    // The parser reads some pragma arguments as expressions. With
    // `#define EMPTY`, the addition in
    // `#pragma omp parallel num_threads(2 EMPTY + 3)` contains the gap
    // after `2`. Index that gap in the same way as an ordinary argument.
    // An attribute can supply tokens that the parser never reports.
    // Check the replacement list before treating an invocation as empty.
    for (auto loc : pragma_invocations) {
      auto id = expansion_ids[expansion_at.lookup(loc)];
      auto it = pragma_replacements.find(loc);
      if (id && !used.contains(id) && it != pragma_replacements.end() && it->second.empty()) {
        invocations.push_back(loc);
        empty.insert(id);
      }
    }
    // Keep each empty expansion at the position of its outermost
    // empty parent. With `#define E`, `#define EMPTY E` and
    // `#define CALL(x) f(x)`, the last token in the argument of
    // `CALL(1 EMPTY)` is `EMPTY`. Its child `E` has the same gap
    // after `1` even if Clang orders `E` after the written argument.
    llvm::erase_if(invocations, [&](SourceLocation loc) {
      auto id = expansion_ids[expansion_at.lookup(loc)];
      auto outer = id;
      while (empty.contains(expansion_parents.lookup(outer)))
        outer = expansion_parents.lookup(outer);
      if (outer == id)
        return false;
      empty_descendants[outer].push_back(id);
      return true;
    });
    if (pragma_operators.empty() || !std::is_sorted(invocations.begin(), invocations.end(), before))
      std::sort(invocations.begin(), invocations.end(), before);
  }

  // Find the positions inside a node before converting the endpoints
  // to file locations. Two calls in one expansion can have identical
  // file locations and different separators.
  template <typename Visit>
  void positions_in(const std::vector<SourceLocation> &positions, SourceRange range, SourceRange skip,
                    Visit visit) const {
    if (range.isInvalid() || positions.empty())
      return;
    auto before = [&](SourceLocation a, SourceLocation b) { return sm.isBeforeInTranslationUnit(a, b); };
    auto it = std::lower_bound(positions.begin(), positions.end(), range.getBegin(), before);
    auto last = std::upper_bound(it, positions.end(), range.getEnd(), before);
    for (; it != last; ++it) {
      if (skip.isValid() && !before(*it, skip.getBegin()) && !before(skip.getEnd(), *it))
        continue;
      visit(it - positions.begin());
    }
  }

  // Find each side of an empty argument in the replacement list.
  // With `#define EMPTY` and `#define CALL(x) f(1 x, 2)`, the tokens
  // at the gap in `CALL(EMPTY)` are `1` and the comma. With
  // `#define PASS(x) f(x, 2)`, the same tokens surround the gap in
  // `PASS(1 EMPTY)`. Only the second example has a token from `x`.
  struct ArgumentGap {
    const Substitution *sub;
    SourceLocation invocation;
    uint32_t use;
    std::optional<size_t> left, right;
    llvm::SmallVector<SourceLocation, 2> copy;
  };

  // Compare a parser token with a gap at the first substitution where
  // their positions differ. With `#define EMPTY`, `#define PASS(x) CALL(x)`
  // and `#define CALL(y) f(y)`, the token `1` and the gap in `PASS(1 EMPTY)`
  // both pass through `y` and `x`. Compare them in the written argument.
  bool before_gap(SourceLocation token, const ArgumentGap &gap) const {
    for (auto *sub = gap.sub;; sub = &substitutions[*sub->outer]) {
      SourceLocation param;
      bool argument = token.isMacroID() && sm.isMacroArgExpansion(token, &param);
      auto written = sm.getImmediateSpellingLoc(argument ? param : token);
      if (!argument || written != sub->parameter)
        return sm.isBeforeInTranslationUnit(written, sub->parameter);
      token = sm.getImmediateSpellingLoc(token);
      if (!sub->outer)
        return sm.isBeforeInTranslationUnit(token, gap.invocation);
      // Another macro can expand beside a forwarded parameter. With
      // `#define NIL`, `#define N 2`, `#define ID(x) x` and
      // `#define WRAP(x) ID(1 x + N)`, compare the gap in `WRAP(NIL)`
      // with the use of `N` in `WRAP`. The definition of `N` can occur
      // on either side of the definition of `WRAP`.
      while (token.isMacroID() && !sm.isMacroArgExpansion(token)) {
        auto call = sm.getImmediateExpansionRange(token).getBegin();
        if (expansion_at.lookup(call) == substitutions[*sub->outer].index)
          break;
        token = call;
      }
    }
  }

  // Save the position of one copy of an argument. An empty expansion
  // can lie between two tokens or at either end of the argument.
  void save_gap(const ArgumentGap &gap) {
    if (gap.left && gap.right) {
      if (*gap.left + 1 == *gap.right) {
        argument_gaps[*gap.right].push_back(gap.use);
        relocated.insert(gap.use);
      }
    } else if (gap.left || gap.right) {
      // In `return ID(1 EMPTY);` with `#define ID(x) x` and
      // `#define EMPTY`, only `1` remains. The return statement
      // extends outside `ID`. The literal alone has no gap.
      auto token = macro_tokens[gap.left ? *gap.left : *gap.right];
      edge_invocations[token].push_back({expansion_ids[gap.sub->index], gap.use, gap.left ? token : SourceLocation()});
      relocated.insert(gap.use);
    }
  }

  // Find the invocation written in the argument so each use of the
  // corresponding parameter can receive its own gap.
  SourceLocation argument_root(SourceLocation root) const {
    while (root.isMacroID()) {
      auto call = sm.getImmediateExpansionRange(root).getBegin();
      // Stop at an argument boundary. With `#define EMPTY`,
      // `#define ID(x) x` and `#define WRAP 0 + ID(1 EMPTY)`,
      // `WRAP` spells `EMPTY` but `ID` receives it. Keep the gap
      // in the argument of `ID` so the addition includes it.
      auto id = expansion_ids[expansion_at.lookup(root)];
      auto parent = expansion_ids[expansion_at.lookup(call)];
      if (!parent || expansion_parents.lookup(id) != parent)
        break;
      root = call;
    }
    return root;
  }

  // Locate the parser tokens next to an empty expansion. Only a
  // node that contains the gap can depend on the invocation.
  void index_argument_edges() {
    // With `#define NIL`, `#define MIX NIL 1` and `#define CALL(x) f(x)`,
    // the argument of `CALL(MIX)` contains the name `MIX`. The position
    // of `NIL` in its replacement list puts the gap before `1`. Search
    // by the name in the argument and compare tokens at the actual gap.
    llvm::DenseMap<SourceLocation, llvm::SmallVector<SourceLocation, 1>> at_argument;
    std::vector<SourceLocation> roots;
    for (auto loc : invocations) {
      auto root = argument_root(loc);
      auto &locations = at_argument[root];
      if (locations.empty())
        roots.push_back(root);
      locations.push_back(loc);
    }
    std::sort(roots.begin(), roots.end(),
              [&](SourceLocation a, SourceLocation b) { return sm.isBeforeInTranslationUnit(a, b); });
    std::vector<ArgumentGap> gaps;
    llvm::DenseMap<uint32_t, llvm::SmallVector<size_t, 1>> by_owner;
    for (auto &sub : substitutions) {
      if (sub.forwarded)
        continue;
      auto *original = &sub;
      while (original->outer)
        original = &substitutions[*original->outer];
      positions_in(roots, sub.argument, {}, [&](size_t i) {
        auto id = expansion_ids[expansion_at.lookup(roots[i])];
        if (expansion_parents.lookup(id) == expansion_ids[original->index]) {
          for (auto loc : at_argument.find(roots[i])->second) {
            by_owner[sub.index].push_back(gaps.size());
            gaps.push_back({&sub, loc, expansion_ids[expansion_at.lookup(loc)], {}, {}, {}});
          }
        }
      });
    }
    if (gaps.empty())
      return;

    for (size_t i = 0; i < macro_tokens.size(); ++i) {
      auto loc = macro_tokens[i];
      llvm::SmallVector<SourceLocation, 2> copy;
      while (loc.isMacroID()) {
        SourceLocation param;
        bool argument = sm.isMacroArgExpansion(loc, &param);
        auto body = argument ? param : loc;
        if (!body.isMacroID())
          break;
        auto call = sm.getImmediateExpansionRange(body).getBegin();
        auto at = by_owner.find(expansion_at.lookup(call));
        if (at != by_owner.end()) {
          for (auto pos : at->second) {
            auto &gap = gaps[pos];
            // With `#define EMPTY`, `#define ID(x) x` and
            // `#define TWO(x) f(x) + g(x)`, the compiler expands
            // `ID(1 EMPTY)` once in `TWO(ID(1 EMPTY))`. The two
            // occurrences of `x` in `TWO` give the gap two positions.
            if (gap.copy != copy) {
              save_gap(gap);
              gap.left.reset();
              gap.right.reset();
              gap.copy = copy;
            }
            if (before_gap(loc, gap))
              gap.left = i;
            else if (!gap.right)
              gap.right = i;
          }
        }
        if (argument)
          copy.push_back(param);
        loc = argument ? sm.getImmediateSpellingLoc(loc) : call;
      }
    }

    for (auto &gap : gaps)
      save_gap(gap);
  }

  // Find invocations between adjacent tokens in one macro argument.
  // For example, use `#define EMPTY` and `#define CALL(a, b) f(a, b)`.
  // In `return CALL(1 EMPTY + 2, 3 + 4);`, the addition, the call and
  // the return statement all contain the gap between `1` and `+`.
  // The other argument has no link to `EMPTY`, even if the macro
  // reverses the arguments. Index each gap by its second token.
  template <typename Spelling> void index_argument_invocations(Spelling spelling) {
    if (invocations.empty())
      return;
    index_argument_edges();
    for (size_t i = 1; i < macro_tokens.size(); ++i) {
      auto left = macro_tokens[i - 1], right = macro_tokens[i];
      if (sm.getExpansionLoc(left) != sm.getExpansionLoc(right))
        continue;
      for (auto part = spelling(SourceRange(left, right)); part.isValid(); part = spelling(part))
        positions_in(invocations, part, {}, [&](size_t j) {
          auto id = expansion_ids[expansion_at.lookup(invocations[j])];
          argument_gaps[i].push_back(id);
          relocated.insert(id);
        });
    }
  }

  // Check that one copy of the argument encloses the node. With
  // `#define S "a"` and `#define TWICE(x) x x`, Clang joins the two
  // copies in `TWICE(S)` into one literal. Only `TWICE` encloses it.
  // The separate positions of `x` distinguish the copies of `S`.
  bool same_copy(uint32_t use, SourceLocation first, SourceLocation last) const {
    auto owns = [&](SourceLocation parameter) {
      for (auto owner = expansion_id(parameter); owner; owner = enclosing_expansion(owner))
        if (owner == use)
          return true;
      return false;
    };
    while (first != last && first.isMacroID() && last.isMacroID()) {
      SourceLocation left, right;
      if (!sm.isMacroArgExpansion(first, &left) || !sm.isMacroArgExpansion(last, &right))
        break;
      // With `#define ID(x) x` and `#define SUM(a, b) ID(a + b)`,
      // the operands of `SUM(1, 2)` reach `ID` in the same argument.
      // Check `ID` before following the operands back to `a` and `b`.
      if (owns(left) && (left == right || owns(right)))
        return true;
      if (left != right)
        return false;
      first = sm.getImmediateSpellingLoc(first);
      last = sm.getImmediateSpellingLoc(last);
    }
    return true;
  }

  // Keep the written tokens that a type shares with a declaration
  // separate from names and attributes that belong only to the declaration.
  struct TypeTokens {
    unsigned leading_cvr = 0;
    SourceLocation scalar, first_declarator, placeholder, vector, mode;
    bool builtin = false;
    SourceRange declarator;
    llvm::SmallVector<SourceLocation, 2> names, parameter_lists;
    llvm::SmallVector<SourceRange, 1> function_items;
    llvm::SmallVector<SourceRange, 2> excluded;
    llvm::SmallVector<SourceRange, 4> parts;
  };

  // Match each convention only if Clang has the corresponding kind.
  // A release can support `preserve_none` without `riscv_vls_cc`.
  template <typename Kind, typename CC>
  static auto preserve_none(Kind kind, CC cc) -> decltype(Kind::AT_PreserveNone, std::optional<bool>()) {
    if (kind == Kind::AT_PreserveNone)
      return cc == CC::CC_PreserveNone;
    return std::nullopt;
  }
  static std::optional<bool> preserve_none(...) { return std::nullopt; }

  template <typename Kind, typename CC>
  static auto riscv_vector(Kind kind, CC cc) -> decltype(Kind::AT_RISCVVectorCC, std::optional<bool>()) {
    if (kind == Kind::AT_RISCVVectorCC)
      return cc == CC::CC_RISCVVectorCall;
    return std::nullopt;
  }
  static std::optional<bool> riscv_vector(...) { return std::nullopt; }

  // All vector lengths in `riscv_vls_cc` use the same attribute name.
  // Compare only the part before the length in the convention name.
  template <typename Kind, typename CC>
  static auto riscv_vls(Kind kind, CC cc) -> decltype(Kind::AT_RISCVVLSCC, std::optional<bool>()) {
    if (kind == Kind::AT_RISCVVLSCC)
      return FunctionType::getNameForCallConv(cc).split('(').first ==
             FunctionType::getNameForCallConv(CC::CC_RISCVVLSCall_128).split('(').first;
    return std::nullopt;
  }
  static std::optional<bool> riscv_vls(...) { return std::nullopt; }

  // Check attributes that Clang stores as flags on a function type.
  // For example, on x86 Clang can put `no_caller_saved_registers`
  // on both the declaration and the type. Only the type flag shows
  // that the attribute affects calls. Other attributes can have
  // their own `AttributedTypeLoc` instead of a flag. An empty result
  // means that the attribute has no corresponding flag. A false
  // value means that the function type does not have the flag.
  std::optional<bool> function_flag(AttributeCommonInfo::Kind kind, FunctionType::ExtInfo info) const {
    switch (kind) {
    case AttributeCommonInfo::AT_NoReturn:
      return info.getNoReturn();
    case AttributeCommonInfo::AT_AnyX86NoCallerSavedRegisters:
      return info.getNoCallerSavedRegs();
    case AttributeCommonInfo::AT_AnyX86NoCfCheck:
      return info.getNoCfCheck();
    case AttributeCommonInfo::AT_Regparm:
      return info.getHasRegParm();
    case AttributeCommonInfo::AT_CmseNSCall:
      return info.getCmseNSCall();
    case AttributeCommonInfo::AT_NSReturnsRetained:
      return info.getProducesResult();
    // Clang can drop the attribute location when it applies a second
    // attribute. On x86-64 Linux, the declaration
    // `void f(void) __attribute__((ms_abi, noreturn));` still has
    // both flags. Clang uses `CC_C` for the native convention, but
    // some targets also use `CC_C` after ignoring an attribute.
    case AttributeCommonInfo::AT_MSABI:
    case AttributeCommonInfo::AT_SysVABI:
    case AttributeCommonInfo::AT_CDecl: {
      const auto &target = pp.getTargetInfo();
      auto convention = CC_C;
      if (kind == AttributeCommonInfo::AT_MSABI && !target.getTriple().isOSWindows())
        convention = CC_Win64;
      if (kind == AttributeCommonInfo::AT_SysVABI && target.getTriple().isOSWindows())
        convention = CC_X86_64SysV;
      return info.getCC() == convention && target.checkCallingConvention(convention) == TargetInfo::CCCR_OK;
    }
    case AttributeCommonInfo::AT_FastCall:
      return info.getCC() == CC_X86FastCall;
    case AttributeCommonInfo::AT_StdCall:
      return info.getCC() == CC_X86StdCall;
    case AttributeCommonInfo::AT_ThisCall:
      return info.getCC() == CC_X86ThisCall;
    case AttributeCommonInfo::AT_VectorCall:
      return info.getCC() == CC_X86VectorCall;
    case AttributeCommonInfo::AT_RegCall:
      return info.getCC() == CC_X86RegCall;
    case AttributeCommonInfo::AT_Pascal:
      return info.getCC() == CC_X86Pascal;
    case AttributeCommonInfo::AT_Pcs:
      return info.getCC() == CC_AAPCS || info.getCC() == CC_AAPCS_VFP;
    case AttributeCommonInfo::AT_AArch64VectorPcs:
      return info.getCC() == CC_AArch64VectorCall;
    case AttributeCommonInfo::AT_AArch64SVEPcs:
      return info.getCC() == CC_AArch64SVEPCS;
    case AttributeCommonInfo::AT_IntelOclBicc:
      return info.getCC() == CC_IntelOclBicc;
    case AttributeCommonInfo::AT_SwiftCall:
      return info.getCC() == CC_Swift;
    case AttributeCommonInfo::AT_SwiftAsyncCall:
      return info.getCC() == CC_SwiftAsync;
    case AttributeCommonInfo::AT_PreserveMost:
      return info.getCC() == CC_PreserveMost;
    case AttributeCommonInfo::AT_PreserveAll:
      return info.getCC() == CC_PreserveAll;
    case AttributeCommonInfo::AT_M68kRTD:
      return info.getCC() == CC_M68kRTD;
    default:
      if (auto match = preserve_none(kind, info.getCC()))
        return match;
      if (auto match = riscv_vector(kind, info.getCC()))
        return match;
      return riscv_vls(kind, info.getCC());
    }
  }

  // Keep effects out of unrelated types even if Clang dropped the
  // attribute. Clang versions without effects use the fallback below.
  template <typename Kind> static auto function_effect_attribute(Kind kind) -> decltype(Kind::AT_NonBlocking, bool()) {
    return kind == Kind::AT_NonBlocking || kind == Kind::AT_NonAllocating || kind == Kind::AT_Blocking ||
           kind == Kind::AT_Allocating;
  }
  static bool function_effect_attribute(...) { return false; }

  struct FunctionEffectInfo {
    StringRef name;
    AttributeCommonInfo::Kind attribute, conditional;
  };
  using FunctionEffects = llvm::SmallVector<FunctionEffectInfo, 2>;

  // Read the effects on the prototype for both the type ID and
  // the written attribute. With `#define OFF 0`, Clang records
  // `void f(void) __attribute__((nonblocking(OFF)));` as a blocking
  // function. Keep the semantic effect and accept its conditional
  // spelling when matching the tokens. Clang versions without the
  // effects API use the empty result below.
  template <typename Prototype, typename Attr = AttributeCommonInfo>
  static auto function_effects(const Prototype *proto)
      -> decltype(proto->getFunctionEffects().effects(), FunctionEffects()) {
    FunctionEffects effects;
    for (auto effect : proto->getFunctionEffects().effects()) {
      using Kind = decltype(effect.kind());
      auto attribute = Attr::UnknownAttribute, conditional = Attr::UnknownAttribute;
      switch (effect.kind()) {
      case Kind::NonBlocking:
        attribute = Attr::AT_NonBlocking;
        break;
      case Kind::NonAllocating:
        attribute = Attr::AT_NonAllocating;
        break;
      case Kind::Blocking:
        attribute = Attr::AT_Blocking;
        conditional = Attr::AT_NonBlocking;
        break;
      case Kind::Allocating:
        attribute = Attr::AT_Allocating;
        conditional = Attr::AT_NonAllocating;
        break;
      }
      effects.push_back({effect.name(), attribute, conditional});
    }
    return effects;
  }
  static FunctionEffects function_effects(...) { return {}; }

  struct FunctionComponent {
    FunctionTypeLoc location;
    const FunctionType *type = nullptr;
    llvm::SmallVector<SourceRange, 1> groups;
    llvm::SmallVector<SourceLocation, 1> attributes;
    FunctionEffects effects;
    bool included = false;
  };
  using FunctionTokens = llvm::SmallVector<FunctionComponent, 1>;

  // Find the function that owns an attribute before checking its flags.
  // With `#define NR __attribute__((noreturn))`, both functions in
  // `NR void (NR *factory(int))(void);` have the same flag. The first
  // `NR` applies to `factory`. The second is inside the parentheses
  // around the pointer and applies to the returned function type.
  // Clang visits the innermost group first. Each group belongs to
  // the next function in the chain of types.
  const FunctionComponent *function_at(const FunctionTokens &functions, SourceLocation name) const {
    for (const auto &function : functions)
      for (auto group : function.groups)
        if (sm.isPointWithin(name, group.getBegin(), group.getEnd()))
          return &function;
    return functions.empty() ? nullptr : &functions.front();
  }

  // Find the written attributes of a function type. Clang can omit
  // the attribute from the range of the type. With
  // `#define NR __attribute__((noreturn))` and `#define FN(x) void x(void)`,
  // the function types in `NR FN(a);` and `FN(b) NR;` each use both
  // macros. Keep each complete list so that its delimiters count too.
  void function_attributes(TypeTokens &type, const FunctionTokens &functions, SourceRange header,
                           SourceRange skip) const {
    if (header.isInvalid() || functions.empty())
      return;
    auto it = llvm::lower_bound(attribute_items, header.getBegin(), [&](const auto &item, SourceLocation start) {
      return sm.isBeforeInTranslationUnit(item.range.getBegin(), start);
    });
    for (; it != attribute_items.end() && !sm.isBeforeInTranslationUnit(header.getEnd(), it->range.getBegin()); ++it) {
      auto name = it->range.getBegin();
      auto contains = [&](SourceRange part) {
        return part.isValid() && sm.isPointWithin(name, part.getBegin(), part.getEnd());
      };
      // A callback can have its own `noreturn`. With
      // `#define NR __attribute__((noreturn))`, Clang ignores the
      // first attribute in `void f(int NR x, void NR (*cb)(void));`.
      // Only the second attribute belongs to the callback type.
      if (it->list.isInvalid() || contains(skip) ||
          llvm::any_of(functions,
                       [&](const auto &fn) { return fn.location && contains(fn.location.getParensRange()); }) ||
          (it->brace.isValid() && sm.isBeforeInTranslationUnit(header.getBegin(), it->brace)))
        continue;
      auto written = llvm::find_if(functions, [&](const auto &fn) {
        return llvm::any_of(fn.attributes,
                            [&](SourceLocation loc) { return sm.isPointWithin(loc, name, it->range.getEnd()); });
      });
      auto *owner = written != functions.end() ? &*written : function_at(functions, name);
      bool effect = it->kind != AttributeCommonInfo::UnknownAttribute && llvm::any_of(owner->effects, [&](auto e) {
                      return it->kind == e.attribute || it->kind == e.conditional;
                    });
      // Even an ignored convention can have a source position. On
      // x86-64 Linux, Clang keeps the attribute in
      // `void f(void) __attribute__((fastcall));` but the function
      // uses the default convention. Check the actual type as well.
      auto flag = function_flag(it->kind, owner->type->getExtInfo());
      if (!flag.value_or(written != functions.end() || effect))
        continue;
      if (!owner->included) {
        type.excluded.push_back(it->range);
        continue;
      }
      if (auto list = attribute_lists.find(it->list); list != attribute_lists.end()) {
        type.function_items.push_back(it->range);
        type.parts.push_back(list->second.range);
      }
    }
  }

  // Keep the type contribution when Clang also reports an attribute
  // on the declaration. Match the exact item in a mixed list.
  bool function_item(const TypeTokens &type, SourceLocation name) const {
    return llvm::any_of(type.function_items,
                        [&](SourceRange item) { return sm.isPointWithin(name, item.getBegin(), item.getEnd()); });
  }

  // Exclude the identifiers in the first list of an old-style
  // definition. In `int f(a, b) int b, a; { return a; }`, Clang
  // locates each parameter in the later declaration. In the first
  // list each identifier precedes a comma or the closing parenthesis.
  void old_parameter_names(SourceRange list, TypeTokens &type) const {
    positions_in(macro_tokens, list, {}, [&](size_t i) {
      auto name = macro_tokens[i];
      auto next = delimiters.lookup(name);
      if (next.isValid() && sm.isPointWithin(next, list.getBegin(), list.getEnd()))
        type.names.push_back(name);
    });
  }

  // Recover the written components that Clang omits from the type
  // range. With `#define U unsigned` and `#define W 17`, Clang can
  // report only `_BitInt` in `U _BitInt(W) x;`. The sign and the
  // complete width expression both contribute to the type.
  void type_parts(TypeTokens &type, SourceRange range) const {
    bool use_range = true;
    auto add = [&](SourceRange part) {
      if (part.isValid() && (!use_range || !sm.isPointWithin(part.getBegin(), range.getBegin(), range.getEnd()) ||
                             !sm.isPointWithin(part.getEnd(), range.getBegin(), range.getEnd())))
        type.parts.push_back(part);
    };
    // Count each qualifier once, including a literal keyword. With
    // `#define T int *`, the use of `T` in `const T p;` supplies only
    // part of the type because the caller supplies `const`.
    auto anchor = type.first_declarator.isValid() ? type.first_declarator : range.getBegin();
    if (type.leading_cvr)
      if (auto it = leading_qualifiers.find(anchor); it != leading_qualifiers.end())
        for (auto q : it->second)
          if (q.mask & type.leading_cvr)
            add(q.token);
    if (type.scalar.isValid()) {
      auto key = scalar_anchors.lookup(type.scalar);
      if (auto it = scalar_modifiers.find(key.isValid() ? key : type.scalar); it != scalar_modifiers.end()) {
        // In `unsigned const int *p;`, the pointer includes `const`.
        // The separate `unsigned int` type uses the scalar tokens
        // and any attribute that changes the type, such as `mode`.
        use_range = !type.builtin;
        for (auto token : it->second)
          add(token);
      }
      if (auto end = width_ends.lookup(type.scalar); end.isValid())
        add({type.scalar, end});
    }
    if (type.vector.isValid()) {
      add(vector_attributes.lookup(type.vector));
      if (type.declarator.isValid()) {
        SourceRange suffix;
        declarator_end(type.declarator.getEnd(), &suffix);
        if (suffix.isValid()) {
          if (type.declarator.getBegin() != type.declarator.getEnd())
            add(type.declarator);
          add(suffix);
        }
      }
    }
    if (type.mode.isValid())
      add(mode_attributes.lookup(type.mode));
    if (type.parts.empty())
      return;
    // One type can have several separate parts. In
    // `int a __attribute__((vector_size(16)));` the attribute follows
    // the name. Keep the two parts separate. Merge overlaps so that
    // each token and each empty invocation is checked once.
    if (use_range)
      type.parts.push_back(range);
    merge_type_ranges(type.parts, true);
  }

  // Combine overlapping ranges so duplicate or nested attributes
  // have only two outer boundaries for empty invocations.
  void merge_type_ranges(llvm::SmallVectorImpl<SourceRange> &ranges, bool include_gaps = false) const {
    if (ranges.size() < 2)
      return;
    llvm::sort(ranges,
               [&](SourceRange a, SourceRange b) { return sm.isBeforeInTranslationUnit(a.getBegin(), b.getBegin()); });
    size_t count = 0;
    for (auto part : ranges) {
      // With `#define Q const` and `#define E`, the pointer in
      // `sizeof(Q E int *)` uses both `Q` and `int`. Join the two
      // ranges across `E` only if no parser token separates them.
      // Keep gaps between excluded ranges available to the type.
      if (!count || (sm.isBeforeInTranslationUnit(ranges[count - 1].getEnd(), part.getBegin()) &&
                     (!include_gaps || possible_gaps.lookup(part.getBegin()) != ranges[count - 1].getEnd())))
        ranges[count++] = part;
      else if (sm.isBeforeInTranslationUnit(ranges[count - 1].getEnd(), part.getEnd()))
        ranges[count - 1].setEnd(part.getEnd());
    }
    ranges.resize(count);
  }

  // Exclude a complete attribute list only if all items belong to
  // the declaration. With `#define UNUSED unused` and `#define N 16`,
  // the pointer in `int __attribute__((UNUSED, vector_size(N))) *p;`
  // still needs `N` because the attribute changes the element type.
  void exclude_attribute_lists(TypeTokens &type, SourceRange range) const {
    // Clang omits ignored attributes from the declaration. With
    // `#define IGN __attribute__((unknown))`, the declaration
    // `int IGN *p;` uses `IGN`. The pointer type does not.
    auto ignore = [&](SourceRange part) {
      auto it = llvm::lower_bound(attribute_items, part.getBegin(), [&](const auto &item, SourceLocation start) {
        return sm.isBeforeInTranslationUnit(item.range.getBegin(), start);
      });
      for (; it != attribute_items.end() && !sm.isBeforeInTranslationUnit(part.getEnd(), it->range.getBegin()); ++it) {
        if (!it->declaration || function_item(type, it->range.getBegin()))
          continue;
        // A statement expression can contain a separate declaration.
        // With `#define U __attribute__((unused))`, the operand in
        // `__typeof__(({ int x U; x; })) *p;` includes the declaration
        // of `x`. Keep `U` on the type of `p`.
        if (it->brace.isValid() && sm.isPointWithin(it->brace, part.getBegin(), part.getEnd()))
          continue;
        if (!sm.isBeforeInTranslationUnit(part.getEnd(), it->range.getEnd()))
          type.excluded.push_back(it->range);
      }
    };
    if (type.parts.empty())
      ignore(range);
    else
      for (auto part : type.parts)
        ignore(part);
    for (auto &item : type.excluded) {
      auto it = attribute_lists.find(item.getBegin());
      if (it == attribute_lists.end())
        continue;
      auto declared = [&](SourceLocation name) {
        return llvm::any_of(type.excluded, [&](SourceRange other) { return other.getBegin() == name; });
      };
      if (llvm::all_of(it->second.names, declared))
        item = it->second.range;
    }
    merge_type_ranges(type.excluded);
  }

  // Report each invocation once for the node and its declaration
  // reuse key. Count the tokens from each invocation. For example,
  // with `#define N 1` and `#define DUP(x) x + x`, both ends of
  // `DUP(N)` come from `N`. Only `DUP` also supplies the plus sign.
  template <typename Record>
  void macro_dependencies(SourceRange range, SourceRange skip, Record record, SourceLocation delimiter = {},
                          bool statement_or_decl = false, llvm::ArrayRef<SourceRange> hints = {},
                          const TypeTokens *type = nullptr) const {
    if (lang_opts.CPlusPlus || range.isInvalid())
      return;
    llvm::SmallDenseMap<uint32_t, unsigned, 4> count;
    llvm::SmallVector<uint32_t, 4> order;
    unsigned tokens = 0;
    auto add = [&](uint32_t id, bool supplied) {
      auto [entry, fresh] = count.try_emplace(id, 0);
      if (fresh)
        order.push_back(id);
      entry->second += supplied;
    };
    auto empty = [&](uint32_t id) {
      if (count.try_emplace(id, 0).second)
        record(id, "Invocation");
    };
    auto invocation = [&](uint32_t id) {
      empty(id);
      if (auto it = empty_descendants.find(id); it != empty_descendants.end())
        for (auto child : it->second)
          empty(child);
    };
    auto add_gap = [&](size_t i) {
      if (auto gap = argument_gaps.find(i); gap != argument_gaps.end())
        for (auto id : gap->second)
          invocation(id);
    };
    auto begin = range.getBegin(), end = range.getEnd();
    auto written = [&](const auto &positions, SourceRange omitted, auto visit) {
      if (type && !type->parts.empty()) {
        for (auto part : type->parts)
          positions_in(positions, part, omitted, visit);
      } else
        positions_in(positions, range, omitted, visit);
    };
    if (type && !type->parts.empty()) {
      begin = type->parts.front().getBegin();
      end = type->parts.back().getEnd();
    }
    auto pragma = pragma_of(begin);
    if (pragma.isValid() && pragma != pragma_of(end))
      pragma = {};
    auto comma = skip.isValid() ? delimiters.lookup(skip.getEnd()) : SourceLocation();
    auto declaration_only = [&](SourceLocation token) -> SourceRange {
      if (!type)
        return {};
      for (auto group : type->excluded)
        if (sm.isPointWithin(token, group.getBegin(), group.getEnd()))
          return group;
      // In `void f(register int a[static 4]);`, the parameter list
      // contains the storage class `register`. The brackets put
      // `static` and `4` in the array type and the function type.
      if (token != type->placeholder)
        if (auto it = declaration_keywords.find(token); it != declaration_keywords.end())
          if (it->second.isInvalid() || !sm.isPointWithin(it->second, begin, end) ||
              llvm::is_contained(type->parameter_lists, it->second))
            return token;
      return {};
    };
    size_t previous = macro_tokens.size();
    llvm::SmallVector<Edge, 2> edges;
    auto read_token = [&](size_t i) {
      auto source = sources[i];
      // With `#define N 2` and `#pragma omp parallel num_threads(N + 3)`,
      // the directive and its addition depend on `N`. The enclosing
      // block spans the directive but has no token from `N` of its own.
      if (source.pragma != pragma)
        return;
      auto token = macro_tokens[i];
      auto excluded = declaration_only(token);
      // Keep the position of a name after excluding its token from
      // the type. With `#define E` and `#define A(x) int a x [3]`,
      // the array type in `A(E);` includes the gap between `a` and `[`.
      if (excluded.isInvalid() && (!type || !llvm::is_contained(type->names, token))) {
        ++tokens;
        for (size_t j = source.first; j < source.end; ++j)
          add(source_ids[j], j < source.past_suppliers);
      }
      // Keep gaps outside a declaration attribute. With `#define E`
      // and `#define D(x) int __attribute__((unused)) x *p`, the
      // pointer in `D(E);` includes the gap after the attribute.
      // An invocation inside the attribute does not affect the pointer.
      bool before = excluded.isInvalid() || token == excluded.getBegin();
      bool after = excluded.isInvalid() || token == excluded.getEnd();
      if (before && i == previous + 1)
        add_gap(i);
      if (auto at = edge_invocations.find(token); at != edge_invocations.end())
        for (auto edge : at->second) {
          if (edge.after.isInvalid() ? !before : !after)
            continue;
          // With `#define E` and `#define SEP(x) x ,`, the comma in
          // `int a SEP(E) b;` introduces `b`. The gap before the comma
          // ends the declarator of `a`. Also exclude a gap before a
          // statement or declaration, or after its final delimiter.
          if (edge.after.isInvalid() && (token == comma || (statement_or_decl && token == begin)))
            continue;
          if (statement_or_decl && edge.after == end && delimiter.isInvalid())
            continue;
          edges.push_back(edge);
        }
      previous = after ? i : macro_tokens.size();
    };
    written(macro_tokens, skip, read_token);
    // Clang reports a loop hint as an attribute. With
    // `#define LOOP _Pragma("clang loop unroll_count(4)")` and
    // `#define BOTH LOOP for (;;) break`, the statement in `BOTH;`
    // depends on both macros. Count the hint once so only `BOTH`
    // supplies the full statement, including the loop.
    llvm::SmallVector<uint32_t, 2> hint_invocations;
    for (auto hint : hints) {
      ++tokens;
      pragma_dependencies(hint, [&](uint32_t id, llvm::StringRef kind) {
        if (kind == "Invocation")
          hint_invocations.push_back(id);
        else
          add(id, kind == "Full");
      });
    }
    for (auto id : hint_invocations)
      invocation(id);
    if (pragma.isValid()) {
      // The directive includes the operator. With `#define APPLY(x) _Pragma(x)`
      // and `#define TEXT "omp parallel num_threads(2 + 3)"`, both macros
      // in `APPLY(TEXT)` supply the complete addition. Only `APPLY` also
      // supplies `_Pragma`, so `TEXT` supplies part of the directive.
      if (auto it = pragma_sources.find(pragma); it != pragma_sources.end()) {
        const auto &op = it->second;
        if (begin == pragma) {
          ++tokens;
          for (size_t i = 0; i < op.operator_suppliers; ++i)
            add(op.suppliers[i], true);
          for (auto id : op.indirect)
            add(id, false);
          for (auto id : op.operands)
            invocation(id);
          for (auto gap : op.gaps)
            invocation(gap.second);
        } else if (!op.gaps.empty())
          quoted_inputs(op, {sm.getSpellingLoc(begin), sm.getSpellingLoc(end)}, nullptr, invocation);
      }
    }
    bool enclosed = begin.isMacroID() && end.isMacroID() && sm.getExpansionLoc(begin) == sm.getExpansionLoc(end);
    // A node can extend beyond one substitution inside a larger macro.
    // With `#define ID(x) x`, `#define EMPTY` and `#define WRAP 0 + ID(1 EMPTY)`,
    // the addition extends beyond `ID` even though `WRAP` supplies all
    // its tokens. Only the literal `1` stays entirely inside `ID`.
    // With `#define RET(x) return x` and `#define EMPTY`, the caller
    // supplies the semicolon in `RET(EMPTY);`. The gap after `return`
    // belongs to the statement even though its only token is `return`.
    // With `#define TWICE(x) x x`, `#define ID(x) x` and `#define EMPTY`,
    // the joined string in `TWICE(ID("a" EMPTY))` spans two copies of
    // `ID`. The gap after the first copy lies inside the string.
    auto full = [&](uint32_t id) { return enclosed && count.lookup(id) == tokens && same_copy(id, begin, end); };
    for (auto edge : edges)
      if (!full(edge.owner) || (edge.after == end && delimiter.isValid()))
        invocation(edge.use);
    for (auto id : order)
      record(id, full(id) ? "Full" : "Partial");

    // A gap before the first declarator belongs to the common
    // specifiers. With `#define E` and `#define DECL(x) int x a, b;`,
    // both variables in `DECL(E)` use `E`. Keep the gap before `a`
    // when skipping `a` for `b`. A gap after `a` belongs only to `a`.
    if (skip.isValid() && sm.isBeforeInTranslationUnit(begin, skip.getBegin()) &&
        !sm.isBeforeInTranslationUnit(end, skip.getBegin())) {
      positions_in(macro_tokens, skip.getBegin(), {}, add_gap);
      if (auto it = edge_invocations.find(skip.getBegin()); it != edge_invocations.end())
        for (auto edge : it->second)
          if (edge.after.isInvalid())
            invocation(edge.use);
    }

    // Clang can end a statement before its semicolon. With `#define EMPTY`,
    // both statements in `if (x) return EMPTY;` end at the keyword
    // `return`. Extend only the search for empty invocations. With
    // `#define RET(x) return x;`, the gap in `RET(EMPTY)` precedes
    // the semicolon in the expansion, outside the statement range.
    if (delimiter.isValid()) {
      range.setEnd(delimiter);
      if (previous + 1 < macro_tokens.size() && macro_tokens[previous + 1] == delimiter)
        add_gap(previous + 1);
      // With `#define E` and `#define END(x) x;`, the caller supplies
      // `1` in `return 1 END(E)`. Only the semicolon marks the gap
      // before it. Exclude an invocation after the semicolon.
      if (auto it = edge_invocations.find(delimiter); it != edge_invocations.end())
        for (auto edge : it->second)
          if (edge.after.isInvalid())
            invocation(edge.use);
    }
    // An empty annotation can follow the last token. With `#define NIL`,
    // `int a NIL, b;` places the invocation after `a` and before the
    // comma. Keep the invocation with `a` and the comma with `b`.
    if (comma.isValid())
      skip.setEnd(comma);
    written(invocations, skip, [&](size_t i) {
      // A macro can turn two arguments into separate statements.
      // For `#define PAIR(a, b) a; return b` and `#define EMPTY`, the
      // call in `PAIR(f(1 EMPTY), 2) + 3;` contains the invocation.
      // The return starts in the same expansion. Use the gap in the
      // call to exclude the return and the addition.
      auto id = expansion_ids[expansion_at.lookup(invocations[i])];
      if (!relocated.contains(id) && pragma_of(invocations[i]) == pragma &&
          declaration_only(invocations[i]).isInvalid())
        invocation(id);
    });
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

  // Identify the directive that owns a token. An attribute from a
  // directive can lie before unrelated declarations. Follow each
  // expansion to the operator. With `#define API _Pragma("GCC diagnostic push") [[maybe_unused]]`,
  // both parts of `API int x;` have the same file position, but the
  // expansion of `maybe_unused` never passes through `_Pragma`.
  SourceLocation pragma_of(SourceLocation token) const {
    if (pragma_tokens.empty())
      return {};
    for (;;) {
      if (auto pragma = pragma_tokens.lookup(token); pragma.isValid())
        return pragma;
      if (!token.isMacroID())
        return {};
      token = sm.getImmediateExpansionRange(token).getBegin();
    }
  }

  bool in_pragma(SourceLocation token) const { return pragma_of(token).isValid(); }

  // Place each expanded argument in the attribute that uses it.
  // Define `#define PAIR(x,y) annotate(x), annotate(y)`, `#define A "a"`
  // and `#define B "b"`. In the directive
  // `#pragma clang attribute push(__attribute__((PAIR(A,B))), apply_to=function)`,
  // both attributes have the same invocation range. The positions
  // of `x` and `y` keep `B` out of the first attribute. Use the same
  // positions when an empty argument leaves no argument token.
  template <typename Visit>
  void pragma_parameters(SourceRange range, Visit visit, bool include_forwarded = false) const {
    // A nested macro can supply only the attribute name. Compare
    // the two ends in the first replacement list that contains both.
    for (auto first = range.getBegin(); first.isMacroID(); first = sm.getImmediateExpansionRange(first).getBegin()) {
      auto call = sm.getImmediateExpansionRange(first).getBegin();
      auto at = by_expansion.find(expansion_at.lookup(call));
      if (at == by_expansion.end())
        continue;
      for (auto last = range.getEnd(); last.isMacroID(); last = sm.getImmediateExpansionRange(last).getEnd()) {
        if (sm.getFileID(first) != sm.getFileID(last))
          continue;
        auto begin = sm.getImmediateSpellingLoc(first), end = sm.getImmediateSpellingLoc(last);
        for (auto pos : at->second) {
          const auto &sub = substitutions[pos];
          if ((include_forwarded || !sub.forwarded) && sm.isPointWithin(sub.parameter, begin, end))
            visit(sub.argument);
        }
        return;
      }
    }
  }

  // Follow the replacement list of an argument. The final token
  // can expand again, even if the argument consists of one token.
  // With `#define E`, `#define MIX E "tag"` and `#define USE(x) annotate(x)`,
  // the argument of `USE(MIX)` contains both `MIX` and the empty `E`.
  template <typename Visit>
  void argument_inputs(const std::vector<SourceLocation> &positions, SourceRange argument, Visit visit) const {
    llvm::SmallVector<SourceLocation, 4> inputs;
    llvm::SmallDenseSet<SourceLocation, 4> seen;
    positions_in(positions, argument, {}, [&](size_t i) { inputs.push_back(positions[i]); });
    while (!inputs.empty()) {
      auto loc = inputs.pop_back_val();
      if (!seen.insert(loc).second)
        continue;
      visit(loc);
      if (auto it = replacement_children.find(loc); it != replacement_children.end())
        inputs.append(it->second.begin(), it->second.end());
    }
  }

  // Match a quoted argument to the tokens that Clang decoded for
  // `_Pragma`. Define `#define P(x) Q(x)`, `#define Q(x) _Pragma(#x)`
  // and `#define N 2`. In `P(omp parallel num_threads(N + 2))`, both
  // numbers have the same spelling. Only the first comes from `N`.
  // Check the whole sequence before using the positions of the tokens.
  void quoted_inputs(const PragmaSources &sources, SourceRange spelling, llvm::function_ref<void(uint32_t)> add,
                     llvm::function_ref<void(uint32_t)> gap = nullptr, bool attribute = false) const {
    auto first = spelling.getBegin();
    if (sources.quoted.empty() || !sm.isWrittenInScratchSpace(first))
      return;
    if (!sources.checked) {
      sources.checked = true;
      auto [file, offset] = sm.getDecomposedLoc(first);
      auto text = sm.getBufferDataOrNone(file);
      auto column = sm.getSpellingColumnNumber(first);
      if (!text || !column || column - 1 > offset)
        return;
      Lexer lexer(sm.getLocForStartOfFile(file), lang_opts, text->begin(), text->begin() + offset + 1 - column,
                  text->end());
      lexer.setParsingPreprocessorDirective(true);
      Token token;
      std::vector<SourceLocation> positions;
      for (const auto &input : sources.quoted) {
        lexer.LexFromRawLexer(token);
        llvm::SmallString<32> buffer;
        if (token.isOneOf(tok::eod, tok::eof) ||
            Lexer::getSpelling(token, sm, lang_opts) !=
                Lexer::getSpelling(sm.getSpellingLoc(input.source), buffer, sm, lang_opts))
          return;
        positions.push_back(token.getLocation());
      }
      lexer.LexFromRawLexer(token);
      if (token.isOneOf(tok::eod, tok::eof))
        sources.decoded = std::move(positions);
    }
    if (add)
      positions_in(sources.decoded, spelling, {}, [&](size_t i) {
        for (auto id : sources.quoted[i].uses)
          add(id);
      });
    if (gap && !sources.decoded.empty())
      for (auto [i, id] : sources.gaps) {
        auto left = sources.decoded[i - 1], right = sources.decoded[i];
        // The list delimiters bound the first and last gaps in an
        // attribute. With `#define NIL`, the attribute in
        // `__attribute__((NIL noinline))` starts at `noinline`. The
        // preceding opening parenthesis belongs to the list.
        bool leading = attribute && right == first && llvm::StringRef("(,").contains(*sm.getCharacterData(left));
        bool trailing =
            attribute && left == spelling.getEnd() && llvm::StringRef("),").contains(*sm.getCharacterData(right));
        if (leading || trailing ||
            (sm.isPointWithin(left, first, spelling.getEnd()) && sm.isPointWithin(right, first, spelling.getEnd())))
          gap(id);
      }
  }

  // A macro that supplies only `_Pragma` can occur in a block.
  // Keep its directive separate from empty invocations in the block.
  // With `#define APPLY(x) _Pragma(x)` and
  // `#define TEXT "clang attribute push(__attribute__((noinline)), apply_to=function)"`,
  // both macros in `APPLY(TEXT)` supply the attribute. The operand
  // range also covers the direct use `_Pragma(TEXT)`. With `#define NIL`,
  // the argument of `APPLY(NIL TEXT)` contains two invocations. Only
  // `TEXT` supplies the string. Keep `NIL` as an invocation on the attribute.
  void index_pragma_sources(llvm::DenseSet<uint32_t> &used) {
    for (const auto &[op, end] : pragma_operators) {
      auto &sources = pragma_sources[op];
      auto remember = [&](auto &list, uint32_t id) {
        while (id && !llvm::is_contained(list, id)) {
          list.push_back(id);
          used.insert(id);
          id = enclosing_expansion(id);
        }
      };
      auto add = [&](uint32_t id) { remember(sources.suppliers, id); };
      auto indirect = [&](uint32_t id) { remember(sources.indirect, id); };
      token_suppliers(op, add);
      indirect_inputs(op, indirect);
      sources.operator_suppliers = sources.suppliers.size();
      llvm::SmallDenseSet<uint32_t, 8> contributors;
      uint32_t receiver = 0;
      auto quote = [&](SourceLocation call, SourceRange range) {
        auto it = token_inputs.find(expansion_at.lookup(call));
        if (it == token_inputs.end())
          return;
        if (call.isMacroID())
          receiver = expansion_at.lookup(sm.getImmediateExpansionRange(call).getBegin());
        for (auto input : it->second) {
          if (!sm.isPointWithin(input.parameter, range.getBegin(), range.getEnd()))
            continue;
          auto &token = sources.quoted.emplace_back(QuotedToken{input.first, {}});
          auto quoted = [&](uint32_t id) {
            while (id && !llvm::is_contained(token.uses, id)) {
              used.insert(id);
              contributors.insert(id);
              token.uses.push_back(id);
              id = enclosing_expansion(id);
            }
          };
          token_suppliers(input.first, quoted);
          indirect_inputs(input.first, quoted);
        }
      };
      // With `#define ANNO noinline`, `#define STRING(x) #x` and
      // `#define INSIDE(x) _Pragma(STRING(x))`, use
      // `INSIDE(clang attribute push(__attribute__((ANNO)), apply_to=function))`.
      // The argument of `STRING` supplies text. Only `STRING` and
      // `INSIDE` supply the complete string. With `#define APPLY(x) _Pragma(#x)`
      // and `#define SEND(x) APPLY(x)`, the parameter of `APPLY` supplies
      // text. Its expanded inputs belong to the directive even though
      // no separate token reaches the parser.
      auto output = [&](SourceLocation call, SourceRange part = {}) {
        auto it = string_replacements.find(call);
        if (it == string_replacements.end())
          return;
        auto index = expansion_at.lookup(call);
        for (auto out : it->second) {
          if (part.isValid() && !sm.isPointWithin(out.position, part.getBegin(), part.getEnd()))
            continue;
          add(expansion_ids[index]);
          if (auto names = name_inputs.find(expansion_ids[index]); names != name_inputs.end())
            for (auto id : names->second)
              indirect(id);
          if (out.forwarded.isValid()) {
            token_suppliers(out.forwarded, add);
            token_name_inputs(out.forwarded, indirect);
            // A parameter can pass an entire string to `_Pragma`.
            // Follow the string back to the parameter next to `#`
            // before matching its inputs to the decoded tokens.
            auto token = out.forwarded;
            while (token.isMacroID() && sm.isMacroArgExpansion(token))
              token = sm.getImmediateSpellingLoc(token);
            if (token.isMacroID() && sm.isWrittenInScratchSpace(sm.getImmediateSpellingLoc(token))) {
              auto range = sm.getImmediateExpansionRange(token);
              if (range.getBegin().isMacroID())
                quote(sm.getImmediateExpansionRange(range.getBegin()).getBegin(),
                      {sm.getSpellingLoc(range.getBegin()), sm.getSpellingLoc(range.getEnd())});
            }
          } else
            quote(call, out.position);
        }
      };
      llvm::SmallDenseMap<uint32_t, SourceLocation, 8> calls;
      auto operand = [&](SourceRange argument) {
        argument_inputs(invocations, argument, [&](SourceLocation loc) {
          auto id = expansion_ids[expansion_at.lookup(loc)];
          if (id && calls.try_emplace(id, loc).second) {
            used.insert(id);
            sources.operands.push_back(id);
          }
        });
      };
      SourceRange range{op, end};
      SourceLocation left, right;
      while (sm.isMacroArgExpansion(range.getBegin(), &left) && sm.isMacroArgExpansion(range.getEnd(), &right) &&
             left == right)
        range = {sm.getImmediateSpellingLoc(range.getBegin()), sm.getImmediateSpellingLoc(range.getEnd())};
      operand(range);
      // With `#define ID(x) x` and `#define WHOLE "once"`, the argument
      // of `_Pragma(ID(WHOLE))` contributes through the result of `ID`.
      // Follow each replacement list up to the operator. At an argument
      // boundary, use only the tokens that the receiving macro passed on.
      for (auto id : sources.operands) {
        auto loc = calls.lookup(id);
        if (!string_replacements.contains(loc))
          continue;
        auto call = loc;
        bool argument = false;
        for (auto parent = expansion_parents.lookup(id); calls.contains(parent);
             parent = expansion_parents.lookup(parent)) {
          if (!call.isMacroID() || sm.getImmediateExpansionRange(call).getBegin() != calls.lookup(parent)) {
            argument = true;
            break;
          }
          call = calls.lookup(parent);
        }
        if (!argument)
          output(loc);
      }
      auto first = range.getBegin(), last = range.getEnd();
      if (first.isMacroID() && sm.getFileID(first) == sm.getFileID(last))
        output(sm.getImmediateExpansionRange(first).getBegin(),
               {sm.getImmediateSpellingLoc(first), sm.getImmediateSpellingLoc(last)});
      // The calls inside a parameter supply only the tokens that
      // reached `output`. Keep the other invocations with the directive,
      // including arguments that pass through another macro before `#`.
      pragma_parameters(range, operand, true);
      // Define `#define NIL`, `#define Q(x) _Pragma(#x)` and
      // `#define P(x) Q(x)`. The gap in
      // `P(omp parallel num_threads(2 NIL + 3) if(1))` lies between
      // `2` and `+`. The addition contains the gap. The condition
      // in the other clause has no link to `NIL`.
      auto at = by_expansion.find(receiver);
      llvm::erase_if(sources.operands, [&](uint32_t id) {
        if (contributors.contains(id) || llvm::is_contained(sources.suppliers, id) ||
            llvm::is_contained(sources.indirect, id))
          return true;
        if (at == by_expansion.end())
          return false;
        auto loc = calls.lookup(id);
        auto root = argument_root(loc);
        bool placed = false;
        for (auto pos : at->second) {
          const auto &sub = substitutions[pos];
          if (!sm.isPointWithin(root, sub.argument.getBegin(), sub.argument.getEnd()))
            continue;
          auto *original = &sub;
          while (original->outer)
            original = &substitutions[*original->outer];
          if (expansion_parents.lookup(expansion_ids[expansion_at.lookup(root)]) != expansion_ids[original->index])
            continue;
          ArgumentGap gap{&sub, loc, id, {}, {}, {}};
          for (size_t i = 1; i < sources.quoted.size(); ++i)
            if (before_gap(sources.quoted[i - 1].source, gap) && !before_gap(sources.quoted[i].source, gap)) {
              sources.gaps.emplace_back(i, id);
              placed = true;
            }
        }
        return placed;
      });
    }
  }

  // Distinguish macro inputs from empty invocations in a directive.
  // Define `#define NIL`, `#define CHAIN NIL` and `#define TEXT "tag"`.
  // In `#pragma clang attribute push(__attribute__((annotate(CHAIN TEXT))), apply_to=function)`,
  // expanding `NIL` consumes the only token in `CHAIN`. Both invocations
  // have kind `"Invocation"`. A nested macro that supplies a token
  // contributes to its parent through `expansion_parents`.
  void index_pragma_replacement(SourceRange call, const MacroInfo &mi) {
    auto loc = call.getBegin();
    if (loc.isMacroID()) {
      auto parent = sm.getImmediateExpansionRange(loc).getBegin();
      auto it = pragma_replacements.find(parent);
      if (it != pragma_replacements.end()) {
        auto first = sm.getSpellingLoc(loc), last = sm.getSpellingLoc(call.getEnd());
        llvm::erase_if(it->second, [&](SourceLocation token) { return sm.isPointWithin(token, first, last); });
      }
    }
    auto &positions = pragma_replacements[loc];
    if (mi.isObjectLike())
      for (const Token &token : mi.tokens())
        positions.push_back(token.getLocation());
  }

  // Use the attribute's own tokens even if a separate directive
  // applies the attribute to several declarations.
  template <typename Record> void attribute_dependencies(SourceRange range, Record record) const {
    if (lang_opts.CPlusPlus || range.isInvalid())
      return;
    if (in_pragma(range.getBegin()))
      pragma_dependencies(range, record);
    else
      macro_dependencies(attribute_range(range), {}, record);
  }

  // Match a pragma attribute to its own macro invocations. Clang
  // passes the directive to the parser as one annotation. The token
  // watcher cannot see the individual tokens of the attribute.
  // With `#define TEXT "tag"` and `#define MARK annotate(TEXT)`, use
  // `#pragma clang attribute push(__attribute__((MARK)), apply_to=function)`.
  // Each function under the directive has an attribute whose first
  // and last tokens come from `MARK`. Only the argument uses `TEXT`.
  void pragma_dependencies(SourceRange range, llvm::function_ref<void(uint32_t, const char *)> record) const {
    auto first = range.getBegin(), last = range.getEnd();

    struct Origin {
      bool first = false, last = false, input = false;
    };
    llvm::SmallDenseMap<uint32_t, Origin, 4> origins;
    llvm::SmallVector<uint32_t, 4> order;
    auto origin = [&](uint32_t id) -> Origin & {
      auto [it, fresh] = origins.try_emplace(id);
      if (fresh)
        order.push_back(id);
      return it->second;
    };
    auto add_token = [&](SourceLocation token, bool Origin::*part) {
      token_suppliers(token, [&](uint32_t id) {
        for (; id; id = enclosing_expansion(id))
          origin(id).*part = true;
      });
      indirect_inputs(token, [&](uint32_t id) {
        for (; id; id = enclosing_expansion(id))
          origin(id).input = true;
      });
    };
    add_token(first, &Origin::first);
    add_token(last, &Origin::last);
    if (first.isMacroID()) {
      auto op = sm.getImmediateExpansionRange(first).getBegin();
      if (auto it = pragma_sources.find(op); it != pragma_sources.end()) {
        for (auto id : it->second.indirect)
          origin(id).input = true;
        for (auto id : it->second.operands)
          origin(id);
        quoted_inputs(
            it->second, {sm.getSpellingLoc(first), sm.getSpellingLoc(last)},
            [&](uint32_t id) { origin(id).input = true; }, [&](uint32_t id) { origin(id); }, true);
        for (auto id : it->second.suppliers) {
          auto &source = origin(id);
          source.first = source.last = true;
        }
      }
    }
    auto add_input = [&](SourceLocation loc) {
      if (auto id = expansion_ids[expansion_at.lookup(loc)]) {
        auto replacement = pragma_replacements.find(loc);
        if (replacement != pragma_replacements.end() && replacement->second.empty())
          origin(id);
        else
          for (; id; id = enclosing_expansion(id))
            origin(id).input = true;
      }
    };
    // With `#define PASS(...) __VA_ARGS__`, the attributes in
    // `PASS(annotate("a"), section("b"))` share one parameter.
    // Follow each attribute back to its own part of the argument.
    for (;;) {
      positions_in(pragma_invocations, range, {}, [&](size_t i) { add_input(pragma_invocations[i]); });
      SourceLocation left, right;
      if (!sm.isMacroArgExpansion(range.getBegin(), &left) || !sm.isMacroArgExpansion(range.getEnd(), &right) ||
          left != right)
        break;
      range = {sm.getImmediateSpellingLoc(range.getBegin()), sm.getImmediateSpellingLoc(range.getEnd())};
    }
    pragma_parameters(range, [&](SourceRange argument) { argument_inputs(pragma_invocations, argument, add_input); });
    for (auto id : order) {
      auto source = origins.lookup(id);
      if (source.first && source.last && same_copy(id, first, last))
        record(id, "Full");
      else if (source.first || source.last || source.input)
        record(id, "Partial");
      else
        record(id, "Invocation");
    }
  }

  // Record the pragma text from the reported position to the first
  // newline. For a continued directive, `pragmas` has only the first
  // physical line. An operator such as `_Pragma("once") int v;`
  // can include the following declaration in the recorded text.
  void PragmaDirective(SourceLocation Loc, PragmaIntroducerKind kind) override {
    if (!lang_opts.CPlusPlus && Loc.isValid()) {
      pragma_tokens[Loc] = Loc;
      if (kind == PIK__Pragma) {
        // Clang records the complete operator when it decodes the string.
        // Keep the closing parenthesis so a later macro stays outside.
        for (unsigned i = sm.local_sloc_entry_size(); i > 0; --i) {
          auto &entry = sm.getLocalSLocEntry(i - 1);
          if (entry.isExpansion() && entry.getExpansion().getExpansionLocStart() == Loc) {
            pragma_operators[Loc] = entry.getExpansion().getExpansionLocEnd();
            break;
          }
        }
      }
      // The tokens of `_Pragma` share the position of the operator.
      // For `#pragma`, read through any continuation lines to find
      // the position of each attribute name. A clause expression can
      // start or end at a number. Keep those tokens and the directive
      // end marker so the visitor can identify the owning directive.
      if (kind == PIK_HashPragma) {
        auto [file, offset] = sm.getDecomposedLoc(sm.getExpansionLoc(Loc));
        if (auto buf = sm.getBufferDataOrNone(file)) {
          Lexer lexer(sm.getLocForStartOfFile(file), lang_opts, buf->begin(), buf->begin() + offset, buf->end());
          lexer.setParsingPreprocessorDirective(true);
          Token token;
          do {
            lexer.LexFromRawLexer(token);
            if (token.getLocation().isValid())
              pragma_tokens[token.getLocation()] = Loc;
          } while (!token.isOneOf(tok::eod, tok::eof));
        }
      }
    }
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
