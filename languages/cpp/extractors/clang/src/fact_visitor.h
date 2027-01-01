// `FactVisitor` reads the Clang abstract syntax tree (AST) for one
// translation unit. The visitor sends facts about declarations,
// statements and expressions to `FactWriter`.
#pragma once

#include "fact_writer.h"
#include "pp_tracer.h"
#include "util.h"

#include "clang/AST/ASTConsumer.h"
#include "clang/AST/ASTContext.h"
#include "clang/AST/DeclLookups.h"
#include "clang/AST/DynamicRecursiveASTVisitor.h"
#include "clang/AST/Mangle.h"
#include "clang/AST/ODRHash.h"
#include "clang/AST/RecursiveASTVisitor.h"
#include "clang/AST/StmtOpenMP.h"
#include "clang/Analysis/CFG.h"
#include "clang/Basic/Builtins.h"
#include "clang/Basic/SourceManager.h"
#include "clang/Basic/TargetInfo.h"
#include "clang/Index/USRGeneration.h"
#include "clang/Lex/Lexer.h"
#include "clang/Parse/Parser.h"
#include "clang/Sema/ExternalSemaSource.h"
#include "clang/Sema/Lookup.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/FoldingSet.h"
#include "llvm/ADT/SmallPtrSet.h"
#include "llvm/ADT/SmallString.h"
#include "llvm/ADT/SmallVector.h"
#include "llvm/Support/SaveAndRestore.h"
#include "llvm/Support/raw_ostream.h"
#include <algorithm>
#include <cstdint>
#include <filesystem>
#include <memory>
#include <optional>
#include <set>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

using namespace clang;

class FactVisitor : public RecursiveASTVisitor<FactVisitor> {
public:
  FactVisitor(ASTContext &ctx, FactWriter &writer, PPTracer &tracer) : ctx(ctx), tracer(tracer), writer(writer) {}

  // Index declarations before the main visit so the visitor can find
  // the scope of a type even if Clang visits the type first. For example,
  // in `typedef struct S { int n; } T;`, Clang can put `S` and the `typedef`
  // at the same level in the AST. Record `"Typedef"` as the scope of `S`
  // so queries can distinguish this tag from a separate file declaration.
  // Also record the enclosing function for tags in callback parameters.
  //
  // The index also tracks tags in the declaration list to prevent a
  // second visit. It collects linker symbols and the positions needed
  // to match each attribute to the function that declares it.
  class DeclarationIndex : public DynamicRecursiveASTVisitor {
    SourceManager &sm;
    const PPTracer &tracer;

  public:
    DeclarationIndex(SourceManager &sm, const PPTracer &tracer) : sm(sm), tracer(tracer) {}
    std::unordered_map<const TagDecl *, const char *> scopes;
    std::unordered_set<const TagDecl *> declarations;
    llvm::DenseMap<const TagDecl *, const FunctionDecl *> tag_functions;
    llvm::DenseSet<const TagDecl *> prototype_tags;
    llvm::DenseMap<const TagDecl *, const NamedDecl *> tag_declarators;
    llvm::DenseMap<const TagDecl *, SourceLocation> tag_blocks;

    std::vector<const NamedDecl *> symbols;

    // A block can declare a new alias with the same name and type
    // as a file-scope alias. A parameter or a local variable can hide
    // the alias too. Keep the end of each scope so a later lookup
    // cannot select the local name after the end of the block.
    struct LocalName {
      NamedDecl *decl;
      SourceLocation end;
    };
    // The parser for a recovered type has a separate identifier
    // table. Match Clang's decoded names across both tables.
    llvm::DenseMap<StringRef, llvm::SmallVector<LocalName, 2>> local_names;

    // Clang can list the enum in `struct R { void (*f)(enum { N } e); };`
    // on a local record. The parameter list of `f` ends before the
    // enclosing block. A function definition, in turn, gives its own
    // parameters scope through the body. Prefer the more specific
    // scope for each enumerator, regardless of the order of visits.
    enum class Scope { Block, Prototype, Definition };
    struct Enumerator {
      size_t position;
      Scope scope;
    };
    llvm::DenseMap<const EnumConstantDecl *, Enumerator> enumerators;

    // Keep an outer name for a type that Clang can omit after an
    // attribute. For example, with `typedef int N; void f(char N) { ... }`,
    // the bound `sizeof(N)` in the body uses the parameter.
    void index_local(NamedDecl *decl, SourceLocation end, Scope scope = Scope::Block) {
      if (!decl || !decl->getIdentifier() || decl->getLocation().isInvalid() || end.isInvalid() ||
          decl->isInvalidDecl())
        return;
      auto &names = local_names[decl->getName()];
      if (auto *constant = dyn_cast<EnumConstantDecl>(decl)) {
        auto [it, fresh] = enumerators.try_emplace(constant, Enumerator{names.size(), scope});
        if (!fresh) {
          auto &entry = it->second;
          if (scope > entry.scope) {
            entry.scope = scope;
            names[entry.position].end = end;
          }
          return;
        }
      }
      names.push_back({decl, end});
    }

    // Find enumerators that a callback parameter introduces through
    // a record. In `void (*cb)(struct S { enum { N = 2 } e; } s, int a[N]);`,
    // the bound uses the enumerator in the field type. Clang also
    // lists the enum in `struct R { void (*f)(enum { N = 3 } e); };`
    // on the record. That name belongs only to the parameter list of
    // `f`. Follow each field type and stop at nested parameters and
    // blocks. Take only standalone tags from the record's list
    // of declarations. The field types supply the embedded tags.
    struct ParameterTags : DynamicRecursiveASTVisitor {
      DeclarationIndex &index;
      SourceLocation end;
      Scope scope;
      llvm::SmallPtrSet<const TagDecl *, 4> seen;
      ParameterTags(DeclarationIndex &index, SourceLocation end, Scope scope) : index(index), end(end), scope(scope) {}

      // Visit a shared definition once per parameter. In
      // `struct Outer { struct { int n; } a, b; };`, Clang marks
      // both field types as owners of the same inner record.
      bool visit_tag(TagDecl *tag) { return !seen.insert(tag).second || DynamicRecursiveASTVisitor::TraverseDecl(tag); }

      bool TraverseDecl(Decl *decl) override {
        if (isa_and_nonnull<ParmVarDecl, BlockDecl>(decl))
          return true;
        if (auto *tag = dyn_cast_or_null<TagDecl>(decl))
          return !standalone_tag(tag) || visit_tag(tag);
        return DynamicRecursiveASTVisitor::TraverseDecl(decl);
      }

      bool TraverseCompoundStmt(CompoundStmt *) override { return true; }

      bool VisitTypeLoc(TypeLoc loc) override {
        // A reference such as `struct S *next;` inside `struct S`
        // must not start another visit to the same definition.
        if (auto tag = loc.getAs<TagTypeLoc>(); tag && tag.getTypePtr()->isTagOwned())
          return visit_tag(tag.getDecl());
        return true;
      }

      bool VisitEnumConstantDecl(EnumConstantDecl *decl) override {
        index.index_local(decl, end, scope);
        return true;
      }
    };

    // An enum in a parameter declaration introduces names in the
    // same scope as the parameter. With `typedef int N;`, the body
    // of `void f(enum { N = 2 } e) { int a[N]; }` uses the enumerator.
    // A callback type has no `FunctionDecl`. Find the enum definition
    // in the parameter type so later parameters can use its names.
    // Visit operands too. A bound such as `sizeof(enum { N = 2 })`
    // also introduces `N` in the parameter list. The same applies
    // to the attribute on `int x __attribute__((aligned(sizeof(enum { N = 2 }))))`.
    void index_parameter(ParmVarDecl *param, SourceLocation end, Scope scope = Scope::Prototype) {
      if (!param)
        return;
      index_local(param, end);
      ParameterTags tags(*this, end, scope);
      if (auto *info = declaration_type(param))
        tags.TraverseTypeLoc(info->getTypeLoc());
      for (auto *attr : param->attrs())
        if (!attr->isImplicit() && !attr->isInherited())
          tags.TraverseAttr(attr);
    }

    // An earlier prototype parameter can occur in an array bound.
    // End its scope at the closing parenthesis. The definition
    // supplies a separate end position for use in a function body.
    void index_parameters(FunctionTypeLoc fn) {
      for (auto *param : fn.getParams())
        index_parameter(param, fn.getRParenLoc());
    }

    // Include enums declared inside a parameter type. With `typedef int N;`,
    // the bound in `void f(struct S { enum { N = 2 } e; } s) { int a[N]; }`
    // uses the enumerator. Clang lists the enum on the function, even
    // when the parameter type points only to the record. An enum in
    // the body has its own block scope. Index that enum with its block.
    void index_function_parameters(FunctionDecl *fn) {
      auto *body = fn->doesThisDeclarationHaveABody() ? fn->getBody() : nullptr;
      auto end = fn->getEndLoc();
      if (body) {
        for (auto *param : fn->parameters())
          index_local(param, end);
      } else if (auto *info = fn->getTypeSourceInfo()) {
        if (auto type = info->getTypeLoc().getAsAdjusted<FunctionTypeLoc>())
          end = type.getRParenLoc();
      }
      for (auto *decl : fn->decls())
        if (auto *tag = dyn_cast<EnumDecl>(decl);
            tag && tag->getLocation().isValid() &&
            (!body || sm.isBeforeInTranslationUnit(tag->getLocation(), body->getBeginLoc())))
          for (auto *constant : tag->enumerators())
            index_local(constant, end, body ? Scope::Definition : Scope::Prototype);
    }

    // An attribute can remove `typeof` from the declaration. Clang
    // retains the original type in the AST context. An expression
    // operand also retains its parentheses. Match them before looking
    // for an alias because a parameter can hide an alias of the same name.
    llvm::DenseMap<SourceLocation, const TypeOfExprType *> typeof_expressions;
    llvm::DenseSet<std::pair<QualType, unsigned>> typeof_types;

    // Index the possible operands once. Check the original type
    // before `typeof_unqual` removes any qualifiers. Two operators
    // can have the same result and different operand types.
    void index_typeof(ASTContext &ctx) {
      if (!tracer.has_typeof_sources())
        return;
      for (auto *type : ctx.getTypes()) {
        if (auto *expr = dyn_cast<TypeOfExprType>(type))
          typeof_expressions[expr->getUnderlyingExpr()->getBeginLoc()] = expr;
        if (auto *operand = dyn_cast<TypeOfType>(type))
          typeof_types.insert({operand->getUnmodifiedType().getCanonicalType(), unsigned(operand->getKind())});
      }
    }

    // Check both parentheses to distinguish nested expressions.
    const TypeOfExprType *typeof_expression(SourceLocation keyword) const {
      auto *source = tracer.typeof_source(keyword);
      if (!source)
        return nullptr;
      auto *type = typeof_expressions.lookup(source->parens.getBegin());
      if (type && type->getKind() == source->kind && type->getUnderlyingExpr()->getSourceRange() == source->parens)
        return type;
      return nullptr;
    }

    // Determine which function has an attribute when several functions
    // share a declaration. Clang can store `noreturn` only in the function
    // type. To find the written attribute, compare the token positions.
    // For example, define `#define ATTR __attribute__((noreturn))`.
    // In `void a(void) ATTR, b(void) ATTR;`, both ranges start at `void`.
    // After both visits, `first` points to `a` and `last` to `b`. The entry
    // in `preceding` for `b` points to `a`. An attribute before `void` applies
    // to both functions. Each trailing `ATTR` applies only to the preceding
    // function.
    struct Declarators {
      SourceLocation first, last;
    };
    llvm::DenseMap<SourceLocation, Declarators> groups;
    llvm::DenseMap<const FunctionDecl *, SourceLocation> preceding;

    // With `#define T int` and `#define N 1`, Clang starts all three
    // declarations in `T a = N, *b, c;` at `T`. Save the range from
    // `a` through the previous declarator so that only `a` depends on
    // `N`. All three still depend on `T`.
    llvm::DenseMap<SourceLocation, SourceRange> declarators;
    llvm::DenseMap<const Decl *, SourceRange> earlier_declarators;

    // In `typeof(sizeof(int)) a = N, b;`, Clang gives both declarations
    // the same expression. Save the declarations as a group so a later
    // command can reuse the expression and the type inside it together.
    struct SharedType {
      llvm::SmallVector<const Decl *, 2> declarations;
      std::string key;
    };
    llvm::DenseMap<const void *, const Decl *> first_type_owner;
    llvm::DenseMap<SourceLocation, SharedType> shared_types;

    // Use the type written on a variable, function or typedef to
    // locate its declarator and the components of its type.
    static const TypeSourceInfo *declaration_type(const Decl *decl) {
      if (auto *declarator = dyn_cast_or_null<DeclaratorDecl>(decl))
        return declarator->getTypeSourceInfo();
      if (auto *alias = dyn_cast_or_null<TypedefNameDecl>(decl))
        return alias->getTypeSourceInfo();
      return nullptr;
    }

    // Find the last attribute after a name. Clang can end both the
    // declaration and the type at a typedef name. With
    // `typedef void (*FP)(void);` and `#define NR __attribute__((noreturn))`,
    // the ranges in `FP cb NR;` can end at `FP`. Start at `cb` to
    // include `NR` in the declaration and the function pointer type.
    // A calling convention can also end the reported range before
    // the parameter list. With `#define ABI __attribute__((ms_abi))`
    // and `#define T int`, the declaration `void (*p)(T) ABI, (*q)(void);`
    // can end at `(*p)` for `p`. Follow the function parentheses
    // so that `T` and `ABI` apply to `p` alone. After `typedef void Task(int);`,
    // the type in `Task (*jobs[2]) NR, *plain[2];` can end at `Task`.
    // Follow array brackets and grouping parentheses so that only
    // `jobs` and its type depend on `NR`.
    SourceLocation declarator_end(const Decl *decl, SourceLocation end) const {
      // An attributed type can end inside the first list. Follow
      // consecutive lists from the name or a closing delimiter
      // before comparing their end with the range from Clang.
      auto extend = [&](SourceLocation token) {
        if (token.isValid()) {
          auto last = tracer.declarator_end(token);
          if (end.isInvalid() || sm.isBeforeInTranslationUnit(end, last))
            end = last;
        }
      };
      if (decl && isa<DeclaratorDecl, TypedefNameDecl>(decl)) {
        auto name = decl->getLocation();
        if (name.isValid() && cast<NamedDecl>(decl)->getIdentifier())
          extend(tracer.declarator_name(decl->getBeginLoc(), name).getEnd());
      }
      if (auto *info = declaration_type(decl))
        for (auto part = info->getTypeLoc(); part; part = part.getNextTypeLoc()) {
          if (auto function = part.getAs<FunctionTypeLoc>())
            extend(function.getRParenLoc());
          else if (auto array = part.getAs<ArrayTypeLoc>())
            extend(array.getRBracketLoc());
          else if (auto group = part.getAs<ParenTypeLoc>())
            extend(group.getRParenLoc());
        }
      return tracer.declarator_end(end);
    }

    // Include a written attribute that Clang puts outside the
    // declaration range. For example, with `#define USED __attribute__((used))`,
    // the declaration `int a USED, b;` gives `USED` to `a` alone.
    SourceRange declaration_range(const Decl *decl) const {
      auto range = decl->getSourceRange();
      if (range.isValid()) {
        // In `[[maybe_unused]] struct S x;`, the prefix applies to `x`.
        // Keep the embedded declaration of `S` at the tag keyword.
        if (auto *tag = dyn_cast<TagDecl>(decl); !tag || standalone_tag(tag))
          range.setBegin(tracer.declaration_begin(range.getBegin()));
        if (auto *param = dyn_cast<ParmVarDecl>(decl); param && !param->getIdentifier()) {
          auto end = tracer.parameter_end(param->getLocation());
          if (end.isValid() && sm.isBeforeInTranslationUnit(range.getEnd(), end))
            range.setEnd(end);
        }
        // A function body ends the definition. In `int f(void) { return 0; }`
        // followed by `__attribute__((noinline)) int g(void);`, the
        // attribute after the closing brace belongs to `g`.
        if (needs_delimiter(decl))
          range.setEnd(declarator_end(decl, range.getEnd()));
        for (auto *attr : decl->attrs()) {
          if (attr->isImplicit() || attr->isInherited() || attr->getRange().isInvalid())
            continue;
          // A `#pragma clang attribute` directive can apply one
          // attribute to several functions. Keep its own range on
          // the attribute. Extending each function to the directive
          // would include macros from intervening declarations.
          if (tracer.in_pragma(attr->getLocation()))
            continue;
          if (sm.isBeforeInTranslationUnit(attr->getRange().getBegin(), range.getBegin()))
            range.setBegin(attr->getRange().getBegin());
          if (sm.isBeforeInTranslationUnit(range.getEnd(), attr->getRange().getEnd()))
            range.setEnd(attr->getRange().getEnd());
        }
      }
      return range;
    }

    // Find the first token that belongs only to the first declarator.
    // In `int PTR a, b;` with `#define PTR *`, the pointer starts
    // before `a`. Exclude `PTR` when checking the type of `b`.
    void index_declarators(const Decl *decl, const TypeSourceInfo *info) {
      auto begin = decl->getBeginLoc();
      if (begin.isInvalid() || decl->getEndLoc().isInvalid())
        return;
      auto position = decl->getLocation();
      if (auto *field = dyn_cast<FieldDecl>(decl); field && field->isUnnamedBitField()) {
        auto width = field->getBitWidth()->getBeginLoc();
        auto colon = tracer.width_colon(width);
        position = colon.isValid() ? colon : width;
      }
      if (position.isInvalid())
        return;
      auto &group = declarators[begin];
      if (group.isValid()) {
        if (!sm.isBeforeInTranslationUnit(group.getEnd(), position))
          return;
        earlier_declarators.try_emplace(decl, group);
      } else {
        auto first = tracer.declarator_name(begin, position).getBegin();
        if (info)
          for (auto type = info->getTypeLoc(); type; type = type.getNextTypeLoc()) {
            // With `#define PTR *`, the pointer in `_Atomic(int PTR) a, b;`
            // belongs to the common type. Stop before entering the
            // parentheses. In `_Atomic int PTR c, d;`, only `c` is a pointer.
            if (auto atomic = type.getAs<AtomicTypeLoc>(); atomic && atomic.getLParenLoc().isValid())
              break;
            SourceLocation start;
            if (auto pointer = type.getAs<PointerTypeLoc>())
              start = pointer.getStarLoc();
            // After a vector attribute, Clang can give both parentheses
            // the position of the common type. Use the matched pair
            // around the name when the positions are identical.
            else if (auto paren = type.getAs<ParenTypeLoc>(); paren && paren.getLParenLoc() != paren.getRParenLoc())
              start = paren.getLParenLoc();
            else if (auto block = type.getAs<BlockPointerTypeLoc>())
              start = block.getCaretLoc();
            if (start.isValid() && sm.isBeforeInTranslationUnit(start, first))
              first = start;
          }
        group.setBegin(first);
      }
      group.setEnd(declaration_range(decl).getEnd());
    }

    bool TraverseDecl(Decl *decl) override {
      if (!decl)
        return true;
      // An external C header can declare two callbacks that each introduce
      // a different `struct S`. Index their parameter scopes so a project
      // declaration that uses a callback gets the correct type ID.
      bool project = !external && in_project(decl->getLocation(), sm);
      if (!project && decl->getLangOpts().CPlusPlus) {
        index_external_cpp(decl);
        return true;
      }
      if (!decl->getLangOpts().CPlusPlus) {
        if (block_end.isValid() && isa<TypedefNameDecl>(decl))
          index_local(cast<NamedDecl>(decl), block_end);
        if (tracer.has_typeof_sources()) {
          if (block_end.isValid() && isa<VarDecl, FunctionDecl, EnumConstantDecl>(decl) && !isa<ParmVarDecl>(decl))
            index_local(cast<NamedDecl>(decl), block_end);
          if (auto *fn = dyn_cast<FunctionDecl>(decl))
            index_function_parameters(fn);
          if (auto *literal = dyn_cast<BlockDecl>(decl))
            for (auto *param : literal->parameters())
              index_parameter(param, literal->getEndLoc(), Scope::Definition);
        }
      }
      if (auto *tag = dyn_cast<TagDecl>(decl)) {
        // A tag can occur without a declarator. Keep its entry so
        // repeated definitions can still get separate type IDs.
        if (!tag->getLangOpts().CPlusPlus && !tag->isImplicit())
          tag_declarators.try_emplace(tag->getCanonicalDecl(), nullptr);
        if (project) {
          declarations.insert(tag);
          if (block.isValid())
            tag_blocks[tag] = block;
        }
      }
      if (project && decl->getLocation().isValid() && !decl->isImplicit() && !decl->isInvalidDecl()) {
        if (!decl->getLangOpts().CPlusPlus && !isa<ParmVarDecl>(decl)) {
          if (auto *item = dyn_cast<DeclaratorDecl>(decl))
            index_declarators(item, item->getTypeSourceInfo());
          else if (auto *alias = dyn_cast<TypedefNameDecl>(decl))
            index_declarators(alias, alias->getTypeSourceInfo());
          // In the old-style definition `int f(b, a) int a[4], b; { return b; }`,
          // the identifier list puts `b` first. Use declaration order
          // to exclude the bound of `a` when checking `b`.
          if (auto *fn = dyn_cast<FunctionDecl>(decl);
              fn && !fn->hasWrittenPrototype() && fn->doesThisDeclarationHaveABody()) {
            llvm::SmallVector<const ParmVarDecl *, 4> params;
            for (auto *param : fn->parameters())
              if (!param->isImplicit() && param->getLocation().isValid())
                params.push_back(param);
            llvm::sort(params, [&](const auto *a, const auto *b) {
              return sm.isBeforeInTranslationUnit(a->getLocation(), b->getLocation());
            });
            for (auto *param : params)
              index_declarators(param, param->getTypeSourceInfo());
          }
        }
        if (auto *item = dyn_cast<DeclaratorDecl>(decl); item && !isa<ParmVarDecl>(item))
          if (item->getBeginLoc().isValid()) {
            auto &group = groups[item->getBeginLoc()];
            if (group.first.isInvalid())
              group.first = item->getLocation();
            if (auto *fn = dyn_cast<FunctionDecl>(item); fn && group.last.isValid())
              preceding[fn] = group.last;
            group.last = item->getLocation();
          }
        if (auto *fn = dyn_cast<FunctionDecl>(decl))
          symbols.push_back(fn->getMostRecentDecl());
        else if (auto *var = dyn_cast<VarDecl>(decl); var && !isa<ParmVarDecl>(var) &&
                                                      var->getStorageClass() != SC_Register &&
                                                      (var->isFileVarDecl() || var->hasExternalStorage()))
          symbols.push_back(var->getMostRecentDecl());
      }
      auto *previous_function = parameter_function;
      auto *previous = owner;
      auto *previous_declarator = declarator;
      if (isa<TypedefNameDecl, DeclaratorDecl>(decl) && !isa<ParmVarDecl>(decl))
        declarator = cast<NamedDecl>(decl);
      if (isa<TypedefNameDecl>(decl))
        owner = "Typedef";
      else if (auto *param = dyn_cast<ParmVarDecl>(decl)) {
        owner = "Prototype";
        // Follow the parameters that the function declares. For example,
        // in `typedef int (*Get)(int n); Get f(void); Get g(void);`,
        // `n` belongs to the callback. Neither `f` nor `g` declares `n`.
        // A tag in the parameter list of `Get` also belongs to the callback.
        if (auto *fn = dyn_cast_or_null<FunctionDecl>(param->getDeclContext()))
          parameter_function = fn;
      } else if (isa<TagDecl>(decl))
        owner = nullptr;
      bool was_external = external;
      external = !project;
      bool ok = DynamicRecursiveASTVisitor::TraverseDecl(decl);
      external = was_external;
      declarator = previous_declarator;
      owner = previous;
      parameter_function = previous_function;
      return ok;
    }

    // Skip external function bodies. Keep expressions in declarations.
    // For example, `typedef __typeof__((int (*)(struct S *))0) A;` can
    // introduce `struct S` in the parameter list inside the cast.
    // Two blocks in a function can include the same header. Save the
    // opening brace to distinguish the local tags in those blocks.
    bool TraverseCompoundStmt(CompoundStmt *stmt) override {
      if (external)
        return true;
      llvm::SaveAndRestore end(block_end, stmt->getRBracLoc());
      auto previous = block;
      block = stmt->getLBracLoc();
      bool ok = DynamicRecursiveASTVisitor::TraverseCompoundStmt(stmt);
      block = previous;
      return ok;
    }

    // A name in a `for` initializer can hide an alias only through
    // the end of the loop, even when the body has no braces.
    bool TraverseForStmt(ForStmt *stmt) override {
      llvm::SaveAndRestore end(block_end, stmt->getEndLoc());
      return DynamicRecursiveASTVisitor::TraverseForStmt(stmt);
    }

    // Group declarations only when Clang shares the same expression.
    // In `int a[sizeof(int)], b;`, the bound belongs to `a` alone.
    // A function or record already keeps its children together.
    void index_type_expression(const void *expr) {
      if (!expr || external || !declarator || declarator->getLangOpts().CPlusPlus ||
          !declarator->getDeclContext()->isTranslationUnit())
        return;
      auto [first, fresh] = first_type_owner.try_emplace(expr, declarator);
      if (fresh || first->second == declarator)
        return;
      auto &group = shared_types[declarator->getBeginLoc()].declarations;
      if (group.empty())
        group.push_back(first->second);
      if (group.back() != declarator)
        group.push_back(declarator);
    }

    // Find a type operand even when two declarations have different
    // outer expressions. In `_Alignas(sizeof(int)) char a, b;`, Clang
    // puts the same `sizeof` inside two constant expressions.
    bool VisitExpr(Expr *expr) override {
      if (!external && declarator && block.isInvalid())
        written_types(expr, [&](const TypeSourceInfo *info) {
          if (info)
            index_type_expression(expr);
        });
      return true;
    }

    // Register the original expression for reuse even when an attribute
    // removes the outer `typeof`. After `int p;`, only the inner
    // operator in `typeof(typeof(p))` has an expression operand.
    void index_typeof_expression(SourceLocation keyword) {
      if (auto *type = typeof_expression(keyword))
        index_type_expression(type->getUnderlyingExpr());
      else if (auto *source = tracer.typeof_source(keyword)) {
        // After `typedef void Task(int);` and `#define NR __attribute__((noreturn))`,
        // both declarations in `typeof(Task *[2]) a NR, b NR;` share
        // one bound. Use the common token list until Clang restores
        // the expression for that bound.
        for (auto &token : tracer.typeof_operand(*source))
          if (token.isOneOf(tok::kw_typeof, tok::kw_typeof_unqual)) {
            if (auto *type = typeof_expression(token.getLocation()))
              index_type_expression(type->getUnderlyingExpr());
          } else if (token.is(tok::l_square))
            index_type_expression(source);
      }
    }

    bool VisitTypeLoc(TypeLoc loc) override {
      if (auto fn = loc.getAs<FunctionTypeLoc>(); fn && tracer.has_typeof_sources())
        index_parameters(fn);
      if (auto vector = loc.getAs<VectorTypeLoc>(); vector && declarator && !declarator->getLangOpts().CPlusPlus)
        return TraverseTypeLoc(vector.getElementLoc());
      if (auto type = loc.getAs<TypeOfExprTypeLoc>())
        index_type_expression(type.getUnderlyingExpr());
      else if (tracer.has_typeof_sources() && loc.getAs<FunctionTypeLoc>() && loc.getBeginLoc() == loc.getEndLoc())
        index_typeof_expression(loc.getBeginLoc());
      if (auto array = loc.getAs<ArrayTypeLoc>())
        index_type_expression(array.getSizeExpr());
      // Check expressions inside the type too. For example, the array bound
      // in `typedef int A[sizeof(struct T { int n; })];` defines `struct T`.
      // The recursive visit reaches `T` while the owner is still the alias.
      // This gives `T` the scope `"Typedef"` in `type_decl_scopes`.
      auto tag = loc.getAs<TagTypeLoc>();
      if (!tag || !tag.getTypePtr()->isTagOwned())
        return true;
      auto *decl = tag.getDecl();
      bool parameter = owner && StringRef(owner) == "Prototype" && !decl->getLangOpts().CPlusPlus;
      auto *canonical = decl->getCanonicalDecl();
      if (parameter)
        prototype_tags.insert(canonical);
      if (block.isValid())
        tag_blocks[decl] = block;
      if (owner && !external) {
        scopes[decl] = owner;
        // A callback parameter can declare a tag. For example, in
        // `void f(void (*cb)(struct S *));`, Clang can put the declaration
        // of `S` at file scope in the AST. Save the link to `f` while
        // visiting its parameter list. A use of an existing tag does
        // not change the function that declared the tag.
        if (parameter_function)
          tag_functions[decl] = parameter_function;
      }

      // In `struct { int n; } f(void), g(void);`, both functions return
      // the same unnamed record. If one name is inside an extra
      // `#ifdef`, prefer the other name so both builds share the type.
      // If the names are in separate branches, keep the first active
      // name to distinguish two inclusions of the header.
      // The same rule applies to `typeof(void (*)(struct S *)) a, b;`,
      // where both variables share the callback type.
      // An unnamed record can have a `typedef` name for linkage. Check
      // all its aliases so nested tags can use the same rule.
      if (parameter || (!decl->isImplicit() && !decl->getDeclName()))
        index_declarator(canonical, declarator);
      return true;
    }

  private:
    // Match unnamed types in external C headers across C and C++ builds.
    // In `typedef struct { int n; } *P;`, both builds need `P` to identify
    // the record. Check only written types and fields. Skip templates,
    // initializers and function bodies.
    void index_external_cpp(Decl *decl) {
      if (decl->isImplicit() || decl->isInvalidDecl() || decl->isTemplated())
        return;
      if (auto *linkage = dyn_cast<LinkageSpecDecl>(decl)) {
        if (linkage->getLanguage() == LinkageSpecLanguageIDs::C)
          for (auto *item : linkage->decls())
            index_external_cpp(item);
        return;
      }
      if (auto *record = dyn_cast<RecordDecl>(decl)) {
        if (record->isThisDeclarationADefinition() && (record->isStruct() || record->isUnion()) &&
            !isa<ClassTemplateSpecializationDecl>(record))
          for (auto *item : record->decls())
            if (isa<FieldDecl, RecordDecl>(item))
              index_external_cpp(item);
        return;
      }
      TypeSourceInfo *info = nullptr;
      if (auto *alias = dyn_cast<TypedefDecl>(decl))
        info = alias->getTypeSourceInfo();
      else if (isa<FieldDecl, VarDecl>(decl) && !isa<VarTemplateSpecializationDecl>(decl))
        info = cast<DeclaratorDecl>(decl)->getTypeSourceInfo();
      if (info)
        for (auto loc = info->getTypeLoc(); loc; loc = loc.getNextTypeLoc())
          if (auto tag = loc.getAs<TagTypeLoc>();
              tag && tag.getTypePtr()->isTagOwned() && !tag.getDecl()->getDeclName() && !tag.getDecl()->isImplicit())
            index_declarator(tag.getDecl()->getCanonicalDecl(), cast<NamedDecl>(decl));
    }

    // Keep a single name for all uses of a tag, including those in
    // another declarator of the same declaration.
    void index_declarator(const TagDecl *tag, const NamedDecl *name) {
      auto &first = tag_declarators[tag];
      if (name && name->getIdentifier() && name->getLocation().isValid() &&
          (!first || prefer_declarator(tag->getLocation(), name->getLocation(), first->getLocation())))
        first = name;
    }

    using RegionRank = std::pair<size_t, size_t>;

    // Rank each name against the tag so the choice stays consistent
    // for groups of three or more names. Prefer fewer conditions on
    // the name alone. For example, two names can share a header guard
    // while only one has an extra `#ifdef`. If the counts match, prefer
    // the name that shares more of the tag's enclosing conditions.
    RegionRank region_rank(SourceLocation tag, SourceLocation name) const {
      auto conditions = [&](SourceLocation loc) {
        llvm::SmallVector<SourceLocation, 4> path;
        for (auto r = tracer.conditional_region(loc); r.isValid(); r = tracer.conditional_region(r))
          path.push_back(r);
        return path;
      };
      auto tag_path = conditions(tag);
      auto name_path = conditions(name);
      while (!tag_path.empty() && !name_path.empty() && tag_path.back() == name_path.back()) {
        tag_path.pop_back();
        name_path.pop_back();
      }
      return {name_path.size(), tag_path.size()};
    }

    // Find a name that stays with the tag when a macro supplies an
    // optional declarator. In `struct { int n; } FIRST second(void);`,
    // `FIRST` can expand to `first(void),` or to no tokens. Prefer
    // `second`. If both names come from macros, check the conditions
    // around their definitions too. Use source order to break ties.
    bool prefer_declarator(SourceLocation tag, SourceLocation candidate, SourceLocation current) const {
      auto candidate_rank = region_rank(tag, candidate);
      auto current_rank = region_rank(tag, current);
      if (candidate_rank != current_rank)
        return candidate_rank < current_rank;
      if (candidate.isMacroID() != current.isMacroID())
        return candidate.isFileID();
      auto left = candidate;
      auto right = current;
      auto spelling = sm.getSpellingLoc(tag);
      while (left.isMacroID() || right.isMacroID()) {
        // A shorter expansion has no extra conditions at the remaining
        // levels. Compare from the innermost expansion outwards.
        candidate_rank = left.isMacroID() ? region_rank(spelling, sm.getSpellingLoc(left)) : RegionRank{};
        current_rank = right.isMacroID() ? region_rank(spelling, sm.getSpellingLoc(right)) : RegionRank{};
        if (candidate_rank != current_rank)
          return candidate_rank < current_rank;
        left = sm.getImmediateMacroCallerLoc(left);
        right = sm.getImmediateMacroCallerLoc(right);
      }
      return sm.isBeforeInTranslationUnit(candidate, current);
    }

    bool external = false;
    SourceLocation block, block_end;
    const NamedDecl *declarator = nullptr;
    const char *owner = nullptr;
    const FunctionDecl *parameter_function = nullptr;
  };

  void extract(TranslationUnitDecl *unit) {
    tracer.index_argument_invocations([&](SourceRange range) { return argument_spelling(range); });
    decl_index.index_typeof(ctx);
    decl_index.TraverseDecl(unit);
    if (!ctx.getLangOpts().CPlusPlus)
      find_repeated_tags();
    // Record linker names for C before `reuse_decl` can skip a shared
    // header. Linux and Darwin can use the same header but give a
    // function different linker names. This pass records `linker_symbols`
    // for C commands only. C++ declarations still take part in the main
    // visit.
    if (!ctx.getLangOpts().CPlusPlus) {
      ASTNameGenerator names(ctx);
      llvm::SmallPtrSet<const NamedDecl *, 32> seen;
      for (auto *decl : decl_index.symbols) {
        if (decl->isInvalidDecl() || !seen.insert(decl).second)
          continue;
        // Check later declarations too. An `asm` label on a later prototype
        // can set the linker name for all declarations of the function.
        auto name = names.getName(decl);
        if (!name.empty())
          if (auto id = usr_id(decl))
            writer.row(Rel::linker_symbols, writer.compilation_id(), id, flatten_ws(name),
                       decl->hasAttr<AsmLabelAttr>());
      }
    }
    if (!ctx.getLangOpts().CPlusPlus)
      emit_implicit_functions(unit);
    TraverseDecl(unit);
    type_parser.reset();
  }

  // Find an implicit field with a written type in C. For example, with
  // `-fms-extensions`, `typedef struct { int n; } Inner; struct Outer { Inner; };`
  // declares an unnamed field of type `Inner`. The usual traversal skips
  // the field. Visit its type in both the main visit and the reuse check.
  // An anonymous record definition already has its own declaration.
  static bool written_implicit_field(const Decl *decl) {
    auto *field = dyn_cast_or_null<FieldDecl>(decl);
    return field && field->isImplicit() && !field->getLangOpts().CPlusPlus && !field->isAnonymousStructOrUnion() &&
           field->getLocation().isValid() && field->getTypeSourceInfo() && !field->isInvalidDecl();
  }

  bool TraverseDecl(Decl *d) {
    if (!d)
      return RecursiveASTVisitor::TraverseDecl(d);

    // Skip declarations outside `ProjectRoot`, including external system headers.
    if (!in_project(d->getLocation(), ctx.getSourceManager()))
      return true;

    // A command can compile a file directly or include the file with other
    // options. Reuse an earlier declaration only if the declaration and
    // the names and types it uses still resolve to the same entities.
    std::string key = enc_func() ? "" : declaration_key(d);
    if (!key.empty() && writer.reuse_decl(key))
      return true;
    size_t start = writer.node_count();

    // Save the enclosing function before visiting a new function. Statements
    // and expressions need the function ID of the body that contains them.
    const FunctionDecl *fd = dyn_cast<FunctionDecl>(d);
    const FunctionDecl *prev = current_function;
    uint32_t prev_id = current_function_id;
    if (fd) {
      current_function = fd;
      current_function_id = usr_id(fd);
    }

    // A block literal has its own function name. Save the outer scope
    // so that a later use of `__func__` still names the outer function.
    auto previous_scope = name_scope;
    const Stmt *previous_block = current_block;
    if (isa<BlockDecl>(d)) {
      // A call to a block runs its own body. A `return` in that body
      // supplies the result of the block call. The enclosing function
      // continues after the call and can return a different value.
      current_function_id = node_id(d);
      current_block = nullptr;
      name_scope = {d, current_function_id};
    }

    // Record control flow for a function with a body. A prototype has no
    // control-flow graph.
    emit_cfg(fd);

    // Keep the owner of a type operand when visiting a parameter of
    // a function type. Other declarations can introduce their own operands.
    // In `sizeof(struct S { int member; })`, the expression defines
    // `struct S` and its field `member`. The field type has no link to
    // `sizeof` in `expr_type_uses`. In `sizeof(int (*)(long))`, the parameter
    // type `long` belongs to the function pointer type. Retain the link
    // from `sizeof` to `long` when visiting the parameter.
    auto previous_operand = type_operand;
    llvm::SaveAndRestore path(type_path);
    if (isa<ParmVarDecl>(d)) {
      // In `int f(x,y) long y; int x; { return x; }`, Clang assigns
      // scope indices in declaration order. The list `f(x,y)` puts
      // `x` first. Use that list and reserve `0` for the return type.
      auto params = type_path.params;
      auto found = std::find(params.begin(), params.end(), d);
      if (found != params.end())
        type_path.position = 1 + (found - params.begin());
    } else {
      type_operand = {};
      type_path = {};
    }
    // A variable initializer can declare another variable. For example,
    // in `auto x = ({ auto y = 1; y; });` inside a GNU C++ function, the
    // second `auto` belongs to `y`. Save the link for `x` before visiting `y`.
    // Otherwise, `var_decl_autos` could link `x` to the second `auto`.
    auto previous_auto = inferred_variable;
    inferred_variable = {};
    auto previous_owner = type_owner;
    type_owner = d;
    bool r = written_implicit_field(d) ? TraverseFieldDecl(cast<FieldDecl>(d)) : RecursiveASTVisitor::TraverseDecl(d);
    type_owner = previous_owner;
    inferred_variable = previous_auto;
    current_block = previous_block;
    type_operand = previous_operand;

    // Save the IDs of a declaration and its children together. A later
    // compilation that reuses the declaration also needs the child IDs.
    if (!key.empty())
      writer.finish_decl(key, start);
    name_scope = previous_scope;
    current_function = prev;
    current_function_id = prev_id;

    return r;
  }

  bool TraverseStmt(Stmt *s) {
    // Track loops and switches to find the targets of `break` and `continue`.
    bool track =
        s && (isa<ForStmt>(s) || isa<WhileStmt>(s) || isa<DoStmt>(s) || isa<CXXForRangeStmt>(s) || isa<SwitchStmt>(s));
    if (track)
      loops_switches.push_back(s);

    // Track the enclosing compound statement. Each pair of braces around
    // a group of statements introduces a new block.
    const Stmt *prev_block = current_block;
    if (s && isa<CompoundStmt>(s)) {
      uint32_t enclosing_block = current_block ? node_id(current_block) : 0;
      writer.row(Rel::blockscope, node_id(s), enclosing_block, enc_func());
      current_block = s;
    }

    // A function prototype can appear inside another function.
    // In `void f(void) { void g(int a[sizeof __func__]); }`, the name
    // `__func__` still refers to the array that contains `"f"`. The
    // bound of `a` is two, including the final NUL byte. Change
    // the owner of `__func__` only when a function body starts.
    auto previous_scope = name_scope;
    // A lambda capture belongs to the enclosing function. For example,
    // in `void f() { auto g = [p = __func__] { return __func__; }; }`,
    // `p` points to `"f"`. The body of `g` returns `"operator()"`.
    // Change the owner only when the visitor enters the lambda body.
    auto *previous_lambda = pending_lambda;
    if (auto *lambda = dyn_cast_or_null<LambdaExpr>(s))
      pending_lambda = lambda;
    if (s && pending_lambda && s == pending_lambda->getBody()) {
      auto *call = pending_lambda->getCallOperator();
      name_scope = {call, usr_id(call)};
      pending_lambda = nullptr;
    } else if (s && current_function && current_function != name_scope.body &&
               current_function->doesThisDeclarationHaveABody() && current_function->getBody() == s)
      name_scope = {current_function, current_function_id};

    // Visit the children while the enclosing block and loop are still
    // available. Restore the previous context after the visit.
    auto previous_operand = type_operand;
    type_operand = {dyn_cast_or_null<Expr>(s)};
    // In `int a[sizeof(long)];`, the expression owns `long`. Only
    // the element type `int` is a child of the array type.
    llvm::SaveAndRestore path(type_path, TypePath{});
    bool r = RecursiveASTVisitor::TraverseStmt(s);
    type_operand = previous_operand;

    pending_lambda = previous_lambda;
    name_scope = previous_scope;
    current_block = prev_block;
    if (track)
      loops_switches.pop_back();
    return r;
  }

  // Record a function even if the visitor cannot reach a declaration.
  // For example, `__builtin_abs` has no declaration in the source. A system
  // header can also supply the only declaration of a function. A use,
  // including a use of the address, can supply the name and return type.
  // Use `emit_implicit_functions` to identify the declaration at the
  // first use when the source has no prior declaration.
  void emit_function(uint32_t func_id, const FunctionDecl *fd) {
    if (!emitted_functions.insert(fd).second)
      return;
    writer.row(Rel::functions, func_id, fd->getNameAsString(), func_kind(fd), fd->isVariadic() ? 1 : 0);
    if (fd->isImplicit())
      writer.row(Rel::generated_nodes, func_id, "Function");
    if (unsigned builtin = fd->getBuiltinID()) {
      writer.row(Rel::builtin_functions, func_id);
      // The type of a built-in call can depend on the argument. For example,
      // `__builtin_elementwise_abs` can return `int` or `long` in the same file.
      // Clang can use `void` as a placeholder. For implicit built-ins with
      // custom type checks, record the function in `functions` and omit the
      // result from `func_ret`. Use `expr_types` for the type of each call.
      if (fd->isImplicit() && ctx.BuiltinInfo.hasCustomTypechecking(builtin))
        return;
    }
    if (auto ret = emit_type(fd->getReturnType()))
      writer.row(Rel::func_ret, func_id, ret);
  }

  // Check whether Clang created `fn` as the base of an OpenMP variant.
  // A variant is an implementation for a specific execution environment.
  // For example, a host variant can define `abs` between these directives.
  //
  //   `#pragma omp begin declare variant match(device={kind(host)})`
  //   `int abs(int x) { return x < 0 ? -x : x; }`
  //   `#pragma omp end declare variant`
  //
  // Clang can create a base function and a built-in declaration at the
  // name `abs`. Neither declaration comes from a call. Exclude both from
  // the check for an implicit declaration at the first use.
  static bool is_variant_base(const FunctionDecl *fn) {
    // A variant can also apply to a function that a previous call
    // declared. Only a base that Clang creates for the variant starts
    // at the same token as the variant. Preserve an earlier call.
    for (auto *attr : fn->specific_attrs<OMPDeclareVariantAttr>())
      if (auto *expr = attr->getVariantFuncRef())
        if (auto *ref = dyn_cast<DeclRefExpr>(expr->IgnoreParenImpCasts()))
          if (ref->getDecl()->getBeginLoc() == fn->getBeginLoc())
            return true;
    return false;
  }

  // Find implicit function declarations even when Clang removes the
  // expression that introduced the function.
  //
  // For example, this C90 declaration uses the GNU `vector_size` attribute
  // to set the vector size before the program declares `later`.
  //
  //   `typedef int V __attribute__((vector_size(sizeof(later()))));`
  //
  // Clang calculates the size and can omit the call from the syntax
  // tree. Check the declarations directly so a query can still find
  // the name `later` at its first use.
  void emit_implicit_functions(TranslationUnitDecl *unit) {
    // A vector size can contain a statement expression with a prototype.
    // Clang can remove the expression after calculating the size. The
    // enclosing function still lists the prototype among its declarations.
    // Save the positions of written names and OpenMP variant bases in
    // `written` so the first-use check can exclude those positions.
    llvm::DenseSet<SourceLocation> written;
    llvm::SmallVector<const DeclContext *, 32> pending{unit};
    while (!pending.empty()) {
      auto *context = pending.pop_back_val();
      for (auto *decl : context->noload_decls()) {
        if (auto *fn = dyn_cast<FunctionDecl>(decl); fn && (!fn->isImplicit() || is_variant_base(fn)))
          written.insert(fn->getLocation());
        if (auto *nested = dyn_cast<DeclContext>(decl))
          pending.push_back(nested);
      }
    }

    // Clang keeps file-scope declarations in `unit`. The external C
    // context lists names with external linkage that a function introduces
    // in its body. A later definition can refer back to the declaration
    // in that body. Check both lists to find the first declaration.
    for (auto *decl : unit->decls())
      if (auto *fn = dyn_cast<FunctionDecl>(decl); fn && fn->isImplicit())
        emit_implicit_site(fn, written);
    for (auto group : ctx.getExternCContextDecl()->noload_lookups(true))
      for (auto *decl : group)
        if (auto *fn = dyn_cast<FunctionDecl>(decl))
          emit_implicit_site(fn->getCanonicalDecl(), written);
  }

  // Record the source position of an implicit function declaration.
  // A query can use this position to show where a C program first
  // used a function without a prior declaration.
  //
  // In this C90 example, the call to `later` comes before its definition.
  //   `int caller(void) { return later(3); }`
  //   `int later(int x) { return x; }`
  //
  // The compiler declares `later` when it reads the call. The two
  // rows for `later` in `func_decls` share one function ID.
  // To find the implicit declaration, join `func_decls(id, f, 0)` to
  // `generated_nodes(id, "Declaration")`. The location for `id` covers
  // only the name `later` in the call. The definition has a separate
  // declaration ID. Its location covers the entire second line.
  //
  // A macro can supply the call. If `#define CALL() later(3)` supplies
  // the first use of `later`, `locations` covers the invocation `CALL()`.
  void emit_implicit_site(const FunctionDecl *fn, const llvm::DenseSet<SourceLocation> &written) {
    auto name = fn->getLocation();
    if (!fn->isImplicit() || fn->isInvalidDecl() || name.isInvalid() || !in_project(name, ctx.getSourceManager()))
      return;

    // Clang can supply a declaration for `printf` when the program
    // omits `<stdio.h>`. Record the implicit declaration in that case.
    // An intrinsic such as `__builtin_abs` needs no declaration. Omit
    // the implicit declaration row for that intrinsic.
    auto builtin = fn->getBuiltinID();
    if (builtin && !ctx.BuiltinInfo.isPredefinedLibFunction(builtin) &&
        !ctx.BuiltinInfo.isHeaderDependentFunction(builtin))
      return;

    // For `void free(void *);`, Clang can also create a built-in
    // declaration at the name `free`. Record only the written prototype.
    // Check the position because an overload can have a different ID.
    // Clang allows overloads in C with `__attribute__((overloadable))`.
    if (written.contains(name))
      return;

    auto function = usr_id(fn);
    if (!function)
      return;

    // Two commands can read the same header. Share the declaration ID
    // only if both commands give the same function and type at the same
    // position. Keep the link from each command to the declaration.
    auto key = "implicit:" + std::to_string(function) + ":" + std::to_string(type_id(fn->getType())) + "@" +
               source_site(name) + macro_position(name);
    tracer.macro_dependencies(name, {}, [&](uint32_t use, const char *kind) { key += kind + std::to_string(use); });
    if (writer.reuse_decl(key))
      return;
    size_t start = writer.node_count();
    emit_function(function, fn);
    auto site = node_id(fn);
    writer.row(Rel::func_decls, site, function, 0);
    if (auto signature = emit_type(fn->getType()))
      writer.row(Rel::func_decl_types, site, signature);
    writer.row(Rel::generated_nodes, site, "Declaration");
    auto result = fn->getReturnType();
    writer.row(Rel::func_decl_returns, site, emit_type(result), return_spelling(result));
    writer.row(Rel::func_prototypes, site, fn->hasPrototype() ? "inherited" : "none");
    // An implicit declaration can have no end position. Use the token
    // at `name` to get both ends of the function name in the source.
    ::emit_location(writer, ctx.getSourceManager(), ctx.getLangOpts(), site,
                    CharSourceRange::getTokenRange(name, name));
    emit_macro_dependencies(site, name);
    writer.finish_decl(key, start);
  }

  // Check whether the current declaration specifies `noreturn` itself.
  // A definition can inherit `noreturn` from a prototype. The caller
  // records `noreturn` in `decl_specifiers` for the function. If only
  // the prototype specifies the attribute, only the prototype gets
  // the `noreturn` row in `decl_site_specifiers`.
  static bool written_noreturn(const FunctionDecl *fn) {
    for (auto *attr : fn->attrs())
      if (isa<C11NoReturnAttr, CXX11NoReturnAttr, NoReturnAttr>(attr) && !attr->isInherited() && !attr->isImplicit())
        return true;
    // A GNU attribute can change the function type. For example,
    // after `void die(void) __attribute__((noreturn));`, the declaration
    // `typeof(die) stop;` can inherit the attribute. Check the signature
    // at `stop`. The inherited attribute gives no `noreturn` row for
    // `stop` in `decl_site_specifiers`.
    if (auto *info = fn->getTypeSourceInfo()) {
      if (auto signature = info->getTypeLoc().getAsAdjusted<FunctionTypeLoc>())
        return signature.getTypePtr()->getNoReturnAttr();
    }
    return false;
  }

  // Record the `attributes` row and location of each GNU `noreturn`
  // that applies to `fn`. Clang can keep only a flag on the function
  // type. Check the position of `noreturn` in the expanded text. Exclude
  // attributes on callback parameters and on declarations inside the
  // function body.
  void emit_noreturn(uint32_t function, FunctionDecl *fn) {
    auto *info = fn->getTypeSourceInfo();
    if (!info)
      return;
    auto signature = info->getTypeLoc().getAsAdjusted<FunctionTypeLoc>();
    if (!signature || !signature.getTypePtr()->getNoReturnAttr())
      return;

    auto &sm = ctx.getSourceManager();
    auto begin = fn->getBeginLoc(), end = fn->getEndLoc();
    if (fn->doesThisDeclarationHaveABody())
      if (auto *body = fn->getBody())
        end = body->getBeginLoc();
    if (begin.isInvalid() || end.isInvalid())
      return;
    // A function can return a pointer to a second function. For example,
    // after `typedef int (*Callback)(void);`, `void (*f(int))(Callback cb);`
    // declares `f` with an `int` parameter. The returned pointer names a
    // function that takes `cb`. Exclude attributes in both parameter lists
    // when checking `f`. For example, define `#define STOP __attribute__((noreturn))`.
    // In `STOP void (*factory(int a))(void (*cb)(void) STOP);`, only the
    // first `STOP` applies to `factory`.
    auto components = function_components(info->getTypeLoc(), signature);
    auto in_parameters = [&](SourceLocation loc) {
      return llvm::any_of(components, [&](const auto &part) {
        if (!part.location)
          return false;
        auto list = part.location.getParensRange();
        return list.isValid() && sm.isBeforeInTranslationUnit(list.getBegin(), loc) &&
               sm.isBeforeInTranslationUnit(loc, list.getEnd());
      });
    };
    auto first = decl_index.groups.lookup(begin).first;
    auto previous = decl_index.preceding.lookup(fn);
    // In an old-style C definition, the parameter declarations follow the
    // closing parenthesis. With `#define STOP __attribute__((noreturn))`,
    // consider `void f(cb) void (*cb)(void) STOP; { cb(); }`. The attribute
    // belongs to the callback. Exclude it when checking `f`.
    if (!fn->hasWrittenPrototype() && fn->getNumParams() && fn->doesThisDeclarationHaveABody())
      for (auto *param : fn->parameters())
        if (param->getBeginLoc().isValid() && sm.isBeforeInTranslationUnit(param->getBeginLoc(), end))
          end = param->getBeginLoc();
    if (end.isInvalid())
      return;
    // For a bracketed attribute, `following` identifies the first token
    // after the list. A leading attribute can end just before the first
    // token of the declaration. Include it when `following` equals `begin`.
    for (auto [loc, following, comma, brace] : tracer.noreturn_sites()) {
      // A return type can define a `struct`. A function pointer field inside
      // the braces can have its own `noreturn` attribute. For example, with
      // `#define STOP __attribute__((noreturn))`, the declaration
      // `struct S { void (*cb)(void) STOP; } *h(void) STOP;` has two attributes.
      // Only the second one belongs to `h`. Exclude the field attribute.
      if (brace.isValid() && sm.isBeforeInTranslationUnit(begin, brace))
        continue;
      // In `void a(void) ATTR, b(void) ATTR;` with `#define ATTR __attribute__((noreturn))`,
      // the first `ATTR` lies between `a` and the comma. Exclude an attribute
      // in that position when checking `b`. An attribute before the first
      // function name can apply to both functions.
      if (previous.isValid() && first.isValid() && sm.isBeforeInTranslationUnit(first, loc) &&
          (comma.isInvalid() || !sm.isBeforeInTranslationUnit(previous, comma)))
        continue;
      if ((following != begin && sm.isBeforeInTranslationUnit(loc, begin)) || sm.isBeforeInTranslationUnit(end, loc))
        continue;
      if (in_parameters(loc))
        continue;
      if (!ctx.getLangOpts().CPlusPlus && !components.empty() &&
          tracer.function_at(components, loc) != &components.front())
        continue;
      auto attr = writer.fresh_id();
      auto range = CharSourceRange::getTokenRange(loc, loc);
      auto text = Lexer::getSourceText(range, sm, ctx.getLangOpts());
      writer.row(Rel::attributes, attr, function, "noreturn", flatten_ws(text));
      ::emit_location(writer, sm, ctx.getLangOpts(), attr, range);
      emit_macro_dependencies(attr, loc);
    }
  }

  // Keep a summary for the entity and a record for each declaration.
  // For example, `extern int x;` and `int x = 1;` declare the same variable.
  // Use `decl_specifiers` to find `extern` on the shared variable ID.
  // Only the first declaration has `extern` in `decl_site_specifiers`.
  void emit_specifier(uint32_t entity, uint32_t site, const char *spec) {
    writer.row(Rel::decl_specifiers, entity, spec);
    writer.row(Rel::decl_site_specifiers, site, spec);
  }

  // Find the type in the declaration before the compiler adjusts it.
  // For example, `void f(int p[3]);` declares an array parameter. The
  // function receives an `int *`. Keep `int[3]` so a query can find the
  // bound. In `int a[] = {1, 2};`, the initializer supplies the length.
  // Keep `int[]` because the declaration has no written bound.
  uint32_t declared_type(const VarDecl *var, uint32_t resolved) {
    auto *info = var->getTypeSourceInfo();
    if (!info)
      return resolved;
    QualType type = info->getType();
    if (auto *param = dyn_cast<ParmVarDecl>(var))
      type = param->getOriginalType();

    // Use the type after deduction for `auto`. For `int x __attribute__((mode(DI)));`,
    // the attribute sets the width of `x`. The source type alone still says `int`.
    if (type.isNull() || type->isUndeducedType() || var->hasAttr<ModeAttr>() || ctx.hasSameType(type, var->getType()))
      return resolved;
    return emit_type(type);
  }

  // Print the return type with the aliases from the declaration. Use the
  // language mode of the command so C23 prints `bool`. Omit the file path
  // that Clang can add to the name of an anonymous record.
  std::string return_spelling(QualType result) const {
    auto policy = ctx.getPrintingPolicy();
    policy.AnonymousTagLocations = false;
    return flatten_ws(result.getAsString(policy));
  }

  bool VisitFunctionDecl(FunctionDecl *fd) {
    uint32_t func_id = usr_id(fd);
    if (!func_id) {
      llvm::errs() << "relic: no USR for function " << fd->getNameAsString() << "\n";
      return true;
    }

    // Use the definition for the location of `func_id`. A prototype has
    // a separate declaration ID and location.
    if (fd->isThisDeclarationADefinition())
      emit_location(func_id, fd);

    // Link the return type, attributes such as `noreturn` and documentation
    // to the function ID that all declarations share.
    emit_function(func_id, fd);
    emit_written_type(func_id, fd->getReturnType());
    emit_attributes(func_id, fd);
    emit_comment_binding(func_id, fd);

    // Record the storage class and explicit specifiers such as `static` and
    // `inline`. Check `noreturn` separately because a definition can inherit
    // `noreturn` from a prototype.
    if (const char *s = storage_spec(fd->getStorageClass()); *s)
      emit_specifier(func_id, node_id(fd), s);
    if (fd->isInlineSpecified())
      emit_specifier(func_id, node_id(fd), "inline");
    if (fd->isNoReturn())
      writer.row(Rel::decl_specifiers, func_id, "noreturn");

    if (written_noreturn(fd)) {
      writer.row(Rel::decl_site_specifiers, node_id(fd), "noreturn");
      emit_noreturn(func_id, fd);
    }

    if (auto *info = fd->getTypeSourceInfo())
      type_operands(node_id(fd), info->getTypeLoc());

    // Record each parameter's type, location and position so a query
    // can match the parameter to an argument. Both `func_params` and
    // `call_args` count positions from zero.
    unsigned pos = 0;
    for (ParmVarDecl *param : fd->parameters()) {
      uint32_t param_id = usr_id(param);
      if (!param_id) {
        llvm::errs() << "relic: no USR for parameter " << param->getNameAsString() << "\n";
        pos++;
        continue;
      }

      // A prototype and a definition can use different parameter names.
      // For example, `void f(int x);` followed by `void f(int y) {}` gives
      // `x` and `y` the same parameter ID. Keep each name on its own declaration.
      // A `typedef` can supply an implicit parameter without a name at the
      // function declaration. Keep the `func_params` row for that parameter
      // and omit the `param_decls` row.
      auto tid = emit_type(param->getType());
      if (!param->isImplicit()) {
        uint32_t site = node_id(param);
        writer.row(Rel::param_decls, site, node_id(fd), pos, param_id, param->getNameAsString());
        remember_decl_type(param, param->getTypeSourceInfo());
        emit_location(site, param);
        emit_declaration_macros(site, param);
        emit_decl_name(site, param);
        // A prototype can declare `int a[4]` and the definition can use
        // `int *a`. Both declarations share a parameter ID. Use the
        // parameter declaration ID to keep the array type on the prototype.
        writer.row(Rel::param_decl_types, site, tid, declared_type(param, tid));
        if (auto *info = param->getTypeSourceInfo())
          if (auto *alias = written_alias(info->getTypeLoc()))
            writer.row(Rel::param_decl_aliases, site, emit_alias(alias));
        // `VisitVarDecl` skips parameters in prototypes. Keep the attributes
        // from the prototype so a query can find `nonnull` on the parameter
        // in the body, even if the definition changes the parameter name.
        if (!fd->isThisDeclarationADefinition()) {
          emit_attributes(param_id, param);
          emit_dimensions(site, param->getTypeSourceInfo());
        }
      }

      emit_written_type(param_id, param->getType());
      // Read the array bound from each declaration. For example, in
      // `void copy(int n, int a[static n]);`, `getType()` gives `int *` for `a`.
      // Only the brackets show the minimum bound `n`. A definition can use
      // another bound or a pointer. Use `param_array_bounds` to keep each
      // written array bound with the declaration that supplies it.
      if (auto *info = param->getTypeSourceInfo(); info && !param->isImplicit()) {
        // A parameter has no declaration statement. In a function
        // definition, visit the conversions for each written bound here.
        if (fd->isThisDeclarationADefinition())
          for (TypeLoc loc = info->getTypeLoc(); loc; loc = next_decl_type(loc))
            if (auto array = loc.getAs<VariableArrayTypeLoc>())
              visit_bound_conversions(array);
        if (auto array = info->getTypeLoc().getAsAdjusted<ArrayTypeLoc>()) {
          Expr *bound = array.getSizeExpr();
          auto modifier = array.getTypePtr()->getSizeModifier();
          writer.row(Rel::param_array_bounds, node_id(fd), pos, bound ? node_id(bound) : 0,
                     modifier == ArraySizeModifier::Static ? "static"
                     : modifier == ArraySizeModifier::Star ? "star"
                                                           : "normal");
        }
      }
      writer.row(Rel::func_params, param_id, tid, func_id, pos);
      emit_location(param_id, param);
      pos++;
    }

    // Give each prototype and definition a separate declaration ID.
    // Use `func_id` to find all declarations of the same function.
    uint32_t decl_id = node_id(fd);
    writer.row(Rel::func_decls, decl_id, func_id, fd->isThisDeclarationADefinition() ? 1 : 0);
    remember_decl_type(fd, fd->getTypeSourceInfo());
    // In C17, `int f(); int f(int n);` gives one function two types.
    // Use the type that Clang resolved at each declaration.
    if (auto signature = emit_type(fd->getType()))
      writer.row(Rel::func_decl_types, decl_id, signature);
    emit_decl_name(decl_id, fd);
    // Use the return type from each declaration. For example, after
    // `int (*f(void))[4];`, the function type for `int (*f(void))[];`
    // inherits the bound `4`. The second declaration has no written bound.
    // Record `int (*)[]` for that declaration.
    auto result = fd->getDeclaredReturnType();
    auto type = result->isUndeducedType() ? fd->getReturnType() : result;
    writer.row(Rel::func_decl_returns, decl_id, emit_type(type), return_spelling(result));
    if (auto *alias = return_alias(fd, result))
      writer.row(Rel::return_aliases, decl_id, emit_alias(alias));
    if (auto *alias = function_alias(fd))
      writer.row(Rel::func_decl_typedefs, decl_id, emit_alias(alias));
    // Classify the prototype on each declaration. In C17, `int f(void);`
    // gives `"written"`. A later `int f();` keeps that prototype and gives
    // `"inherited"`. Alone, `int f();` specifies no parameter count and gives
    // `"none"`. For an implicit declaration, `emit_implicit_site` also uses
    // `"inherited"` for a prototype that the compiler supplies.
    writer.row(Rel::func_prototypes, decl_id,
               fd->hasWrittenPrototype()     ? "written"
               : fd->hasInheritedPrototype() ? "inherited"
                                             : "none");
    tracer.declaration_lines(decl_id, fd);
    emit_location(decl_id, fd);
    emit_declaration_macros(decl_id, fd);

    return true;
  }

  bool VisitVarDecl(VarDecl *vrd) {
    // `VisitFunctionDecl` records parameter names at each prototype.
    // Use the definition for the variable in the function body. Otherwise,
    // a name change could add a second variable for the same parameter.
    if (skip_prototype_param(vrd))
      return true;

    uint32_t id = usr_id(vrd);
    if (!id) {
      llvm::errs() << "relic: no USR for variable " << vrd->getNameAsString() << "\n";
      return true;
    }

    // Keep both the resolved type and the type name in the declaration.
    auto tid = emit_type(vrd->getType());
    emit_written_type(id, vrd->getType());

    // Link a variable-length array to its run-time bound. For example,
    // in `void f(int n) { int v[n]; }`, `vla_sizes` links `v` to the use of `n`.
    if (const VariableArrayType *vla = ctx.getAsVariableArrayType(vrd->getType()))
      if (Expr *se = vla->getSizeExpr()) {
        // Visit the implicit read of `n` as well as the reference to `n`.
        // Use the reference as the bound in `vla_sizes`.
        TraverseStmt(se);
        writer.row(Rel::vla_sizes, id, node_id(se->IgnoreImpCasts()));
      }

    // Use the variable ID to link the name, type, scope and documentation.
    writer.row(Rel::variables, id, vrd->getNameAsString(), var_kind(vrd), tid, enc_func());
    emit_location(id, vrd);
    emit_attributes(id, vrd);
    emit_comment_binding(id, vrd);

    // Give each declaration a separate ID. A query can then distinguish
    // a declaration from a definition of the same variable.
    uint32_t decl_id = node_id(vrd);
    emit_dimensions(decl_id, vrd->getTypeSourceInfo());
    writer.row(Rel::var_decls, decl_id, id, var_def_kind(vrd));
    remember_decl_type(vrd, vrd->getTypeSourceInfo());
    // Keep both types on the declaration. For example, in
    // `extern int a[]; int a[] = {1, 2};`, both declarations specify
    // `int[]`. The initializer gives only the second declaration the
    // resolved type `int[2]`. The variable ID is the same for both.
    writer.row(Rel::var_decl_types, decl_id, tid, declared_type(vrd, tid));
    if (auto *info = vrd->getTypeSourceInfo())
      if (auto loc = info->getTypeLoc().getContainedAutoTypeLoc())
        inferred_variable = {loc, decl_id};
    if (!isa<ParmVarDecl>(vrd) || isa<BlockDecl>(vrd->getDeclContext()))
      emit_decl_name(decl_id, vrd);
    tracer.declaration_lines(decl_id, vrd);
    emit_location(decl_id, vrd);
    emit_declaration_macros(decl_id, vrd);

    // Keep the storage class, such as `static`, `extern` or `register`, and the
    // `const` and `volatile` qualifiers on the variable and declaration.
    if (const char *s = storage_spec(vrd->getStorageClass()); *s)
      emit_specifier(id, decl_id, s);
    if (vrd->getType().isConstQualified())
      emit_specifier(id, decl_id, "const");
    if (vrd->getType().isVolatileQualified())
      emit_specifier(id, decl_id, "volatile");

    // Link a variable to its initializer. In `int x = 5;`, `var_inits`
    // links `x` to the literal `5`.
    if (vrd->hasInit()) {
      Expr *root = vrd->getInit();
      if (auto *list = dyn_cast<InitListExpr>(root); list && list->getSyntacticForm())
        root = list->getSyntacticForm();
      // A range loop can give a variable an implicit initializer. For
      // example, in `int values[] = {1}; for (int x : values) {}` inside a
      // function, Clang visits `values` and skips the initializer of `x`.
      // Omit the `expr_owners` link because `exprs` has no row for that
      // initializer. The ID in `var_inits` still identifies the implicit
      // initializer. A join to `exprs` on that ID has no match.
      if (!vrd->isCXXForRangeDecl())
        expression_owner(decl_id, root, "Initializer");
      Expr *init = vrd->getInit()->IgnoreImpCasts();
      // Use the ID of the list in the source. Queries use the same ID
      // to find `field_inits` and `element_inits`.
      init = written_initializer(init, vrd->getType());
      uint32_t expr_id = emit_location_by_node_id(init);
      emit_expr_text(expr_id, init);
      writer.row(Rel::var_inits, id, expr_id, enc_func());
    }

    return true;
  }

  bool VisitDeclStmt(DeclStmt *ds) {
    uint32_t stmt_id = node_id(ds);
    int index = 0;
    for (Decl *d : ds->decls()) {
      // Two local `extern` declarations can refer to one variable. Use
      // `decl_stmt_vars` for the shared variable ID and `decl_stmt_decls`
      // for the declaration in each statement. Only variables have rows
      // in `decl_stmt_vars`. Both indexes count every declaration in the
      // statement, including declarations without a variable row.
      if (auto *vd = dyn_cast<VarDecl>(d)) {
        uint32_t var_id = usr_id(vd);
        if (var_id)
          writer.row(Rel::decl_stmt_vars, stmt_id, index, var_id, enc_func());
        else
          llvm::errs() << "relic: no USR for variable in DeclStmt " << vd->getNameAsString() << "\n";
      }
      if (in_project(d->getLocation(), ctx.getSourceManager()) && !d->isImplicit()) {
        // Preserve the order of declarations in a statement. For example, in
        // `struct S { int x; } a, b;` the definition of `S` has index `0`. Use the
        // declaration ID. A forward declaration of `S` has the same type ID
        // but belongs to a different statement.
        if ((isa<VarDecl, FunctionDecl>(d) && usr_id(d)) || (isa<TypedefNameDecl>(d) && !d->isInvalidDecl()) ||
            (isa<TagDecl>(d) && has_tag_site(cast<TagDecl>(d))) || isa<StaticAssertDecl>(d))
          writer.row(Rel::decl_stmt_decls, stmt_id, index, node_id(d));
      }
      index++;
    }

    return true;
  }

  // Classify the lexical scope for `type_decl_scopes`. In C, a tag
  // inside a `struct` can also be visible outside the `struct`. Use the
  // enclosing declaration to record where the author wrote the tag.
  // Use `"Other"` for a context outside the record, function, method
  // and file categories.
  static const char *type_scope(const Decl *decl) {
    auto *scope = decl->getLexicalDeclContext();
    if (scope->isRecord())
      return "Record";
    if (scope->isFunctionOrMethod())
      return "Function";
    if (scope->isFileContext())
      return "File";
    return "Other";
  }

  bool has_tag_site(const TagDecl *decl) {
    return !decl->isImplicit() && !decl->isInvalidDecl() && decl->getLocation().isValid() &&
           type_id(ctx.getCanonicalTagType(decl));
  }

  bool VisitTagDecl(TagDecl *decl) {
    if (!has_tag_site(decl))
      return true;
    auto found = decl_index.scopes.find(decl);
    emit_tag_site(decl, found == decl_index.scopes.end() ? type_scope(decl) : found->second);
    return true;
  }

  // Find the function that contains a tag or a `typedef`. For example,
  // in `void f(void) { struct A { struct B { int n; } b; }; }`, the
  // immediate scope of `B` is `A`. Follow the enclosing declarations
  // to find `f`. A file-scope declaration has no function.
  const FunctionDecl *type_function(const NamedDecl *decl) const {
    if (auto *tag = dyn_cast<TagDecl>(decl))
      if (auto *fn = decl_index.tag_functions.lookup(tag))
        return fn;
    for (auto *parent = decl->getLexicalDeclContext(); parent; parent = parent->getLexicalParent()) {
      if (auto *fn = dyn_cast<FunctionDecl>(parent))
        return fn;
      if (auto *tag = dyn_cast<TagDecl>(parent))
        if (auto *fn = decl_index.tag_functions.lookup(tag))
          return fn;
    }
    return nullptr;
  }

  // Record the immediate scope and the enclosing function of a type.
  // For example, consider a structure inside a function.
  //
  //   `void f(void) { struct A { struct B { int n; } b; }; }`
  //
  // Use `type_decl_scopes` to find the record scope of `B`.
  // Use `type_decl_functions` to find `f`, even when a record or
  // a `typedef` contains the declaration.
  void emit_type_site(uint32_t site, const NamedDecl *decl, const char *scope) {
    writer.row(Rel::type_decl_scopes, site, scope);
    emit_decl_name(site, decl);
    if (auto *fn = type_function(decl))
      if (auto id = usr_id(fn))
        writer.row(Rel::type_decl_functions, site, id);
  }

  // Check whether a tag stands alone, as in `struct A { int n; };`.
  // A later reference can make `isFreeStanding()` true. In
  // `struct A { int n; } a; struct A const;`, the definition of `A`
  // remains part of the declaration of `a`. Check the original
  // declaration before choosing the value for `tag_decl_forms`.
  static bool standalone_tag(const TagDecl *decl) {
    if (!decl->isFreeStanding())
      return false;
    if (!decl->isEmbeddedInDeclarator())
      return true;

    // Clang can mark the type of an anonymous member as both
    // free-standing and part of a declarator. With `-fms-extensions`,
    // the member can have a named type. For example, consider
    // `struct Outer { const struct Inner { int n; }; };`.
    // The compiler adds an unnamed field that starts at `const`.
    // Compare the position of `Inner` in the field type with the
    // position of the declaration. A match gives `"Standalone"` in
    // `tag_decl_forms`. A later use of `Inner` has a different position
    // even if the use refers to the same definition.
    auto *record = dyn_cast<RecordDecl>(decl);
    if (!record)
      return false;
    if (record->isAnonymousStructOrUnion())
      return true;
    if (auto *parent = dyn_cast<RecordDecl>(record->getLexicalDeclContext())) {
      for (auto *field : parent->fields()) {
        if (!field->isImplicit())
          continue;
        auto *info = field->getTypeSourceInfo();
        if (!info)
          continue;
        // A qualifier can hide the name of the record. For a field of
        // type `_Atomic struct Inner`, look inside the atomic type to
        // find the source position of `Inner`.
        for (auto loc = info->getTypeLoc(); loc; loc = loc.getNextTypeLoc())
          if (auto tag = loc.getAs<TagTypeLoc>(); tag && tag.getNameLoc() == record->getLocation())
            return true;
      }
    }
    return false;
  }

  void emit_tag_site(TagDecl *decl, const char *scope) {
    auto type = emit_type(ctx.getCanonicalTagType(decl));
    if (!type)
      return;
    auto site = node_id(decl);
    writer.row(Rel::tag_decls, site, type, decl->getNameAsString(), decl->isThisDeclarationADefinition());
    if (auto *enumeration = dyn_cast<EnumDecl>(decl))
      remember_decl_type(decl, enumeration->getIntegerTypeSourceInfo());
    // Both `struct A { int n; };` and `struct B { int n; } b;` can have
    // file scope. Only the first declaration stands alone. Keep the
    // form separate from the scope so a query can find either property.
    writer.row(Rel::tag_decl_forms, site, standalone_tag(decl) ? "Standalone" : "Embedded");
    emit_type_site(site, decl, scope);
    emit_location(site, decl);
    emit_declaration_macros(site, decl);
  }

  // Check whether Clang can measure a written record definition. A
  // forward declaration has no fields. A template can depend on a type
  // that the caller has not yet supplied.
  bool has_record_layout(const RecordDecl *rd) {
    return rd->isCompleteDefinition() && !rd->isDependentType() && has_tag_site(rd);
  }

  // Check whether alignment on `decl` depends on a template argument.
  // The caller checks the record, each field and its type aliases.
  // In `template<int N> struct S { char c; alignas(N) int x; };`, the
  // alignment can move `x` even though `int` has a known size. Clang
  // needs a value for `N` before it can determine the offset of `x`.
  static bool needs_alignment(const Decl *decl) {
    for (const auto *attr : decl->specific_attrs<AlignedAttr>())
      if (attr->isAlignmentDependent())
        return true;
    return false;
  }

  // Check the storage that a field needs before Clang calculates offsets.
  // For example, in `template<class T> struct A { T *p[2]; };` the
  // array stores two pointers. The size of `T` does not affect the
  // size of a pointer. An array of two objects of type `T` needs the
  // size of each object.
  bool needs_template_size(QualType type) {
    // A type alias can have its own alignment. Check each alias
    // before replacing the name with its underlying type.
    for (;;) {
      if (auto *alias = dyn_cast<TypedefType>(type); alias && needs_alignment(alias->getDecl()))
        return true;
      auto inner = type.getSingleStepDesugaredType(ctx);
      if (inner == type)
        break;
      type = inner;
    }
    if (auto *array = ctx.getAsArrayType(type))
      return isa<DependentSizedArrayType>(array) || needs_template_size(array->getElementType());
    if (!type->isDependentType())
      return false;
    if (auto *record = type->getAsRecordDecl())
      return needs_template_layout(record);
    if (auto *enumeration = type->getAs<EnumType>()) {
      // An earlier declaration can give the integer type. The later
      // definition can add an alignment that depends on a template
      // argument. Use the definition whenever Clang has one.
      auto *decl = enumeration->getDecl()->getDefinitionOrSelf();
      auto base = decl->getIntegerType();
      return needs_alignment(decl) || base.isNull() || base->isDependentType();
    }
    // A pointer to a member can depend on the inheritance model on
    // Microsoft targets. The Itanium application binary interface fixes
    // the size for each kind of member pointer, even before the class
    // definition is complete.
    if (type->isMemberPointerType())
      return !ctx.getTargetInfo().getCXXABI().isItaniumFamily();
    return !type->isPointerType() && !type->isReferenceType();
  }

  // Check whether a template argument can change a field offset.
  // For example, `template<class T> struct A { int n; };` always has
  // the same field. In `template<class T> struct B { T x; int n; };`,
  // the size of `x` affects the offset of `n`. Clang needs the type
  // of `T` before it can calculate the layout of `B`.
  bool needs_template_layout(const RecordDecl *rd) {
    if (!rd->isDependentType())
      return false;
    rd = rd->getDefinition();
    if (!rd || rd->isInvalidDecl())
      return true;
    // A template can refer to its own type through a nested record.
    // For example, Clang accepts this template before instantiation.
    //
    //   `template<class T> struct A { struct B { A a; } b; };`
    //
    // To find the size of `A`, the visitor checks `B`, then `A` again.
    // Set `pending_layouts` to `true` for `A` before checking `B`. The
    // second visit then treats the layout as unknown and stops the cycle.
    auto [it, first] = pending_layouts.try_emplace(rd, true);
    if (!first)
      return it->second;
    // A nested class can inherit from its enclosing template. Clang
    // excludes that base from `hasAnyDependentBases()`. Check each
    // base type because its size also affects the first field offset.
    if (auto *cxx = dyn_cast<CXXRecordDecl>(rd))
      for (const auto &base : cxx->bases())
        if (base.getType()->isDependentType())
          return true;
    if (needs_alignment(rd))
      return true;
    for (const FieldDecl *field : rd->fields())
      if (needs_template_size(field->getType()) || needs_alignment(field) ||
          (field->isBitField() && field->getBitWidth()->isValueDependent()))
        return true;
    pending_layouts[rd] = false;
    return false;
  }

  bool VisitRecordDecl(RecordDecl *rd) {
    if (!rd->isCompleteDefinition() || rd->isInvalidDecl())
      return true;

    // Use the underlying `struct` or `union` type so a `typedef` and the
    // original type refer to the same record.
    QualType rt = ctx.getCanonicalTagType(rd);
    emit_type(rt);

    // Use the record type ID to link the definition to the location,
    // attributes and documentation.
    uint32_t record_tid = type_id(rt);
    if (!record_tid)
      return true;
    emit_location(record_tid, rd);
    emit_attributes(record_tid, rd);
    emit_comment_binding(record_tid, rd);

    // Record the declaration of a template even when its size is unknown.
    // Wait for a complete layout before asking Clang for field offsets.
    if (needs_template_layout(rd)) {
      // In `template<class T> struct S { T item; int n; };`, the size
      // of `T` determines the offset of `n`. Keep both names so a
      // query can find their declarations before the layout is known.
      for (const auto *field : rd->fields())
        if (auto id = usr_id(field)) {
          emit_member_name(id, field);
          emit_location(id, field);
          emit_written_type(id, field->getType());
          emit_attributes(id, field);
          emit_comment_binding(id, field);
        }
      return true;
    }

    // Two commands can give the same record type different layouts.
    // Keep the measurements and field IDs on the definition. Join its
    // declaration ID to `compilation_nodes(compilation_id, node_id)` on
    // `node_id` to select the layout for one command.
    auto site = has_record_layout(rd) ? node_id(rd) : 0;
    if (site) {
      writer.row(Rel::record_layouts, site, ctx.getTypeSizeInChars(rt).getQuantity(),
                 ctx.getTypeAlignInChars(rt).getQuantity());
      writer.row(Rel::record_traits, site, int(rt.isPODType(ctx)), int(rt->isStandardLayoutType()));
    }

    // Keep each field in declaration order. Record the type and location
    // of each field separately.
    for (FieldDecl *field : rd->fields()) {
      uint32_t fid = usr_id(field);
      if (!fid) {
        llvm::errs() << "relic: no USR for field " << field->getNameAsString() << "\n";
        continue;
      }

      if (site)
        writer.row(Rel::record_fields, site, fid);
      if (field->isImplicit())
        writer.row(Rel::generated_nodes, fid, "Field");

      // For `unsigned flag : 1;`, both `bits` and `declared_bits` in
      // `bit_fields` have the value `1`. Use the declared width in bits for
      // both columns, even when a C++ bit-field includes padding. For
      // example, on a target with eight-bit bytes, `unsigned char n : 10;`
      // has two padding bits. Both columns give `10`. Neither column gives
      // the number of bits available for the value alone.
      if (field->isBitField()) {
        expression_owner(fid, field->getBitWidth(), "Width");
        unsigned width = field->getBitWidthValue();
        writer.row(Rel::bit_fields, fid, width, width);
      }

      // Clang measures the offset from the start of the record in bits.
      // For example, in `struct S { int x; char y; };`, `y` starts at bit 32
      // if `x` occupies four 8-bit bytes and no padding precedes `y`.
      // The row in `fields` has byte offset `4` and bit offset `0`.
      uint64_t bit_offset = ctx.getFieldOffset(field);

      // Link each field to the enclosing record. Keep the type, location,
      // attributes and documentation on the field ID.
      auto ftid = type_id(field->getType());
      emit_type(field->getType());
      emit_written_type(fid, field->getType());
      if (auto *info = field->getTypeSourceInfo())
        type_operands(fid, info->getTypeLoc());
      emit_attributes(fid, field);
      emit_comment_binding(fid, field);
      emit_location(fid, field);
      emit_member_name(fid, field);
      writer.row(Rel::fields, fid, field->getNameAsString(), ftid, record_tid, field->getFieldIndex(), bit_offset / 8,
                 bit_offset % 8);
    }

    return true;
  }

  bool VisitEnumDecl(EnumDecl *ed) {
    // A forward declaration has no enumerators. Read the enumerators
    // only from the definition.
    if (!ed->isCompleteDefinition())
      return true;

    uint32_t enum_tid = emit_type(ctx.getCanonicalTagType(ed));
    if (!enum_tid)
      return true;
    emit_location(enum_tid, ed);
    emit_attributes(enum_tid, ed);
    emit_comment_binding(enum_tid, ed);

    emit_enum_constants(ed, enum_tid, true);
    return true;
  }

  bool VisitStaticAssertDecl(StaticAssertDecl *sad) {
    uint32_t assert_id = node_id(sad);
    uint32_t cond_id = sad->getAssertExpr() ? node_id(sad->getAssertExpr()) : 0;
    std::string message;
    if (const auto *msg = dyn_cast_or_null<StringLiteral>(sad->getMessage()))
      message = flatten_ws(msg->getString());
    expression_owner(assert_id, sad->getAssertExpr(), "Condition");
    expression_owner(assert_id, sad->getMessage(), "Message");
    writer.row(Rel::static_asserts, assert_id, cond_id, message);
    emit_location(assert_id, sad);
    emit_declaration_macros(assert_id, sad);

    return true;
  }

  // Check whether a `typedef` supplies the complete function signature.
  // For example, after `typedef int Handler(int); typedef int Count;`,
  // `Handler run;` declares a function. In `Count run(int);`, `Count` names
  // only the return type. Stop at the signature so only `Handler` gives
  // a `func_decl_typedefs` row.
  const TypedefNameDecl *function_alias(const FunctionDecl *fd) {
    auto *info = fd->getTypeSourceInfo();
    if (!info)
      return nullptr;
    auto loc = info->getTypeLoc();
    if (auto alias = loc.getAsAdjusted<TypedefTypeLoc>())
      return alias.getTypePtr()->getDecl();
    return attributed_function_alias(loc.getAsAdjusted<FunctionTypeLoc>());
  }

  // Find the name visible at a token that Clang replaced with a
  // function type. In `typedef void Task(void); void f(void) { typedef void Task(void); Task g; }`,
  // the name in `Task g;` belongs to the later declaration. Of the
  // blocks that contain the token, select the last declaration before
  // the token. Check file scope only if no local declaration applies.
  NamedDecl *visible_name(SourceLocation loc) {
    auto &sm = ctx.getSourceManager();
    auto *name = tracer.identifier(loc);
    if (!name)
      return nullptr;
    // A name enters scope after its declarator. After `typedef void Work(int);`,
    // a block can declare `typedef void Work(Work *arg);`. The type of
    // `arg` still uses the outer `Work`.
    auto visible = [&](const NamedDecl *decl) {
      auto end = decl->getLocation();
      if (decl->isInvalidDecl())
        return false;
      // Clang supplies some aliases before the first source token.
      // An implicit alias such as `__builtin_va_list` has no location.
      if (end.isInvalid())
        return decl->isImplicit() && isa<TypedefNameDecl>(decl);
      // An enumerator enters scope after its initializer. With
      // `typedef int N;`, the inner declaration
      // `enum { N = sizeof(N) };` still uses the alias in `sizeof`.
      if (isa<EnumConstantDecl>(decl))
        return decl->getEndLoc().isValid() && sm.isBeforeInTranslationUnit(decl->getEndLoc(), loc);
      // The name is visible in the initializer and in a function
      // body. Exclude both when finding the end of the declarator.
      if (auto *info = DeclarationIndex::declaration_type(decl)) {
        auto last = info->getTypeLoc().getEndLoc();
        if (last.isValid() && sm.isBeforeInTranslationUnit(end, last))
          end = last;
      }
      // A calling convention such as `ms_abi` can end Clang's range
      // before the parameter list. Include its closing parenthesis.
      end = decl_index.declarator_end(decl, end);
      return end.isValid() && sm.isBeforeInTranslationUnit(end, loc);
    };
    if (auto found = decl_index.local_names.find(name->getName()); found != decl_index.local_names.end()) {
      NamedDecl *selected = nullptr;
      for (auto [decl, end] : found->second)
        if (sm.isBeforeInTranslationUnit(loc, end) && visible(decl) &&
            (!selected || sm.isBeforeInTranslationUnit(selected->getLocation(), decl->getLocation())))
          selected = decl;
      if (selected)
        return selected;
    }
    for (auto *decl : ctx.getTranslationUnitDecl()->lookup(name)) {
      if (!isa<TypedefNameDecl, VarDecl, FunctionDecl, EnumConstantDecl>(decl))
        continue;
      // A lookup can return a later declaration of the same `typedef`.
      while (decl && !visible(decl))
        decl = dyn_cast_or_null<NamedDecl>(decl->getPreviousDecl());
      if (decl)
        return decl;
    }
    return nullptr;
  }

  // Match a function signature at the correct pointer depth. With
  // `typedef void Task(void); typedef Task *Callback;`, the source
  // can say `Task *p` or `Callback p`. Match the pointer only for
  // `Callback`. The inner function type matches `Task`.
  bool same_function_type(QualType actual, QualType declared) const {
    while (!actual->isFunctionType() && !declared.isNull()) {
      if (auto *array = ctx.getAsArrayType(actual)) {
        auto *other = ctx.getAsArrayType(declared);
        if (!other)
          break;
        actual = array->getElementType();
        declared = other->getElementType();
      } else if (actual->isPointerType() || actual->isBlockPointerType()) {
        if (declared->isPointerType() != actual->isPointerType())
          break;
        actual = actual->getPointeeType();
        declared = declared->getPointeeType();
      } else {
        break;
      }
    }
    // A function can inherit a prototype from an earlier declaration.
    // Compare return and parameter types and the variadic flag to find
    // the alias. Ignore calling attributes added to the function.
    auto *fn = actual->getAs<FunctionType>();
    auto *base = declared.isNull() ? nullptr : declared->getAs<FunctionType>();
    // A return type can contain a variable array bound too. Clang
    // creates a new array type each time it reads the bound.
    if (!base || !fn || !ctx.typesAreCompatible(base->getReturnType(), fn->getReturnType()))
      return false;
    auto *a = dyn_cast<FunctionProtoType>(base);
    auto *b = dyn_cast<FunctionProtoType>(fn);
    if (!a || !b)
      return a == b;
    return a->isVariadic() == b->isVariadic() && a->getNumParams() == b->getNumParams() &&
           std::equal(a->param_type_begin(), a->param_type_end(), b->param_type_begin(),
                      [&](QualType x, QualType y) { return ctx.typesAreCompatible(x, y); });
  }

  // Identify a C type that Clang put at one token after applying
  // a function attribute. A pointer and its target can share that token.
  bool replaced_function_type(TypeLoc loc) const {
    return loc && !ctx.getLangOpts().CPlusPlus &&
           (loc.getAs<FunctionTypeLoc>() || loc.getAs<PointerTypeLoc>() || loc.getAs<ArrayTypeLoc>() ||
            loc.getAs<BlockPointerTypeLoc>()) &&
           loc.getBeginLoc().isValid() && loc.getBeginLoc() == loc.getEndLoc();
  }

  // Recover the function alias that an attribute hides in the AST.
  // For example, after `typedef void Task(void);`, Clang can replace
  // `Task` in `Task stop __attribute__((noreturn));` with a function
  // type at the same position. Accept only the name in scope at that
  // token and check that its signature matches.
  const TypedefNameDecl *attributed_function_alias(TypeLoc loc) {
    if (!replaced_function_type(loc))
      return nullptr;
    auto *alias = dyn_cast_or_null<TypedefNameDecl>(visible_name(loc.getBeginLoc()));
    return alias && same_function_type(loc.getType(), alias->getUnderlyingType()) ? alias : nullptr;
  }

  // Ask Clang to read the type name when an attribute removed its
  // source information. For example, after `typedef int Count;`, the
  // parameter of `typeof(void (*)(Count))` needs its own declaration
  // and position. Clang allocates both in the original AST context.
  // Keep the separate parser for the duration of this visit only.
  struct TypeNameParser {
    // Let Clang resolve parameter names before looking up an outer
    // declaration. With `typedef int N;`, the first `N` in
    // `void (*)(N N, int a[sizeof(N)])` is the only use of the alias.
    // The second declares a parameter that the third names.
    struct OuterScope : ExternalSemaSource {
      FactVisitor &visitor;
      explicit OuterScope(FactVisitor &visitor) : visitor(visitor) {}

      bool LookupUnqualified(LookupResult &result, Scope *) override {
        if (result.getLookupKind() != Sema::LookupOrdinaryName || result.getNameLoc().isInvalid())
          return false;
        auto *decl = visitor.visible_name(result.getNameLoc());
        if (!decl || decl->getName() != result.getLookupName().getAsString())
          return false;
        result.addDecl(decl);
        return true;
      }
    };

    DiagnosticOptions options;
    llvm::IntrusiveRefCntPtr<DiagnosticsEngine> diagnostics = llvm::makeIntrusiveRefCnt<DiagnosticsEngine>(
        llvm::makeIntrusiveRefCnt<DiagnosticIDs>(), options, new IgnoringDiagConsumer());
    std::unique_ptr<Preprocessor> pp;
    ASTConsumer consumer;
    Sema sema;
    Parser parser;
    bool started = false;

    explicit TypeNameParser(FactVisitor &visitor)
        : pp(visitor.tracer.type_preprocessor(*diagnostics)), sema(*pp, visitor.ctx, consumer),
          parser(*pp, sema, false) {
      sema.addExternalSource(llvm::makeIntrusiveRefCnt<OuterScope>(visitor));
    }

    // Supply the complete operand as one input. Disable macro expansion
    // because the original compiler already expanded every token.
    TypeSourceInfo *parse(ArrayRef<Token> tokens, SourceLocation end) {
      auto input = std::make_unique<Token[]>(tokens.size() + 1);
      std::copy(tokens.begin(), tokens.end(), input.get());
      auto &stop = input[tokens.size()];
      stop.startToken();
      stop.setKind(tok::eof);
      stop.setLocation(end);
      pp->EnterTokenStream(std::move(input), tokens.size() + 1, true, false);
      if (started)
        parser.ConsumeToken();
      else {
        parser.Initialize();
        started = true;
      }
      auto parsed = parser.ParseTypeName();
      if (!parsed.isUsable() || diagnostics->hasErrorOccurred() || !parser.getCurToken().is(tok::eof))
        return nullptr;
      pp->RemoveTopOfLexerStack();
      TypeSourceInfo *info = nullptr;
      Sema::GetTypeFromParser(parsed.get(), &info);
      return info;
    }
  };

  // Keep the prototypes that Clang restored. A second attribute
  // can remove a nested type again. Its array bound can refer to
  // a parameter of the first prototype.
  struct OperandTypes : DynamicRecursiveASTVisitor {
    llvm::SmallVector<FunctionTypeLoc, 2> prototypes;
    bool variable = false;

    bool VisitTypeLoc(TypeLoc loc) override {
      if (auto function = loc.getAs<FunctionTypeLoc>())
        prototypes.push_back(function);
      return true;
    }

    bool VisitType(Type *type) override {
      variable |= type->isVariablyModifiedType();
      return true;
    }
  };

  // Retrieve the original `typeof` from the AST context. With
  // `typedef void Task(int);`, the operand in `typeof(Task)` can
  // also be an expression if a parameter is named `Task`. Prefer
  // the expression with the exact source range in that case.
  TypeSourceInfo *original_typeof(SourceLocation keyword) {
    auto *source = tracer.typeof_source(keyword);
    if (!source)
      return nullptr;
    if (auto *expr = decl_index.typeof_expression(keyword)) {
      auto *info = ctx.getTrivialTypeSourceInfo(QualType(expr, 0), keyword);
      info->getTypeLoc().castAs<TypeOfExprTypeLoc>().setParensRange(source->parens);
      return info;
    }
    // A type name can contain a declaration. Do not introduce a
    // second tag or definition into the translation unit.
    // Keep nested operators in the original token stream. For example,
    // with `typedef int N;`, the bound in
    // `typeof(void (*)(int N, typeof(int[sizeof(N)]) *p))`
    // uses the parameter. Reading the inner operand separately could
    // select the alias and give exactly the same array length.
    llvm::SmallVector<Token, 8> tokens(tracer.typeof_operand(*source));
    for (auto &token : tokens)
      if (token.isOneOf(tok::kw_struct, tok::kw_union, tok::kw_enum, tok::l_brace))
        return nullptr;
    if (!type_parser)
      type_parser = std::make_unique<TypeNameParser>(*this);
    for (auto &token : tokens) {
      if (token.is(tok::identifier)) {
        // A parameter name must outlive a parser that reports an
        // error on a later operand. Keep its identifier separate
        // from name lookup in the original compilation.
        if (!parameter_names)
          parameter_names = std::make_unique<IdentifierTable>();
        token.setIdentifierInfo(&parameter_names->get(token.getIdentifierInfo()->getName()));
      }
    }
    auto *operand = type_parser->parse(tokens, source->parens.getEnd());
    if (!operand) {
      type_parser.reset();
      return nullptr;
    }
    // Match the operand before any qualifier conversion. For example,
    // after `typedef void Task(int);`, `typeof(Task *) p` and
    // `typeof(Task) *q` both declare pointers. Only the first operand
    // contains the star.
    auto canonical = operand->getType().getCanonicalType();
    auto kind = unsigned(source->kind);
    OperandTypes parts;
    parts.TraverseTypeLoc(operand->getTypeLoc());
    // In `typeof(void (*)(int n, int (*p)[n]))`, Clang creates a
    // separate array type for each visit to the bound `n`. Only
    // for a variable bound, check C compatibility with the original
    // operands. Check the declaration's signature before using the type.
    if (!decl_index.typeof_types.contains({canonical, kind})) {
      // A function can have a fixed type even if a parameter
      // points to an array of variable length. Check the parameter
      // types even if Clang omitted their source locations.
      if (!parts.variable)
        parts.TraverseType(canonical);
      if (!parts.variable || !llvm::any_of(decl_index.typeof_types, [&](auto original) {
            return original.second == kind && ctx.typesAreCompatible(canonical, original.first);
          }))
        return nullptr;
    }
    for (auto fn : parts.prototypes)
      decl_index.index_parameters(fn);
    auto type = ctx.getTypeOfType(operand->getType(), source->kind);
    auto *info = ctx.getTrivialTypeSourceInfo(type, keyword);
    auto loc = info->getTypeLoc().castAs<TypeOfTypeLoc>();
    loc.setParensRange(source->parens);
    loc.setUnmodifiedTInfo(operand);
    return info;
  }

  // Select the written child of an attributed type for both the
  // main visit and the reuse check. With `typedef void Task(int);`,
  // `typeof(Task) stop __attribute__((noreturn));` uses `Task`. Clang
  // can put the return type `void` at the keyword. If the operand
  // cannot be identified, stop before that unwritten return type.
  std::optional<TypeLoc> attributed_child(TypeLoc loc) {
    if (!replaced_function_type(loc))
      return std::nullopt;
    auto keyword = loc.getBeginLoc();
    if (tracer.typeof_source(keyword)) {
      auto [entry, fresh] = restored_typeofs.try_emplace(keyword, nullptr);
      if (fresh)
        entry->second = original_typeof(keyword);
      if (auto *info = entry->second; info && same_function_type(loc.getType(), info->getType()))
        return info->getTypeLoc();
      if (loc.getAs<FunctionTypeLoc>())
        return TypeLoc();
    } else if (auto *alias = attributed_function_alias(loc)) {
      return ctx.getTrivialTypeSourceInfo(ctx.getTypeDeclType(alias), keyword)->getTypeLoc();
    }
    return std::nullopt;
  }

  // Restore the element's own source positions when Clang puts
  // every part of a vector element at the `typeof` keyword. With
  // `typedef float Real; typedef typeof(Real) V __attribute__((vector_size(16)));`,
  // the use of `Real` starts inside the parentheses.
  TypeLoc vector_element(VectorTypeLoc vector) {
    auto element = vector.getElementLoc();
    if (auto type = element.getAs<TypeOfTypeLoc>(); type && type.getBeginLoc() == type.getEndLoc())
      if (auto *info = original_typeof(type.getTypeofLoc());
          info && ctx.hasSameType(info->getType(), element.getType()))
        return info->getTypeLoc();
    return element;
  }

  // Find the first alias in the declared return type. The declaration
  // can name a whole function type. For example, in
  // `typedef int Count; typedef Count Getter(void); Getter read_value;`,
  // the function alias is `Getter` and the return alias is `Count`.
  // Use the declared return type so a later prototype cannot change it.
  const TypedefNameDecl *return_alias(const FunctionDecl *fn, QualType type) const {
    // A function name can supply a type without repeating its alias.
    // In `typedef int Count; Count get(void); typeof(get) other;`,
    // only the declaration of `get` uses the name `Count`. Do not
    // attribute that use to `other`.
    if (auto *info = fn->getTypeSourceInfo())
      for (auto signature = info->getType(); !signature.isNull() && !isa<FunctionType>(signature);) {
        if (isa<TypeOfExprType>(signature))
          return nullptr;
        auto inner = signature.getSingleStepDesugaredType(ctx);
        if (inner == signature)
          break;
        signature = inner;
      }
    while (!type.isNull()) {
      if (auto *alias = dyn_cast<TypedefType>(type))
        return alias->getDecl();
      if (auto *pointer = dyn_cast<PointerType>(type))
        type = pointer->getPointeeType();
      else if (auto *array = dyn_cast<ArrayType>(type))
        type = array->getElementType();
      else if (auto *function = dyn_cast<FunctionType>(type))
        type = function->getReturnType();
      else if (auto *block = dyn_cast<BlockPointerType>(type))
        type = block->getPointeeType();
      else if (auto *named = dyn_cast<TypeOfType>(type))
        // The compiler removes qualifiers from the operand of
        // `typeof_unqual`. In `typedef const int CI; typeof_unqual(CI) get(void);`,
        // the return type is `int`. Read the operand before the conversion
        // so `return_aliases` links the declaration of `get` to `CI`.
        type = named->getUnmodifiedType();
      else if (auto *atomic = dyn_cast<AtomicType>(type))
        type = atomic->getValueType();
      else if (auto *vector = dyn_cast<VectorType>(type))
        type = vector->getElementType();
      else if (auto *attr = dyn_cast<AttributedType>(type))
        type = attr->getModifiedType();
      else {
        // Check which kind of name the operand contains. For example,
        // declare `typedef int Count; Count x;` and then declare the functions
        // `typeof(x) f(void);` and `typeof(Count) g(void);`. The operand in
        // `g` names `Count`. The operand in `f` names only `x`. Only `g` has a
        // link to `Count` in `return_aliases`.
        if (isa<TypeOfExprType, AutoType, DecltypeType>(type))
          break;
        auto inner = type.getSingleStepDesugaredType(ctx);
        if (inner == type)
          break;
        type = inner;
      }
    }
    return nullptr;
  }

  // Find the first type alias of a parameter. A function pointer
  // can also name an alias in its parameter list. For example, consider
  // `typedef int Base; typedef Base Count; typedef int Other;` and
  // `void f(Count (*cb)(Other));`. Follow the pointer to the return type.
  // Stop at `Count` to keep the name in the source. The name `Other`
  // belongs to the parameter. The name `Base` belongs to the definition
  // of `Count`.
  const TypedefNameDecl *written_alias(TypeLoc loc) {
    for (; loc; loc = next_decl_type(loc))
      if (auto alias = loc.getAs<TypedefTypeLoc>())
        return alias.getTypePtr()->getDecl();
    return nullptr;
  }

  // Find the alias that a `typedef` names directly. For example, these
  // declarations use the name `Count` in two different ways.
  //
  //   `typedef int Count;`
  //   `typedef Count Size;`
  //   `typedef Count *P;`
  //
  // `Size` has the immediate base `Count` even though both names mean `int`.
  // The immediate base of `P` is a pointer. Only `Size` links directly to
  // `Count` here. The type visitor records both uses of `Count` separately.
  static const TypedefNameDecl *base_alias(const TypedefNameDecl *decl) {
    QualType base = decl->getUnderlyingType();
    // Ignore parentheses around the name being declared. For example,
    // after `typedef int Count;`, the base of `typedef Count (Size);` is
    // `Count`. Follow attributes, type tags and macro qualifiers to the
    // alias they wrap. Stop at a pointer, array or `typeof` operator
    // because each can change the type.
    while (!base.isNull()) {
      if (auto *alias = dyn_cast<TypedefType>(base))
        return alias->getDecl();
      if (auto *paren = dyn_cast<ParenType>(base))
        base = paren->getInnerType();
      else if (auto *attr = dyn_cast<AttributedType>(base))
        base = attr->getModifiedType();
      else if (auto *tag = dyn_cast<BTFTagAttributedType>(base))
        base = tag->getWrappedType();
      else if (auto *macro = dyn_cast<MacroQualifiedType>(base))
        base = macro->getUnderlyingType();
      else
        break;
    }
    return nullptr;
  }

  uint32_t alias_id(const TypedefNameDecl *decl) {
    if (auto it = aliases.find(decl); it != aliases.end())
      return it->second;
    // Include the selected alias in the key. Two commands can select
    // different names for `int` at one location. A local alias can also
    // hide a global alias with the same name.
    auto *base = base_alias(decl);
    uint32_t parent = base ? alias_id(base) : 0;
    std::string site = source_site(decl->getLocation()) + macro_position(decl->getLocation());
    // One macro invocation can declare two aliases. For example, with
    // `#define TYPES typedef int A; typedef int B;`, both declarations
    // point to `TYPES`. Keep the positions inside the expansion to
    // distinguish the declarations.
    auto &sm = ctx.getSourceManager();
    // The `##` operator creates a name in a temporary buffer. Earlier uses
    // of `##` can change the offset. For example, define
    // `#define NAME(x) Count##x`. The declarations `typedef int NAME(A);`
    // and `typedef int NAME(B);` introduce `CountA` and `CountB`. Use the
    // position of each `typedef` in the source to distinguish the declarations.
    for (auto loc : {decl->getBeginLoc(), decl->getLocation()}) {
      while (loc.isMacroID()) {
        auto spelling = sm.getSpellingLoc(loc);
        if (!sm.isWrittenInScratchSpace(spelling))
          site += "@" + source_site(spelling);
        loc = sm.getImmediateMacroCallerLoc(loc);
      }
    }
    uint32_t id = label("alias:" + site + ":" + decl->getNameAsString() + ":" +
                        std::to_string(type_id(decl->getUnderlyingType())) + ":" + std::to_string(parent));
    aliases.emplace(decl, id);
    return id;
  }

  // Record the chain of aliases that a declaration uses. A project
  // declaration can use a `typedef` from a system header. Record the
  // alias without adding a project declaration for the external name.
  uint32_t emit_alias(const TypedefNameDecl *decl) {
    auto id = alias_id(decl);
    if (emitted_aliases.insert(id).second) {
      auto *base = base_alias(decl);
      // Two names for `int` can use different declaration forms. Record the
      // form for each alias, including aliases from external headers.
      writer.row(Rel::typedef_forms, id, isa<TypeAliasDecl>(decl) ? "using" : "typedef");
      writer.row(Rel::typedefs, id, decl->getNameAsString(), emit_type(decl->getUnderlyingType()),
                 base ? emit_alias(base) : 0);
    }
    return id;
  }

  bool VisitTypedefNameDecl(TypedefNameDecl *decl) {
    if (!decl->isImplicit() && !decl->isInvalidDecl()) {
      uint32_t site = node_id(decl);
      emit_dimensions(site, decl->getTypeSourceInfo());
      emit_type_site(site, decl, type_scope(decl));
      writer.row(Rel::typedef_decls, site, emit_alias(decl));
      remember_decl_type(decl, decl->getTypeSourceInfo());
      emit_location(site, decl);
      emit_declaration_macros(site, decl);
    }
    return true;
  }

  // Save the written type when the declaration gets an ID. For example,
  // in `int f(int (*cb)(long));`, `cb` has a row in `param_decls`.
  // The parameter of type `long` has no such row. Keep its type with
  // `cb` so a query can find every part of the callback type.
  void remember_decl_type(const Decl *decl, const TypeSourceInfo *info) {
    if (!ctx.getLangOpts().CPlusPlus && info && (!decl->isImplicit() || written_implicit_field(decl)))
      declaration_types[decl] = info->getTypeLoc().getUnqualifiedLoc();
  }

  // Give the resolved type and its written parts the same argument
  // position. In `type_tag_for_datatype(k, int *)`, the identifier
  // `k` comes first. The pointer and `int` belong to argument `1`.
  std::pair<TypeSourceInfo *, unsigned> attribute_type(const Attr *attr) const {
    if (auto *alignment = dyn_cast<AlignedAttr>(attr); alignment && !alignment->isAlignmentExpr())
      return {alignment->getAlignmentType(), 0};
    if (!ctx.getLangOpts().CPlusPlus) {
      if (auto *tag = dyn_cast<TypeTagForDatatypeAttr>(attr))
        return {tag->getMatchingCTypeLoc(), 1};
      if (auto *preferred = dyn_cast<PreferredTypeAttr>(attr))
        return {preferred->getTypeLoc(), 0};
    }
    return {};
  }

  // Keep the type in an attribute separate from the declared type.
  // In `_Alignas(double) int x;`, only `int` gives the type of `x`.
  bool TraverseAttr(Attr *attr) {
    llvm::SaveAndRestore path(type_path, TypePath{});
    llvm::SaveAndRestore operand(type_operand, TypeOperand{});
    if (!ctx.getLangOpts().CPlusPlus) {
      auto [type, position] = attribute_type(attr);
      // In `_Alignas(int) extern int x; extern int x;`, Clang copies
      // the alignment to the second declaration. Skip an inherited
      // copy when `emit_attributes` skips it. This keeps the alignment
      // when the first declaration is outside the project.
      auto found = node_ids.find(attr);
      if ((type || isa<AlignedAttr>(attr)) && attr->isInherited() && found == node_ids.end())
        return true;
      // Use the same attribute ID as `attribute_arg_types`. Two
      // alignment attributes on one variable can name different aliases.
      if (type && found != node_ids.end()) {
        type_path.attribute = found->second;
        type_path.argument = position;
      }
    }
    return RecursiveASTVisitor::TraverseAttr(attr);
  }

  // Link each written type to the expression that uses the type.
  // For example, define two aliases with `typedef int Count, Other;`
  // and a macro with `#define SUM(x, y) ((Count)x + (Other)y)`.
  // In `SUM(1, 2)`, both casts have the same location and produce
  // an `int`. Keep a separate link to each alias so a query can tell
  // which cast uses `Count`.
  bool TraverseTypeLoc(TypeLoc loc, bool traverse_qualifier = true) {
    llvm::SaveAndRestore chain(written_root, type_chain_root(written_root, loc));
    llvm::SaveAndRestore path(type_path);
    auto previous = type_operand;
    if (type_operand.expr && !type_operand.root && loc) {
      unsigned position = 0;
      written_types(type_operand.expr, [&](const TypeSourceInfo *info) {
        if (info && info->getTypeLoc() == loc) {
          // Clang visits `Count` when the source says `const Count`.
          // Use the same form here so the visit can identify the
          // whole type, including the qualifier.
          type_operand.root = loc.getUnqualifiedLoc();
          type_operand.position = position;
        }
        ++position;
      });
    }
    bool ok;
    if (auto child = attributed_child(loc)) {
      // Clang can put the return type at the alias token. In
      // `typedef int T; typedef T Fn(void); Fn f __attribute__((noreturn));`,
      // the declaration of `f` spells `Fn` but never spells `T`. Keep
      // the attributed type and visit the alias as its only child.
      ok = VisitTypeLoc(loc) && (!*child || TraverseTypeLoc(*child));
    } else {
      ok = RecursiveASTVisitor::TraverseTypeLoc(loc, traverse_qualifier);
    }
    type_operand = previous;
    return ok;
  }

  // Visit the destination type of a vector conversion. For example,
  // define `typedef int I4 __attribute__((vector_size(16)));` and
  // `typedef float F4 __attribute__((vector_size(16)));`. For a vector
  // `F4 v;`, the call `__builtin_convertvector(v, I4)` converts each
  // element to an integer. The child expression identifies `v`.
  // Visit the type separately so queries can find the use of `I4`.
  bool TraverseConvertVectorExpr(ConvertVectorExpr *expr) {
    auto *info = expr->getTypeSourceInfo();
    return RecursiveASTVisitor::TraverseConvertVectorExpr(expr) && (!info || TraverseTypeLoc(info->getTypeLoc()));
  }

  // Include the written type specifier when Clang starts the range
  // at its operand. With `#define A _Atomic` and `A(int) *p;`, both
  // the pointer and the atomic type start at `A`. The operand `int`
  // keeps its own range. The qualifier in `_Atomic int` has no parentheses.
  // In `int * A p;`, the qualifier follows the pointer. Include both
  // the keyword and the operand even when Clang omits the end position.
  SourceRange type_range(TypeLoc loc) const {
    auto range = loc.getSourceRange();
    if (ctx.getLangOpts().CPlusPlus)
      return range;
    auto &sm = ctx.getSourceManager();
    auto include = [&](SourceLocation token) {
      if (token.isInvalid())
        return;
      if (range.getBegin().isInvalid() || sm.isBeforeInTranslationUnit(token, range.getBegin()))
        range.setBegin(token);
      if (range.getEnd().isInvalid() || sm.isBeforeInTranslationUnit(range.getEnd(), token))
        range.setEnd(token);
    };
    // With `typedef void Task(int);`, Clang can put the pointer
    // in `typeof(Task) *p __attribute__((noreturn));` at the keyword.
    // The individual components retain their token positions. In
    // `int **const p;`, each pointer has its own star. In `Task *(p);`,
    // the pointer and the parentheses both include the star.
    // In `Task *const (p);`, Clang puts the qualifier between
    // the `ParenTypeLoc` and the pointer. Skip the qualifier to
    // find the pointer that supplies the star.
    // Use only the components of this declarator so a preceding
    // declarator cannot supply the star.
    TypeLoc component = loc.getUnqualifiedLoc();
    while (auto paren = component.getAs<ParenTypeLoc>())
      component = paren.getInnerLoc().getUnqualifiedLoc();
    if (replaced_function_type(component)) {
      if (auto *source = tracer.typeof_source(range.getBegin()))
        include(source->parens.getEnd());
      // Include every dimension. In `Task *jobs[2][4];`, the outer
      // array ends at the second closing bracket. The pointer to
      // `Task` ends at the star and has no array bound.
      for (auto part = component; part; part = part.getNextTypeLoc()) {
        if (auto pointer = part.getAs<PointerTypeLoc>())
          include(pointer.getStarLoc());
        else if (auto block = part.getAs<BlockPointerTypeLoc>())
          include(block.getCaretLoc());
        else if (auto array = part.getAs<ArrayTypeLoc>())
          include(array.getRBracketLoc());
      }
    }
    for (auto t = loc; t; t = t.getNextTypeLoc())
      if (auto atomic = t.getAs<AtomicTypeLoc>()) {
        include(atomic.getKWLoc());
        include(atomic.getRParenLoc());
        auto value = atomic.getValueLoc().getSourceRange();
        include(value.getBegin());
        include(value.getEnd());
      }
    return range;
  }

  // Identify a C type occurrence by its immediate owner and position.
  // Clang can reuse the address of a temporary `TypeLoc`, so `node_id`
  // cannot identify the occurrence. In `typeof(sizeof(int)) f(void), g(void);`,
  // the two declarations share one `sizeof`. Visit the operand with both
  // functions so `type_uses` gives both owners for the same use of `int`.
  // Two casts in one macro have separate IDs even if their ranges match.
  uint32_t type_use_id(bool declaration_root) {
    if (ctx.getLangOpts().CPlusPlus)
      return writer.fresh_id();
    uint32_t owner = type_path.parent;
    unsigned position = type_path.position;
    if (declaration_root) {
      owner = type_path.declaration;
      position = 0;
    } else if (!owner && type_operand.root) {
      owner = node_id(type_operand.expr);
      position = type_operand.position;
    } else if (!owner && type_path.attribute) {
      owner = type_path.attribute;
      position = type_path.argument;
    }
    if (!owner)
      return writer.fresh_id();
    auto &id = type_use_ids[{owner, position}];
    if (!id)
      id = writer.fresh_id();
    return id;
  }

  // Record each occurrence of a type in the source. Two declarations
  // can use the same type at different positions.
  bool VisitTypeLoc(TypeLoc tl) {
    // Record the type first so a query can join `type_uses` to `types`.
    QualType qt = tl.getType();
    emit_type(qt);

    uint32_t tid = type_id(qt);
    if (!tid || tl.getBeginLoc().isInvalid())
      return true;

    bool root = declaration_types.lookup(type_owner) == tl;
    if (root)
      type_path.declaration = node_id(type_owner);
    uint32_t mention_id = type_use_id(root);
    auto range = type_range(tl);
    tracer.emit_location(mention_id, range);
    type_macro_dependencies(tl, range, type_owner, written_root, [&](uint32_t use, const char *kind) {
      writer.row(Rel::macro_dependencies, mention_id, use, kind);
    });
    writer.row(Rel::type_uses, mention_id, tid, enc_func());
    if (!ctx.getLangOpts().CPlusPlus) {
      // In `int f(long n);`, the function type has two children,
      // `int` and `long`. The latter starts the declared type of `n`.
      // For a callback without parameter declarations in `param_decls`,
      // keep the same declaration ID through the entire parameter list.
      if (type_path.declaration)
        writer.row(Rel::decl_type_uses, type_path.declaration, mention_id, root);
      if (type_path.attribute)
        writer.row(Rel::attribute_type_uses, type_path.attribute, type_path.argument, mention_id, !type_path.parent);
      if (type_path.parent)
        writer.row(Rel::type_use_child, type_path.parent, mention_id, type_path.position);
      type_path.parent = mention_id;
      type_path.position = 0;
      if (auto function = tl.getAs<FunctionTypeLoc>())
        type_path.params = function.getParams();
    }
    if (tl == inferred_variable.placeholder)
      writer.row(Rel::var_decl_autos, inferred_variable.declaration, mention_id);
    if (type_operand.root)
      writer.row(Rel::expr_type_uses, node_id(type_operand.expr), type_operand.position, mention_id,
                 tl == type_operand.root);

    // A prototype or `sizeof` expression can contain a complete type
    // definition outside the declaration list. Visit the fields and
    // nested tags of the definition. A reference to an existing type
    // must not cause a second visit to the definition.
    if (auto tag = tl.getAs<TagTypeLoc>(); tag && tag.getTypePtr()->isTagOwned())
      if (decl_index.declarations.insert(tag.getDecl()).second)
        TraverseDecl(tag.getDecl());

    if (auto type = tl.getAs<TypedefTypeLoc>())
      writer.row(Rel::typedef_uses, mention_id, emit_alias(type.getTypePtr()->getDecl()));

    // Clang visits the resolved vector element without its location.
    // In `typedef float Real; typedef Real V __attribute__((vector_size(16)));`,
    // visit the written element too so `Real` has its own type and position.
    if (auto vector = tl.getAs<VectorTypeLoc>(); vector && !ctx.getLangOpts().CPlusPlus)
      return TraverseTypeLoc(vector_element(vector));

    // Keep the operand of `typeof` at each use. For example, after
    // `int x, y;`, `typeof(x)` and `typeof(y)` both give `int`. The operand
    // tells a query which variable the author used.
    if (auto type = tl.getAs<TypeOfExprTypeLoc>()) {
      if (auto *operand = type.getUnderlyingExpr()) {
        // Keep a `_Generic` expression inside `typeof`. `IgnoreParens` would also
        // select a branch of `_Generic` and lose the selection expression.
        while (auto *paren = dyn_cast<ParenExpr>(operand))
          operand = paren->getSubExpr();
        writer.row(Rel::typeof_exprs, mention_id, node_id(operand),
                   type.getTypePtr()->getKind() == TypeOfKind::Unqualified);
      }
    } else if (auto type = tl.getAs<TypeOfTypeLoc>()) {
      if (uint32_t operand = emit_type(type.getUnmodifiedType()))
        writer.row(Rel::typeof_types, mention_id, operand, type.getTypePtr()->getKind() == TypeOfKind::Unqualified);
    }

    return true;
  }

  bool VisitAttributedStmt(AttributedStmt *as) {
    uint32_t id = node_id(as);
    // Link statement attributes to the statement ID. Examples include
    // `[[fallthrough]]`, `[[likely]]` and GNU `__attribute__((...))`.
    for (const Attr *a : as->getAttrs())
      emit_attr(id, a);

    return true;
  }

  // Identify the macro that supplies the operation. For example, with
  // `#define INC(x) ((x) + 1)`, the first token of `INC(1) + INC(2)` comes
  // from `INC`. The caller wrote the middle plus sign. The outer addition
  // has no row in `macro_generated_by`.
  uint32_t generating_macro(const Stmt *stmt) const {
    // An implicit conversion has no operator in the source. With
    // `#define ADD(a, b) a + b` and `#define ONE 1`, consider the initializer
    // in `long n = ADD(ONE, 2);`. The first token comes from `ONE`. The
    // conversion to `long` applies to the sum. Use `ADD` as its source.
    if (auto *cast = dyn_cast<ImplicitCastExpr>(stmt))
      return generating_macro(cast->getSubExpr());
    if (auto *constant = dyn_cast<ConstantExpr>(stmt))
      return generating_macro(constant->getSubExpr());
    if (auto *member = dyn_cast<MemberExpr>(stmt); member && member->getOperatorLoc().isValid())
      return tracer.expansion_id(member->getOperatorLoc());
    // A macro can supply a call and receive the function name as an
    // argument. For example, if `CALL(f)` expands to `f()`, the closing
    // parenthesis identifies `CALL` as the source of the call.
    if (auto *call = dyn_cast<CallExpr>(stmt))
      return tracer.expansion_id(call->getRParenLoc());
    if (auto *subscript = dyn_cast<ArraySubscriptExpr>(stmt))
      return tracer.expansion_id(subscript->getRBracketLoc());
    if (auto *conditional = dyn_cast<AbstractConditionalOperator>(stmt))
      return tracer.expansion_id(conditional->getQuestionLoc());
    auto *expr = dyn_cast<Expr>(stmt);
    return tracer.expansion_id(expr ? expr->getExprLoc() : stmt->getBeginLoc());
  }

  // Find the part of a macro argument that contains the expression.
  // A macro can combine two arguments to make a new expression.
  // In that case, the caller did not write the expression in either argument.
  //
  // For example, use the following macro in a function with
  // parameters `int x` and `int y`.
  //
  //   `#define ADD(a, b) a + b`
  //   `int total = ADD(x, y);`
  //
  // Clang sees `x + y`. The caller wrote `x` and `y`, but the macro supplied
  // the plus sign. Each variable has a source range in its own argument.
  // For the sum, `argument_spelling` returns an invalid range.
  SourceRange argument_spelling(SourceRange range) const {
    auto &sm = ctx.getSourceManager();

    // The first and last tokens can come from different macros.
    // The two loops trace each token back to the same macro argument.
    //
    //   `#define NAME check`
    //   `#define LOG(n, ...) sink(n, ##__VA_ARGS__)`
    //   `LOG(n, NAME(n));`
    //
    // With `##`, Clang can substitute the arguments of `LOG` before Clang
    // expands `NAME`. The function name `check` comes from `NAME`. The closing
    // parenthesis of `check(n)` comes from the second argument of `LOG`.
    // Trace `check` back to `NAME` to find the full range of `NAME(n)`.
    for (auto begin = range.getBegin(); begin.isMacroID();) {
      SourceLocation first;
      if (sm.isMacroArgExpansion(begin, &first)) {
        for (auto end = range.getEnd(); end.isMacroID();) {
          SourceLocation last;
          // A macro can use one parameter twice, as in `#define TWICE(x) x + x`.
          // The two uses of `x` have different locations in the definition.
          // Compare the locations to exclude the sum from the range of `x`.
          if (sm.isMacroArgExpansion(end, &last) && first == last)
            return {sm.getImmediateSpellingLoc(begin), sm.getImmediateSpellingLoc(end)};

          // Clang tests the position immediately after the last token.
          // The end of the source range points to the start of that token.
          auto length = Lexer::MeasureTokenLength(sm.getSpellingLoc(end), sm, ctx.getLangOpts());
          if (!length || !sm.isAtEndOfImmediateMacroExpansion(end.getLocWithOffset(length), &end))
            break;
        }
      }
      if (!sm.isAtStartOfImmediateMacroExpansion(begin, &begin))
        break;
    }
    return {};
  }

  // Record the position of an expression or a field name inside a macro argument.
  // A query can then distinguish two calls in the same argument.
  //
  // For example, declare `int f(int); void sink(int);` and use `CHECK`
  // inside a function with parameters `int x` and `int y`.
  //
  //   `#define CHECK(test) sink(test)`
  //   `CHECK(f(x) || f(y));`
  //
  // For both calls to `f`, `locations` gives the full range of `CHECK`.
  // For each call, `emit_macro_arg_location` writes a row to `macro_arg_locations`.
  // One row points to `f(x)`. The other points to `f(y)`. A query can now
  // highlight each call separately.
  void emit_macro_arg_location(uint32_t id, SourceRange source) {
    auto &sm = ctx.getSourceManager();
    auto range = argument_spelling(source);
    if (range.isInvalid())
      return;

    // A macro can pass its argument to another macro. For example,
    // use `#define FORWARD(x) CHECK(x)` and `#define CHECK(test) sink(test)`.
    // In `FORWARD(1)`, continue past `CHECK` to find the argument `1` that
    // the caller supplied to `FORWARD`.
    for (auto next = argument_spelling(range); next.isValid(); next = argument_spelling(range))
      range = next;

    // A macro name can represent a complete expansion. With `#define LIMIT 20`
    // and `#define CHECK(test) sink(test)`, the caller wrote `n == LIMIT` in
    // `CHECK(n == LIMIT)`. The literal `20` gets the range of `LIMIT`. Clang
    // cannot give a separate range for part of that expansion.
    auto &lang = ctx.getLangOpts();
    auto written = Lexer::makeFileCharRange(CharSourceRange::getTokenRange(range), sm, lang);

    // In the `CHECK` example, the macro definition supplies the call to `sink`.
    // Clang can give `sink` the full range of `CHECK`. Do not record a row
    // for `sink` in `macro_arg_locations`. The argument contains no call to `sink`.
    auto invocation = sm.getExpansionLoc(source.getBegin());
    if (written.isInvalid() || !sm.isWrittenInSameFile(invocation, written.getBegin()) ||
        sm.getFileOffset(written.getBegin()) <= sm.getFileOffset(invocation))
      return;
    ::emit_location(writer, sm, lang, id, written, Rel::macro_arg_locations);
  }

  // Keep the node ID with each expansion so calls at one file
  // location can have different sets of dependencies.
  void emit_macro_dependencies(uint32_t node, SourceRange range, SourceRange skip = {}, SourceLocation delimiter = {},
                               bool statement_or_decl = false) {
    tracer.macro_dependencies(
        range, skip, [&](uint32_t use, const char *kind) { writer.row(Rel::macro_dependencies, node, use, kind); },
        delimiter, statement_or_decl);
  }

  // Keep the entire written type while visiting its components.
  // With `#define T int` and `#define U short`, the returned pointer
  // in `sizeof(void (*(*)(T))(U))` uses only `U`. The outer function
  // identifies the parameter list to exclude. Each parameter type
  // starts a separate chain because it is not a return type.
  static TypeLoc type_chain_root(TypeLoc root, TypeLoc part) {
    for (auto type = root; type; type = type.getNextTypeLoc())
      if (type == part)
        return root;
    return part;
  }

  // Check that the component belongs to the declared type before
  // using the name or common specifiers of the declaration.
  // With `#define C _Complex`, both pointers in `C long *a, *b;`
  // use the modifiers before the first star. In `C long f(void);`,
  // the first declarator starts at `f`. Check the declaration's type
  // chain to keep its modifiers out of types in the initializer.
  static TypeLoc declaration_type_root(const Decl *owner, TypeLoc part) {
    if (auto *info = DeclarationIndex::declaration_type(owner))
      for (auto type = info->getTypeLoc(); type; type = type.getNextTypeLoc())
        if (type == part)
          return info->getTypeLoc();
    return {};
  }

  // Match each group of parentheses and each explicit attribute
  // to the function that follows it. Keep the whole chain so that
  // the attribute facts and the type dependencies use the same owner.
  static PPTracer::FunctionTokens function_components(TypeLoc root, TypeLoc component) {
    PPTracer::FunctionTokens functions;
    PPTracer::FunctionComponent fn;
    bool included = false;
    for (auto part = root; part; part = part.getNextTypeLoc()) {
      included |= part == component;
      if (auto paren = part.getAs<ParenTypeLoc>())
        if (auto group = paren.getLocalSourceRange(); group.isValid())
          fn.groups.push_back(group);
      // Clang can give a calling convention its own position before
      // the function type. In `__attribute__((ms_abi)) void f(void);`
      // on x86-64 Linux, the attribute belongs to the function even when its
      // range starts at `void`. Keep the position for the next function.
      if (auto attr = part.getAs<AttributedTypeLoc>();
          attr && (attr.getType()->isFunctionType() || attr.getTypePtr()->isCallingConv())) {
        if (auto *written = attr.getAttr();
            written && !written->isImplicit() && !written->isInherited() && written->getLocation().isValid())
          fn.attributes.push_back(written->getLocation());
        // A typedef can hide the function parentheses. With
        // `typedef void (*FP)(void);`, Clang can give
        // `FP cb __attribute__((ms_abi));` an attributed pointer and
        // a use of `FP` alone. Keep the convention on the pointer.
        // The unmodified typedef still has its original type.
        if (!fn.type || (included && !fn.included)) {
          // A typedef can also name an array or a block pointer.
          // With `typedef void (*Table[2])(void);`, the convention
          // in `Table t __attribute__((ms_abi));` on x86-64 Linux
          // applies to the function reached through each element.
          auto *type = attr.getType()->getBaseElementTypeUnsafe();
          while (type->isPointerType() || type->isBlockPointerType())
            type = type->getPointeeType()->getBaseElementTypeUnsafe();
          fn.type = type->getAs<FunctionType>();
          fn.included = included;
        }
      }
      auto function = part.getAs<FunctionTypeLoc>();
      if (!function)
        continue;
      // In `__attribute__((noreturn)) void (*factory(int))(void);`,
      // only `factory` has the attribute. When checking the returned
      // pointer, skip attributes of functions outside the pointer type.
      fn.location = function;
      // On x86-64 Linux, `void (__attribute__((ms_abi)) *p)(void);`
      // has the Microsoft calling convention on the pointer and the
      // attributed function. The inner function still has the default
      // convention. Keep the first type inside the requested component.
      if (!fn.type || !fn.included)
        fn.type = function.getTypePtr();
      fn.included = included;
      if (auto *proto = dyn_cast<FunctionProtoType>(function.getTypePtr()))
        fn.effects = PPTracer::function_effects(proto);
      functions.push_back(std::move(fn));
      fn = {};
    }
    if (fn.type && !fn.attributes.empty())
      functions.push_back(std::move(fn));
    return functions;
  }

  // Match attributes to the function types inside `component`. Check
  // the complete declarator for parameter lists and exclude each name
  // token from the parameter type and the enclosing function type. With
  // `#define N n`, the first `N` in `void f(int N, int a[N]);` names
  // a parameter. The second `N` supplies the bound and contributes
  // to the array type and the function type.
  void function_tokens(TypeLoc root, TypeLoc component, const Decl *decl, PPTracer::TypeTokens &tokens) const {
    auto &sm = ctx.getSourceManager();
    auto functions = function_components(root, component);
    bool attributes = false;
    for (const auto &fn : functions) {
      auto function = fn.location;
      attributes |= !fn.attributes.empty() || !fn.effects.empty() || fn.type->getExtInfo() != FunctionType::ExtInfo();
      if (!function)
        continue;
      auto list = function.getParensRange();
      if (list.isValid()) {
        tokens.parameter_lists.push_back(list.getBegin());
        // A returned function type can span the parameters of the
        // function that returns it. With `#define T int` and
        // `#define U short`, the signature in `void (*factory(T))(U);`
        // uses both macros. Only `U` contributes to the returned
        // pointer. Exclude only distinct parentheses. A single
        // typedef token can stand for both parentheses in Clang.
        if (!fn.included && list.getBegin() != list.getEnd())
          tokens.excluded.push_back(list);
      }
      if (fn.included && !fn.attributes.empty() && function.getSourceRange().isValid())
        tokens.parts.push_back(function.getSourceRange());
      for (auto *param : function.getParams()) {
        if (!param)
          continue;
        if (param->getIdentifier() && param->getLocation().isMacroID())
          tokens.names.push_back(param->getLocation());
        if (auto *info = param->getTypeSourceInfo()) {
          auto type = info->getTypeLoc();
          // An old-style definition gives the parameter type after
          // the list of names. In `void f(cb) void (*cb)(void); {}`,
          // the type of `cb` has its own spelling outside `f(cb)`.
          bool in_list = fn.included && list.isValid() && param->getBeginLoc().isValid() &&
                         sm.isPointWithin(param->getBeginLoc(), list.getBegin(), list.getEnd());
          function_tokens(type, in_list ? type : TypeLoc(), param, tokens);
        }
      }
    }
    if (!attributes)
      return;
    // Stop at the last list on this declarator. With
    // `#define NR __attribute__((noreturn))`, the suffix in
    // `void f(void (*cb)(void) NR);` follows the range of `cb`.
    // Include the suffix in the callback type and in the signature
    // of `f`. Keep attributes in initializers and function bodies out.
    // With `#define NR __attribute__((noreturn))`, Clang can start
    // the type in `sizeof(NR _Atomic(int) *(*)(int))` at the inner
    // `int`. Use the written start at `_Atomic` to find `NR`.
    auto range = decl ? root.getSourceRange() : type_range(root);
    auto begin = decl ? tracer.declaration_begin(decl->getBeginLoc()) : tracer.type_operand_begin(range.getBegin());
    tracer.function_attributes(tokens, functions, {begin, decl_index.declarator_end(decl, range.getEnd())},
                               decl_index.earlier_declarators.lookup(decl));
  }

  // Match a leading qualifier to a component of the recorded type.
  // Clang gives `QualifiedTypeLoc` no token positions. With `#define Q const`
  // and `#define R restrict`, the pointer in `Q int *R p;` has type
  // `const int *` in `type_uses`. Include `Q` on that pointer. The
  // separate `int` has no qualifier. Only the declaration includes `R`.
  template <typename Record>
  void type_macro_dependencies(TypeLoc loc, SourceRange range, const Decl *owner, TypeLoc written_root,
                               Record record) const {
    if (ctx.getLangOpts().CPlusPlus || range.isInvalid())
      return;
    // With `typedef void (*Table[2])(void);` and
    // `#define ABI __attribute__((ms_abi))`, Clang can start the
    // attributed type in `sizeof(ABI Table)` at `Table` and end
    // it at `ABI`. Keep the first token when the end precedes it.
    // The attribute list supplies the other part of the type.
    // Clang can also reverse the endpoints of a built-in type.
    // With `#define U unsigned`, the range in `U int n;` can start
    // at `int` and end at `U`. The scalar index recovers both tokens.
    if (ctx.getSourceManager().isBeforeInTranslationUnit(range.getEnd(), range.getBegin()))
      range.setEnd(range.getBegin());
    PPTracer::TypeTokens tokens;
    // A returned pointer can span both parameter lists. In
    // `int (*factory(int n))(int m);`, neither `n` nor `m` supplies
    // the pointer type. Exclude the first list and the name `m`.
    auto root = declaration_type_root(owner, loc);
    function_tokens(root ? root : written_root, loc, root ? owner : nullptr, tokens);
    for (auto part = loc; part; part = part.getNextTypeLoc()) {
      if (auto placeholder = part.getAs<AutoTypeLoc>())
        tokens.placeholder = placeholder.getNameLoc();
      if (auto bit = part.getAs<BitIntTypeLoc>())
        tokens.scalar = bit.getNameLoc();
      if (auto builtin = part.getAs<BuiltinTypeLoc>(); builtin && tokens.scalar.isInvalid()) {
        tokens.scalar = builtin.getBuiltinLoc();
        tokens.builtin = part == loc;
      }
      auto vector = part.getAs<VectorTypeLoc>();
      auto complex = part.getAs<ComplexTypeLoc>();
      if (vector || complex) {
        tokens.scalar = vector ? vector.getNameLoc() : complex.getNameLoc();
        // A trailing attribute can put the start of the vector at
        // the opening parenthesis. With `#define U unsigned`, use the
        // position of `int` in `U int (a) __attribute__((vector_size(16)));`
        // to recover the modifier from `U`.
        if (vector)
          if (auto start = vector.getElementLoc().getBeginLoc(); start.isValid())
            tokens.scalar = start;
        if (tokens.scalar.isInvalid()) {
          if (root)
            tokens.first_declarator = decl_index.declarators.lookup(owner->getBeginLoc()).getBegin();
          tokens.scalar = tokens.first_declarator.isValid() ? tokens.first_declarator : range.getBegin();
        }
        if (vector) {
          tokens.vector = tokens.scalar;
          if (root)
            tokens.declarator = tracer.declarator_name(owner->getBeginLoc(), owner->getLocation());
        }
      }
      auto qualifiers = part.getType().getLocalCVRQualifiers();
      // Use the written start for both types. In `const _Atomic(int) *p;`,
      // Clang can start the component at `int`. The qualifier before
      // `_Atomic` belongs to the pointer's target type.
      if (part != loc && qualifiers && !part.getUnqualifiedLoc().getAs<PointerTypeLoc>() &&
          !part.getUnqualifiedLoc().getAs<BlockPointerTypeLoc>()) {
        auto start = type_range(part).getBegin();
        if (start == range.getBegin() || (start.isInvalid() && (part.getUnqualifiedLoc().getAs<ComplexTypeLoc>() ||
                                                                part.getUnqualifiedLoc().getAs<VectorTypeLoc>())))
          tokens.leading_cvr |= qualifiers;
      }
    }
    if (root) {
      if (auto *named = dyn_cast<NamedDecl>(owner); named && named->getIdentifier() && named->getLocation().isMacroID())
        tokens.names.push_back(named->getLocation());
      if (auto *fn = dyn_cast<FunctionDecl>(owner);
          fn && !fn->hasWrittenPrototype() && fn->getNumParams() && fn->doesThisDeclarationHaveABody())
        if (auto signature = root.getAsAdjusted<FunctionTypeLoc>())
          tracer.old_parameter_names(signature.getParensRange(), tokens);
      // Clang stores `mode` on a declaration, but the selected
      // machine mode changes the type itself.
      if (auto *mode = owner->getAttr<ModeAttr>(); mode && !mode->isInherited())
        tokens.mode = mode->getRange().getBegin();
    }
    tracer.type_parts(tokens, range);
    // An alignment attribute can split a type. With `#define SIZE 16`,
    // the attribute and declaration in `int _Alignas(SIZE) *p;` use
    // `SIZE`. Exclude the complete attribute from the pointer. A type
    // inside the alignment operand still needs its own dependencies.
    SourceRange skip;
    if (owner) {
      skip = decl_index.earlier_declarators.lookup(owner);
      auto &sm = ctx.getSourceManager();
      for (auto *attr : owner->attrs()) {
        if (attr->isImplicit() || attr->isInherited() || attr->getRange().isInvalid() ||
            isa<TypeAttr, ModeAttr>(attr) || tracer.function_item(tokens, attr->getLocation()))
          continue;
        auto group = tracer.attribute_range(attr->getRange());
        auto contains = [&](SourceRange part) {
          return sm.isPointWithin(group.getBegin(), part.getBegin(), part.getEnd()) &&
                 sm.isPointWithin(group.getEnd(), part.getBegin(), part.getEnd());
        };
        if (contains(range) || llvm::any_of(tokens.parts, contains))
          tokens.excluded.push_back(group);
      }
    }
    tracer.exclude_attribute_lists(tokens, range);
    tracer.macro_dependencies(range, skip, record, {}, false, {}, &tokens);
  }

  // Check for an empty annotation before the declaration delimiter.
  // A function definition ends at its body. With `#define TRACE()`,
  // the invocation in `void f(void) {} TRACE();` follows the definition.
  // An embedded forward declaration ends at the tag name. With
  // `#define UNUSED __attribute__((unused))`, the attribute in
  // `extern struct S UNUSED x;` applies only to `x`. A tag definition
  // can have its own attribute after the closing brace.
  static bool needs_delimiter(const Decl *decl) {
    if (auto *tag = dyn_cast<TagDecl>(decl))
      return tag->isThisDeclarationADefinition() || standalone_tag(tag);
    auto *fn = dyn_cast<FunctionDecl>(decl);
    return !fn || !fn->doesThisDeclarationHaveABody();
  }

  // Find the statement that owns the final semicolon. With `#define TRACE()`,
  // both statements in `if (x) return 1 TRACE();` include the invocation.
  // In `if (x) {} TRACE();`, the closing brace ends the `if`. A `do`
  // statement still needs a semicolon after its `while` condition.
  SourceLocation statement_delimiter(const Stmt *stmt, SourceRange &range) const {
    if (isa<Expr, OMPExecutableDirective>(stmt))
      return {};
    while (stmt) {
      if (auto *branch = dyn_cast<IfStmt>(stmt))
        stmt = branch->getElse() ? branch->getElse() : branch->getThen();
      else if (auto *loop = dyn_cast<ForStmt>(stmt))
        stmt = loop->getBody();
      else if (auto *loop = dyn_cast<WhileStmt>(stmt))
        stmt = loop->getBody();
      else if (auto *selection = dyn_cast<SwitchStmt>(stmt))
        stmt = selection->getBody();
      else if (auto *label = dyn_cast<SwitchCase>(stmt))
        stmt = label->getSubStmt();
      else if (auto *label = dyn_cast<LabelStmt>(stmt))
        stmt = label->getSubStmt();
      else if (auto *attr = dyn_cast<AttributedStmt>(stmt))
        stmt = attr->getSubStmt();
      else if (auto *directive = dyn_cast<OMPExecutableDirective>(stmt)) {
        // Clang can end the parent statement at an OpenMP directive.
        // Include the body in the parent's dependencies. The directive
        // keeps its own range so that clause macros stay separate.
        if (!directive->hasAssociatedStmt())
          return {};
        stmt = directive->getRawStmt();
        if (!stmt || stmt->getEndLoc().isInvalid())
          return {};
        range.setEnd(stmt->getEndLoc());
      } else if (isa<CompoundStmt, DeclStmt, NullStmt>(stmt))
        return {};
      else
        return tracer.following_delimiter(stmt->getEndLoc());
    }
    return {};
  }

  // Include directive attributes in both the statement facts and the
  // declaration reuse key. Clang makes a loop hint implicit, so the
  // attributed statement is the only node that can record its source.
  template <typename Record> void statement_dependencies(const Stmt *stmt, Record record) const {
    llvm::SmallVector<SourceRange, 2> hints;
    if (auto *attributed = dyn_cast<AttributedStmt>(stmt))
      for (auto *attr : attributed->getAttrs())
        if (attr->getRange().isValid() && tracer.in_pragma(attr->getRange().getBegin()))
          hints.push_back(attr->getRange());
    auto range = stmt->getSourceRange();
    auto delimiter = statement_delimiter(stmt, range);
    tracer.macro_dependencies(range, {}, record, delimiter, !isa<Expr>(stmt), hints);
  }

  // Find the delimiter after the last attribute so an empty annotation
  // stays with its own declaration in both visits.
  SourceLocation declaration_delimiter(const Decl *decl, SourceRange range) const {
    return needs_delimiter(decl) ? tracer.following_delimiter(range.getEnd(), isa<EnumConstantDecl>(decl))
                                 : SourceLocation();
  }

  // Use the declaration ID. Two prototypes of one function can
  // contain different macros even when the function type agrees.
  void emit_declaration_macros(uint32_t site, const Decl *decl) {
    if (!ctx.getLangOpts().CPlusPlus) {
      auto range = decl_index.declaration_range(decl);
      emit_macro_dependencies(site, range, decl_index.earlier_declarators.lookup(decl),
                              declaration_delimiter(decl, range), true);
    }
  }

  // Pass each macro use ID to `record` so the caller can link the macro
  // to the expression in `expr_macro_tokens`. Include type tokens as well
  // as the first and last tokens. With `#define T int`, neither `sizeof(T)`
  // nor `(T)x` has a child expression for `T`.
  template <typename Record> void macro_tokens(const Expr *expr, Record record) const {
    auto add = [&](SourceLocation loc) {
      if (auto use = tracer.expansion_id(loc))
        record(use);
      tracer.generated_inputs(loc, record);
    };
    add(expr->getBeginLoc());
    add(expr->getEndLoc());
    // Find the macros that supplied the middle of a string literal.
    // With `#define TEXT(x) #x`, the three parts of `"[" TEXT(N) "]"`
    // form `"[N]"`. Neither end of the literal identifies `TEXT`.
    if (auto *literal = dyn_cast<StringLiteral>(expr))
      for (unsigned i = 1; i + 1 < literal->getNumConcatenated(); ++i)
        add(literal->getStrTokenLoc(i));
    // Check the operator between the operands too. For example,
    // `#define JOIN(a, b) a##b` makes `1 JOIN(<, <) 2` a shift.
    // Only the operator `<<` comes from the macro.
    if (auto *binary = dyn_cast<BinaryOperator>(expr))
      add(binary->getOperatorLoc());
    else if (auto *conditional = dyn_cast<AbstractConditionalOperator>(expr)) {
      add(conditional->getQuestionLoc());
      add(conditional->getColonLoc());
    } else if (auto *member = dyn_cast<MemberExpr>(expr))
      add(member->getOperatorLoc());
    else if (auto *call = dyn_cast<CXXOperatorCallExpr>(expr))
      add(call->getOperatorLoc());
    else if (auto *member = dyn_cast<CXXDependentScopeMemberExpr>(expr))
      add(member->getOperatorLoc());
    else if (auto *member = dyn_cast<UnresolvedMemberExpr>(expr))
      add(member->getOperatorLoc());
    else if (auto *rewrite = dyn_cast<CXXRewrittenBinaryOperator>(expr))
      add(rewrite->getOperatorLoc());
    else if (auto *destructor = dyn_cast<CXXPseudoDestructorExpr>(expr))
      add(destructor->getOperatorLoc());
    // A cast can contain an entire statement expression. Scan only the
    // type between the parentheses. Use `expr_child` to find the value.
    auto type = [&](const TypeSourceInfo *info) {
      if (info)
        tracer.type_operand_macros(info->getTypeLoc().getSourceRange(), record);
    };
    if (auto *cast = dyn_cast<CStyleCastExpr>(expr))
      tracer.type_operand_macros({cast->getLParenLoc(), cast->getRParenLoc()}, record);
    else if (auto *op = dyn_cast<UnaryExprOrTypeTraitExpr>(expr)) {
      if (op->isArgumentType())
        tracer.type_operand_macros(op->getSourceRange(), record);
    } else if (auto *trait = dyn_cast<TypeTraitExpr>(expr))
      tracer.type_operand_macros(trait->getSourceRange(), record);
    else
      written_types(expr, type);
  }

  // Visit the written types in order. `TraverseTypeLoc` uses each callback
  // position for `expr_type_uses`. For `_Generic`, visit a controlling type
  // first if present. Then visit each alternative in source order, even
  // when the compiler selected another alternative. A `default` alternative
  // has no type but still takes a position.
  template <typename Visit> static void written_types(const Expr *expr, Visit type) {
    if (auto *op = dyn_cast<UnaryExprOrTypeTraitExpr>(expr)) {
      if (op->isArgumentType())
        type(op->getArgumentTypeInfo());
    } else if (auto *trait = dyn_cast<TypeTraitExpr>(expr)) {
      for (auto *info : trait->getArgs())
        type(info);
    } else if (auto *other = dyn_cast<ExplicitCastExpr>(expr))
      type(other->getTypeInfoAsWritten());
    else if (auto *literal = dyn_cast<CompoundLiteralExpr>(expr))
      type(literal->getTypeSourceInfo());
    else if (auto *offset = dyn_cast<OffsetOfExpr>(expr))
      type(offset->getTypeSourceInfo());
    else if (auto *arg = dyn_cast<VAArgExpr>(expr))
      type(arg->getWrittenTypeInfo());
    else if (auto *vector = dyn_cast<ConvertVectorExpr>(expr))
      type(vector->getTypeSourceInfo());
    else if (auto *selection = dyn_cast<GenericSelectionExpr>(expr)) {
      if (!selection->isExprPredicate())
        type(selection->getControllingType());
      for (auto *info : selection->getAssocTypeSourceInfos())
        type(info);
    }
  }

  bool VisitGenericSelectionExpr(GenericSelectionExpr *expr) {
    // Keep the conversion that selects the type in `_Generic`. For example,
    // if `a` is an array of `int`, `_Generic(a, int *: 1, default: 2)` selects `1`.
    // The conversion to `int *` lets a query trace the selection back to `a`.
    auto *control = expr->isExprPredicate() ? expr->getControllingExpr() : nullptr;
    auto type = control ? control->getType() : expr->getControllingType()->getType();
    auto id = node_id(expr);
    auto chosen = expr->isResultDependent() ? 0 : node_id(expr->getResultExpr());
    writer.row(Rel::generic_selections, id, control ? node_id(control) : 0, emit_type(type), chosen);

    // Keep the source order even if `default` comes before a typed alternative.
    // The `default` alternative has no type, so `emit_type` gives an ID of `0`.
    unsigned index = 0;
    for (auto arm : expr->associations())
      writer.row(Rel::generic_associations, id, index++, emit_type(arm.getType()), node_id(arm.getAssociationExpr()),
                 arm.isSelected() ? 1 : 0);
    return true;
  }

  bool VisitUnaryExprOrTypeTraitExpr(UnaryExprOrTypeTraitExpr *expr) {
    const char *op;
    switch (expr->getKind()) {
    case UETT_SizeOf:
      op = "sizeof";
      break;
    case UETT_AlignOf:
      op = "alignof";
      break;
    case UETT_PreferredAlignOf:
      op = "__alignof";
      break;
    default:
      return true;
    }

    // Record which type `sizeof` measures. After `int x[4];`, both
    // `sizeof(int)` and `sizeof x` have result type `size_t`. An ordinary
    // expression can convert `x` to a pointer. For `sizeof x`,
    // `type_trait_operands` keeps the whole array type `int[4]`.
    auto operand = expr->isArgumentType() ? 0 : node_id(expr->getArgumentExpr());
    writer.row(Rel::type_trait_operands, node_id(expr), op, emit_type(expr->getTypeOfArgument()), operand);
    return true;
  }

  bool VisitStmt(Stmt *s) {
    auto node = node_id(s);
    statement_dependencies(
        s, [&](uint32_t use, const char *kind) { writer.row(Rel::macro_dependencies, node, use, kind); });
    if (auto use = generating_macro(s))
      writer.row(Rel::macro_generated_by, node_id(s), use);
    // Record the macro name at the start of the node in `macro_generated`.
    // For example, with `#define INC(x) ((x) + 1)`, `INC` supplies the first
    // token of `INC(1) + INC(2)`. The caller supplies the outer plus sign.
    // That addition has a `macro_generated` row and no `macro_generated_by` row.
    if (s->getBeginLoc().isMacroID()) {
      llvm::StringRef mname = Lexer::getImmediateMacroName(s->getBeginLoc(), ctx.getSourceManager(), ctx.getLangOpts());
      if (!mname.empty())
        writer.row(Rel::macro_generated, node_id(s), mname.str());
    }

    // In Clang, `Expr` inherits from `Stmt`. Check for an expression first
    // so each node goes into either `exprs` or `stmts`.
    Expr *expr = dyn_cast<Expr>(s);
    if (!expr) {
      // Use the same ID for the statement kind and the source range.
      uint32_t stmt_id = node_id(s);
      writer.row(Rel::stmts, stmt_id, stmt_kind(s), enc_func());
      emit_location(stmt_id, s);

      // Give each part of a control statement a role. For example, a query
      // can use `cond`, `then` and `else` to find the parts of an `if` statement
      // without depending on their positions.
      emit_stmt_roles(s, stmt_id, enc_func());

      // Link a jump to its target. A `break` exits the nearest loop or
      // `switch`. A `continue` targets the nearest loop. A direct `goto`
      // targets the `LabelStmt` itself. A computed jump such as `goto *p;`
      // has no fixed label and gives no `jump` row.
      emit_jumpinfo(s, stmt_id, enc_func());

      // Link the statement to each child. A child can be a statement or
      // an expression, such as the condition of an `if` statement. Use the
      // child ID for the location and, for expressions, the available text.
      //
      // Count every child position that Clang supplies. In `for (;;) {}`,
      // Clang reserves positions for the initializer, condition variable,
      // condition and increment. All four are empty. The body has index
      // `4` in `stmt_child`. A bare `return;` has no children. Use `stmt_role`
      // to find the body without depending on the index.
      uint32_t index = 0;
      for (Stmt *child : s->children()) {
        if (child)
          writer.row(Rel::stmt_child, stmt_id, node_id(child), index, enc_func());
        index++;
      }
      if (auto *ds = dyn_cast<DeclStmt>(s))
        emit_decl_type_children(ds, stmt_id, index);

      return true;
    }

    // Record the expression kind, type and links to child expressions.
    // A query can follow the links to inspect each operand.
    const char *kind;
    if (auto *bo = dyn_cast<BinaryOperator>(expr))
      kind = binop_kind(bo);
    else if (auto *uo = dyn_cast<UnaryOperator>(expr))
      kind = unop_kind(uo->getOpcode());
    else
      kind = expr->getStmtClassName();

    uint32_t expr_id = node_id(expr);
    // A cast can include an implicit conversion. For example, in `(double)x`,
    // Clang can add a conversion to read `x`. Mark the read as implicit.
    // Record the cast to `double` as an explicit operation.
    // A `"Constant"` node wraps an expression that Clang checks as a
    // constant. A `"Reuse"` node reuses a value without another evaluation.
    // A `"Value"` node initializes an object without a written value.
    if (isa<ImplicitCastExpr>(expr))
      writer.row(Rel::generated_nodes, expr_id, "Conversion");
    else if (isa<ConstantExpr>(expr))
      writer.row(Rel::generated_nodes, expr_id, "Constant");
    else if (isa<OpaqueValueExpr>(expr))
      writer.row(Rel::generated_nodes, expr_id, "Reuse");
    else if (isa<ImplicitValueInitExpr>(expr))
      writer.row(Rel::generated_nodes, expr_id, "Value");
    else if (auto *literal = dyn_cast<CompoundLiteralExpr>(expr); literal && literal->getLParenLoc().isInvalid()) {
      // A transparent `union` lets a caller pass a member value directly.
      // Clang can insert a compound literal for that argument.
      // For example, use the following declarations.
      //
      //   `typedef union { int *p; void *q; } U __attribute__((transparent_union));`
      //   `void take(U);`
      //
      // For `int *p;`, a call to `take(p)` can supply `(U){p}`. Check for the
      // opening parenthesis in the source to distinguish a literal written
      // by the caller from the one Clang supplied.
      writer.row(Rel::generated_nodes, expr_id, "Literal");
      if (auto *list = dyn_cast<InitListExpr>(literal->getInitializer()))
        writer.row(Rel::generated_nodes, node_id(list), "Initializer");
    }
    // In `return __func__;`, the source contains an identifier. Clang
    // supplies the string for the function name.
    if (auto *predefined = dyn_cast<PredefinedExpr>(expr))
      if (auto *value = predefined->getFunctionName()) {
        writer.row(Rel::generated_nodes, node_id(value), "Literal");
        // Two uses of `__func__` in one body refer to the same array.
        // Assign an array ID to each combination of body and identifier
        // name. In the C++ function `int f(int n) { return n; }`, adding a
        // use of `__func__` gives `"f"`. A use of `__PRETTY_FUNCTION__` can
        // include the parameter type. Keep those two arrays separate.
        if (name_scope.body) {
          if (auto *fn = dyn_cast<FunctionDecl>(name_scope.body))
            emit_function(name_scope.function, fn);
          auto name = predefined->getIdentKindName().str();
          auto array = label("predefined:" + std::to_string(node_id(name_scope.body)) + ":" + name);
          writer.row(Rel::predefined_names, expr_id, array, name, emit_type(expr->getType()), name_scope.function);
        }
      }
    // Check the expressions in type operands too. For example, the normal
    // child list can omit `n` in `sizeof(int[n])` or `(int (*)[n])p`.
    written_types(expr, [&](const TypeSourceInfo *info) {
      if (info)
        type_operands(expr_id, info->getTypeLoc());
    });
    macro_tokens(expr, [&](uint32_t use) { writer.row(Rel::expr_macro_tokens, expr_id, use); });
    auto expr_type = type_id(expr->getType());
    emit_type(expr->getType());
    writer.row(Rel::exprs, expr_id, kind, enc_func());
    writer.row(Rel::expr_types, expr_id, expr_type, value_cat(expr), enc_func());
    emit_location(expr_id, expr);
    emit_macro_arg_location(expr_id, expr->getSourceRange());
    emit_expr_text(expr_id, expr);
    emit_const_value(expr_id, expr);

    // A GNU conditional can omit the middle operand. For example,
    // after `int next(void);`, `next() ?: 7` calls `next` only once. The
    // test and the true branch use the same result. Link the placeholder
    // to the result, including any promotions. A second child link
    // would suggest a second evaluation.
    if (auto *conditional = dyn_cast<BinaryConditionalOperator>(expr))
      writer.row(Rel::expr_reuse, node_id(conditional->getOpaqueValue()), node_id(conditional->getCommon()));

    // A GNU statement expression contains a block. For example, in
    // `sizeof(({ int x = n; x; }))`, the child of `({ ... })` is a `CompoundStmt`.
    // The loop below accepts only expressions. Link the block separately
    // so a query can follow `stmt_child` through the declaration to `n`.
    // The query can then see that `sizeof` does not read the value of `n`.
    if (auto *stmt_expr = dyn_cast<StmtExpr>(expr)) {
      auto *block = stmt_expr->getSubStmt();
      writer.row(Rel::expr_child, expr_id, node_id(block), 0, enc_func());
      // The last statement supplies the value of a GNU statement
      // expression. In `({ label: x + 1; })`, follow the label to
      // `x + 1`. A final empty statement in `({ x + 1; ; })` makes
      // the block result `void`, so the addition supplies no value.
      if (!stmt_expr->getType()->isVoidType())
        if (auto *last = dyn_cast_or_null<ValueStmt>(block->body_back()))
          if (auto *value = last->getExprStmt())
            writer.row(Rel::stmt_expr_values, expr_id, node_id(value));
      return true;
    }

    // Link each expression to its operands in the order that Clang supplies.
    uint32_t index = 0;
    for (Stmt *ch : expr->children()) {
      Expr *child = dyn_cast_or_null<Expr>(ch);
      if (child) {
        // Use the ID of the initializer list in the source. For example, in
        // `(struct S){.x = 1}`, `expr_child` must lead to the same list that
        // `field_inits` uses for `x`.
        if (isa<CompoundLiteralExpr>(expr))
          child = written_initializer(child, expr->getType());
        uint32_t child_id = node_id(child);
        writer.row(Rel::expr_child, expr_id, child_id, index, enc_func());
        emit_location(child_id, child);
        emit_expr_text(child_id, child);
      }
      index++;
    }

    return true;
  }

  // Give a block literal a function ID so that queries can find its
  // parameters, calls and return values. The expression that creates
  // the block still belongs to the enclosing function.
  bool VisitBlockExpr(BlockExpr *expr) {
    auto *block = expr->getBlockDecl();
    uint32_t id = node_id(block);
    writer.row(Rel::block_literals, node_id(expr), id, enc_func());
    remember_decl_type(block, block->getSignatureAsWritten());
    writer.row(Rel::functions, id, "", "Block", block->isVariadic() ? 1 : 0);
    writer.row(Rel::func_ret, id, emit_type(expr->getFunctionType()->getReturnType()));
    emit_location(id, expr);
    unsigned index = 0;
    for (auto *param : block->parameters())
      writer.row(Rel::func_params, usr_id(param), emit_type(param->getType()), id, index++);
    return true;
  }

  bool VisitReturnStmt(ReturnStmt *rs) {
    Expr *ret = rs->getRetValue();
    if (!ret)
      return true;
    uint32_t func_id = enc_func();
    if (!func_id)
      return true;

    ret = ret->IgnoreImpCasts();
    uint32_t ret_id = emit_location_by_node_id(ret);
    emit_expr_text(ret_id, ret);
    writer.row(Rel::returns, ret_id, func_id);

    return true;
  }

  bool VisitCallExpr(CallExpr *ce) {
    // Use the enclosing function as the caller. Use `0` outside a function
    // or when Clang cannot supply a Unified Symbol Resolution (USR) string
    // to identify the caller.
    uint32_t caller_id = enc_func();
    FunctionDecl *callee = ce->getDirectCallee();
    uint32_t callee_id = 0;
    if (callee) {
      callee_id = usr_id(callee);
      if (!callee_id) {
        llvm::errs() << "relic: no USR for function " << callee->getNameAsString() << "\n";
        return true;
      }
    }

    // Keep the text and location of each call. If Clang knows the target,
    // link the call to the function ID.
    uint32_t call_id = emit_location_by_node_id(ce);
    emit_expr_text(call_id, ce);
    if (callee) {
      writer.row(Rel::calls, call_id, caller_id, callee_id, call_kind(ce));
      emit_function(callee_id, callee);
    } else {
      // Clang can report a call without a direct target. For example, a
      // function pointer can select the function at run time. Set the target
      // ID in `calls` to `0`. Keep the pointer expression in `indirect_calls` for
      // a later query. A virtual call can still have a direct declaration
      // even when dispatch uses a table at run time.
      writer.row(Rel::calls, call_id, caller_id, 0, "Indirect");
      writer.row(Rel::indirect_calls, call_id, node_id(ce->getCallee()->IgnoreImpCasts()), enc_func());
    }

    // Record the arguments of direct and indirect calls. Start at index `0`.
    for (unsigned i = 0; i < ce->getNumArgs(); i++) {
      Expr *arg = ce->getArg(i)->IgnoreImpCasts();
      uint32_t arg_id = emit_location_by_node_id(arg);
      emit_expr_text(arg_id, arg);
      writer.row(Rel::call_args, call_id, i, arg_id, enc_func());
    }

    return true;
  }

  bool VisitDeclRefExpr(DeclRefExpr *dre) {
    // Use the declaration to identify an `enum` constant. For example,
    // in `enum E { V = 1, ALIAS = V };`, both names have value `1`. Link a use
    // of `ALIAS` to `ALIAS`. Do not count the use as a variable read.
    if (auto *constant = dyn_cast<EnumConstantDecl>(dre->getDecl())) {
      emit_enum_reference(dre, constant);
      return true;
    }

    // Use `decl_refs_func(ref_id, func_id, _)` to link a reference to the
    // function ID from `usr_id`. Taking the address of a function also
    // creates a reference.
    FunctionDecl *fd = dyn_cast<FunctionDecl>(dre->getDecl());
    if (fd) {
      uint32_t func_id = usr_id(fd);
      if (!func_id) {
        llvm::errs() << "relic: no USR for function " << fd->getNameAsString() << "\n";
        return true;
      }

      uint32_t ref_id = emit_location_by_node_id(dre);
      emit_expr_text(ref_id, dre);
      uint32_t enclosing_func = enc_func();
      writer.row(Rel::decl_refs_func, ref_id, func_id, enclosing_func);
      emit_function(func_id, fd);
      return true;
    }

    // Use `decl_refs_var(ref_id, var_id, _)` to link a reference to the
    // variable ID from `usr_id`.
    VarDecl *vrd = dyn_cast<VarDecl>(dre->getDecl());
    if (!vrd)
      return true;
    ValueDecl *vd = dre->getDecl();
    uint32_t var_id = usr_id(vd);
    if (!var_id) {
      llvm::errs() << "relic: no USR for decl " << vd->getNameAsString() << "\n";
      return true;
    }

    uint32_t enclosing_func = enc_func();
    uint32_t expr_id = emit_location_by_node_id(dre);
    emit_expr_text(expr_id, dre);
    writer.row(Rel::decl_refs_var, expr_id, var_id, enclosing_func);

    // A callback has no function declaration to supply parameter
    // names. In `void (*cb)(int n, int a[n]);`, only `n` has a
    // reference. Give that reference a target in `variables` and
    // keep the type of each parameter on the declaration of `cb`.
    if (callback_parameter(vrd)) {
      auto tid = emit_type(vrd->getType());
      emit_written_type(var_id, vrd->getType());
      writer.row(Rel::variables, var_id, vrd->getNameAsString(), var_kind(vrd), tid, enclosing_func);
      emit_location(var_id, vrd);
      return true;
    }

    // Keep the variable name and type even if the only declaration is in
    // a header outside the project. A query needs the same information
    // about a variable reference as about a direct call target.
    if (!in_project(vrd->getLocation(), ctx.getSourceManager())) {
      uint32_t tid = type_id(vrd->getType());
      emit_type(vrd->getType());
      emit_written_type(var_id, vrd->getType());
      writer.row(Rel::variables, var_id, vrd->getNameAsString(), var_kind(vrd), tid, 0);
    }

    return true;
  }

  // Record the field name so a query can highlight `value` in `p->value`.
  // Keep the full expression in `locations`. The two ranges share the
  // expression ID, even when the field declaration is in a system header.
  void emit_field_access(uint32_t id, const MemberExpr *access, const FieldDecl *field) {
    auto loc = access->getMemberLoc();
    if (!field->getIdentifier() || loc.isInvalid())
      return;

    emit_name_location(id, loc, Rel::field_accesses, field->getNameAsString());
    // With `#define P p` and `#define FIELD v`, both macros affect
    // `P->FIELD`. Only `FIELD` supplies the name. Follow the name token
    // even when an outer expansion gives both macros the same range.
    tracer.macro_dependencies(loc, {}, [&](uint32_t use, llvm::StringRef kind) {
      if (kind != "Invocation")
        writer.row(Rel::field_macro_tokens, id, use);
    });
  }

  // Locate the name within a declaration. For example, in `int x, y;`, the range
  // of the second declaration starts at `int`. Its name starts at `y`.
  // An unnamed parameter or an anonymous tag has no identifier and
  // therefore no row in `decl_names`.
  void emit_decl_name(uint32_t site, const NamedDecl *decl) {
    if (!decl->getDeclName() || decl->isImplicit() || decl->getLocation().isInvalid())
      return;
    // A lambda has no written name for its generated call operator.
    // Omit that method from `decl_names`.
    if (auto *method = dyn_cast<CXXMethodDecl>(decl); method && method->getParent()->isLambda())
      return;
    // A C++ function name can contain several tokens. For example,
    // highlight both `~` and `S` in the destructor declaration `~S();`.
    SourceRange range(decl->getLocation());
    if (auto *fn = dyn_cast<FunctionDecl>(decl))
      range = fn->getNameInfo().getSourceRange();
    emit_name_location(site, range, Rel::decl_names, decl->getNameAsString());
  }

  // Link a field or enumerator to the location of its name in each
  // compilation. For example, compile `struct S { int PICK(x, x); };`
  // with `#define PICK(a, b) a` and then with `#define PICK(a, b) b`.
  // Both commands declare the same field. Give each declaration a
  // separate ID so a query can select the correct column for `x`.
  void emit_member_name(uint32_t member, const NamedDecl *decl) {
    auto *field = dyn_cast<FieldDecl>(decl);
    // In `struct S { unsigned : 0; };`, the bit-field has a written
    // type but no name. Give the type a declaration ID in C.
    if (!written_implicit_field(decl) &&
        (decl->isImplicit() || decl->getLocation().isInvalid() ||
         (!decl->getIdentifier() && (!field || !field->isBitField() || ctx.getLangOpts().CPlusPlus))))
      return;
    auto site = node_id(decl);
    writer.row(Rel::member_decls, site, member);
    if (field)
      remember_decl_type(field, field->getTypeSourceInfo());
    emit_location(site, decl);
    emit_declaration_macros(site, decl);
    if (decl->getIdentifier())
      emit_name_location(site, decl->getLocation(), Rel::decl_names, decl->getNameAsString());
  }

  // Find the name in the source, including names passed to a macro.
  // For example, `#define READ(p, f) ((p)->f)` takes the name from its
  // second argument. In `READ(p, value)`, follow each substitution
  // back to `value`.
  SourceLocation name_position(SourceLocation loc) const {
    auto &sm = ctx.getSourceManager();
    while (sm.isMacroArgExpansion(loc))
      loc = sm.getImmediateSpellingLoc(loc);
    return loc;
  }

  // Record where the author wrote a name in a declaration or field
  // access. A macro can supply the name. Use the invocation range
  // when the caller did not write the name.
  void emit_name_location(uint32_t id, SourceRange source, Rel relation, const std::string &name) {
    auto &sm = ctx.getSourceManager();
    // A macro can assemble a name from separate arguments. For example,
    // with `#define DTOR(name, mark) mark name`, the declaration
    // `struct S { DTOR(S, ~)(); };` names the destructor `~S`. The tokens
    // occur in reverse order in the call. Use the whole invocation
    // unless one argument supplies the complete name.
    for (auto part = argument_spelling(source); part.isValid(); part = argument_spelling(source))
      source = part;
    auto loc = source.getBegin();
    auto end = source.getEnd();
    // If the definition supplies the name, the caller has no separate
    // field token. For example, `#define GET(p) ((p)->value)` supplies
    // `value` in `GET(p)`. Mark the range as a macro invocation.
    auto &lang = ctx.getLangOpts();
    auto range = CharSourceRange::getTokenRange(loc, end);
    bool from_macro = loc.isMacroID() || end.isMacroID();
    if (from_macro) {
      auto written = Lexer::makeFileCharRange(range, sm, lang);
      range = written.isValid() ? written : sm.getExpansionRange(range);
    }
    ::emit_location(writer, sm, lang, id, range, relation, name, from_macro);
  }

  bool VisitMemberExpr(MemberExpr *me) {
    ValueDecl *vd = me->getMemberDecl();
    // A member access can pass through an unnamed `union`. For example,
    // after `struct W { union { int n; }; } *w;`, the expression `w->n`
    // names `n` directly. Mark only the access to the unnamed field
    // as implicit.
    if (auto *field = dyn_cast<FieldDecl>(vd); field && field->isImplicit() && !field->getIdentifier())
      writer.row(Rel::generated_nodes, node_id(me), "Member");
    // C++ permits two ways to refer to the same `enum` constant. For example,
    // a class can contain an unnamed `enum`.
    //
    //   `struct S { enum { value = 5 }; };`
    //   `S s;`
    //
    // Both `S::value` and `s.value` refer to `value`. `VisitDeclRefExpr` handles
    // `S::value`. `VisitMemberExpr` records `s.value` so a query finds both uses.
    if (auto *constant = dyn_cast<EnumConstantDecl>(vd))
      emit_enum_reference(me, constant);
    uint32_t vd_id = usr_id(vd);
    if (!vd_id) {
      llvm::errs() << "relic: no USR for member " << vd->getNameAsString() << "\n";
      return true;
    }

    // Keep the member access as well as the reference to the `enum` constant.
    uint32_t expr_id = emit_location_by_node_id(me);
    emit_expr_text(expr_id, me);
    writer.row(Rel::member_refs, expr_id, vd_id, enc_func());
    if (auto *field = dyn_cast<FieldDecl>(vd))
      emit_field_access(expr_id, me, field);
    return true;
  }

  // Record the steps that select a field for an offset calculation.
  // For example, use the macro `offsetof` from `<stddef.h>` with
  // `struct Row { int id; }; struct S { struct Row rows[4]; };`.
  // For an index `int i;`, the path in `offsetof(struct S, rows[i].id)`
  // names `rows` and `id` without reading their values. Keep `i` as a
  // child expression. The field `id` has position `1` in `offset_fields`
  // and position `2` in `offset_steps`, which also counts the index.
  bool VisitOffsetOfExpr(OffsetOfExpr *expr) {
    unsigned position = 0;
    unsigned step = 0;
    for (unsigned i = 0; i < expr->getNumComponents(); ++i) {
      const auto &part = expr->getComponent(i);
      if (part.getKind() == OffsetOfNode::Array) {
        auto *index = expr->getIndexExpr(part.getArrayExprIndex());
        writer.row(Rel::offset_steps, node_id(expr), step++, "Index", node_id(index));
        continue;
      }
      // A template can refer to a field before Clang knows its declaration.
      // Reserve a step in `offset_steps` for the unresolved name. Only
      // resolved fields count toward the position in `offset_fields`.
      if (part.getKind() == OffsetOfNode::Identifier) {
        ++step;
        continue;
      }
      // Clang can insert an unnamed `struct` or `union` before its member.
      // Only the name in the source takes a position in the field path.
      if (part.getKind() != OffsetOfNode::Field || !part.getField()->getDeclName())
        continue;
      auto field = usr_id(part.getField());
      if (field && part.getEndLoc().isValid()) {
        auto site = node_id(&part);
        // The macro `offsetof` takes the field path as its second argument.
        // In `offsetof(struct S, rows[i].id)`, keep the full invocation in
        // `locations`. Give each name its own range so that a query can
        // highlight `id` without highlighting `rows`.
        SourceRange name(part.getEndLoc());
        tracer.emit_location(site, name);
        emit_macro_arg_location(site, name);
        emit_macro_dependencies(site, name);
        writer.row(Rel::offset_fields, node_id(expr), position, field, site);
        writer.row(Rel::offset_steps, node_id(expr), step, "Field", site);
      }
      ++position;
      ++step;
    }
    return true;
  }

  bool VisitArraySubscriptExpr(ArraySubscriptExpr *ase) {
    // Find the variable that supplies the base of a subscript. For
    // `int *p; int i;`, the cast in `((char *)p)[i]` changes the size of
    // each step. Keep the cast in `expr_child` and use `p` as the base.
    // Follow only conversions between arrays or pointers. An integer
    // address does not identify an array variable. For
    // `struct S { int items[3]; } s;`, `s.items[i]` has no `subscript_refs`
    // row because the base is a member access.
    Expr *array = ase->getBase()->IgnoreParenImpCasts();
    while (auto *cast = dyn_cast<ExplicitCastExpr>(array)) {
      auto source = cast->getSubExpr()->getType();
      auto target = cast->getType();
      if ((!source->isPointerType() && !source->isArrayType()) || (!target->isPointerType() && !target->isArrayType()))
        return true;
      array = cast->getSubExpr()->IgnoreParenImpCasts();
    }
    auto *base = dyn_cast<DeclRefExpr>(array);
    if (!base || isa<FunctionDecl, EnumConstantDecl>(base->getDecl()))
      return true;
    uint32_t array_id = usr_id(base->getDecl());
    if (!array_id) {
      llvm::errs() << "relic: no USR for array " << base->getDecl()->getNameAsString() << "\n";
      return true;
    }

    // Use `const_values(index_id, value, _)` to find a constant index.
    // For a direct variable reference, join `index_id` to `exprs` and
    // `decl_refs_var`. Other indexes can require a walk through `expr_child`.
    uint32_t index_id = node_id(ase->getIdx()->IgnoreImpCasts());
    // Link the complete subscript expression to the base and index.
    uint32_t ase_id = emit_location_by_node_id(ase);
    emit_expr_text(ase_id, ase);
    writer.row(Rel::subscript_refs, ase_id, array_id, index_id, enc_func());
    return true;
  }

  // Link a read to the operation that needs the value. For `int *p;`,
  // the conversion in `(*p)++` reads `p` to find the object. Record
  // `"Load"` for that conversion. The increment reads the old value
  // of `*p` before writing the new value. Record `"Update"` for that read.
  void emit_value_read(Expr *operation, Expr *object, const char *kind) {
    // Remove only the parentheses around the object. For example,
    // in `int x = 0, v = 1; int n = _Generic(x, int: v);` inside a function,
    // the selection and the selected variable have different IDs.
    // Keep the selection as the object that the conversion reads.
    while (auto *paren = dyn_cast<ParenExpr>(object))
      object = paren->getSubExpr();
    writer.row(Rel::value_reads, node_id(operation), node_id(object), kind, enc_func());
  }

  // A compound assignment can calculate the result in a wider type.
  // For example, in `unsigned char x = 1; x += 2;`, the addition uses
  // `int`. The assignment converts the sum back to `unsigned char`.
  // Keep the calculation types so a query can find that conversion.
  bool VisitCompoundAssignOperator(CompoundAssignOperator *op) {
    auto left = emit_type(op->getComputationLHSType());
    auto result = emit_type(op->getComputationResultType());
    if (left && result)
      writer.row(Rel::compound_types, node_id(op), left, result);
    return true;
  }

  bool VisitBinaryOperator(BinaryOperator *bo) {
    // A compound assignment reads and changes the target. For example,
    // keep the operator in `modifies` for `g += x` and `g |= x`.
    if (bo->isCompoundAssignmentOp()) {
      emit_value_read(bo, bo->getLHS(), "Update");
      Expr *lhs = bo->getLHS()->IgnoreParenImpCasts();
      Expr *rhs = bo->getRHS()->IgnoreParenImpCasts();
      uint32_t lhs_id = emit_location_by_node_id(lhs);
      uint32_t rhs_id = emit_location_by_node_id(rhs);
      emit_expr_text(lhs_id, lhs);
      emit_expr_text(rhs_id, rhs);
      writer.row(Rel::modifies, lhs_id, rhs_id, bo->getOpcodeStr().str(), enc_func());
      return true;
    }

    // Other binary operations, such as `a && b`, do not assign a value.
    if (bo->getOpcode() != BO_Assign)
      return true;

    // Link the target and value of a plain assignment in `assigns`.
    // Ignore parentheses so `(g) = x` and `g = x` have the same kind of target.
    Expr *lhs = bo->getLHS()->IgnoreParenImpCasts();
    Expr *rhs = bo->getRHS()->IgnoreParenImpCasts();
    uint32_t lhs_id = emit_location_by_node_id(lhs);
    uint32_t rhs_id = emit_location_by_node_id(rhs);
    emit_expr_text(lhs_id, lhs);
    emit_expr_text(rhs_id, rhs);
    writer.row(Rel::assigns, lhs_id, rhs_id, enc_func());
    return true;
  }

  bool VisitUnaryOperator(UnaryOperator *uo) {
    // Only `++` and `--` change the operand here. `VisitStmt` still records
    // other unary expressions such as `*p`, `&x` and `!b` in `exprs`.
    if (!uo->isIncrementDecrementOp())
      return true;

    emit_value_read(uo, uo->getSubExpr(), "Update");
    Expr *operand = uo->getSubExpr()->IgnoreParenImpCasts(); // Keep the object that the operator changes.
    uint32_t operand_id = emit_location_by_node_id(operand);
    emit_expr_text(operand_id, operand);
    const char *kind = uo->isIncrementOp() ? "inc" : "dec";
    writer.row(Rel::modifies, operand_id, 0, kind, enc_func());
    return true;
  }

  // Record a C-style cast and its operand so a query can separate a
  // written conversion from a load. In `(char)big` with `long big;`,
  // the `is_implicit` column of `casts` gives `0` for the written cast
  // and `1` for the read of `big`.
  bool VisitCStyleCastExpr(CStyleCastExpr *cast) {
    uint32_t cast_id = node_id(cast);
    uint32_t operand = node_id(cast->getSubExpr());
    auto kind = cast->getCastKindName();
    writer.row(Rel::casts, cast_id, kind, operand, 0);
    emit_written_type(cast_id, cast->getTypeAsWritten());
    return true;
  }

  // Record implicit conversions for `casts` so a query can find operations
  // that have no written operator. For example, after `int i = 1;` inside
  // a function, `long n = i;` converts `i` to `long`. With `void f(int *);`
  // and `int arr[2];`, `f(arr)` converts the array `arr` to a pointer.
  bool VisitImplicitCastExpr(ImplicitCastExpr *cast) {
    if (cast->getCastKind() == CK_LValueToRValue)
      emit_value_read(cast, cast->getSubExpr(), "Load");
    writer.row(Rel::casts, node_id(cast), cast->getCastKindName(), node_id(cast->getSubExpr()), 1);
    return true;
  }

  // Link each initializer to the field or element that receives the value.
  // For example, `int arr[3] = {5, 6, 7};` uses positions. After
  // `struct S { int x, y; };`, the declaration `struct S s = {.x = 1, .y = 2};`
  // selects the fields by name.
  bool VisitInitListExpr(InitListExpr *ile) {
    // Use the list in the source. In `{.a = 1, .a = 2}`, the second value
    // replaces the first, but a query must still find both entries.
    if (auto *written = ile->getSyntacticForm())
      ile = written;
    QualType type = ile->getType();
    if (type.isNull() || type->isDependentType() ||
        (!type->isRecordType() && !type->isArrayType() && !type->isVectorType()))
      return true;

    // Check the element type before assigning a string to an array.
    // In `char s[] = {"abc"};`, the string initializes the entire array.
    // In `char *s[] = {"abc"};`, the string supplies one pointer element.
    if (type->isArrayType() && ile->isStringLiteralInit())
      return true;

    // A list can continue in an inner `struct` and then return to the outer
    // `struct`. For example, consider the two fields of `obj` and the field `tail`.
    //
    //   `struct Pair { int a, b; };`
    //   `struct Outer { struct Pair obj; int tail; } s = { .obj.a = 1, 2, 3 };`
    //
    // The first comma advances to `obj.b`. The second advances to `tail`.
    // Keep the enclosing lists so `2` goes to `obj.b` and `3` goes to `tail`.
    std::vector<InitCursor> lists;
    lists.emplace_back(node_id(ile), type, ctx);
    for (Expr *entry : ile->inits()) {
      if (!entry || isa<ImplicitValueInitExpr>(entry))
        continue;
      if (auto *de = dyn_cast<DesignatedInitExpr>(entry)) {
        // Return to the outermost list for each new field selection.
        // For example, `.tail` selects the field of the outer `struct` even
        // if the preceding initializer supplied a field of `obj`.
        lists.erase(lists.begin() + 1, lists.end());
        uint32_t shared_value = 0;
        emit_designators(lists, de, 0, shared_value, true);
        continue;
      }

      // Assign values without a field name or index in order. For
      // `struct S { int x, y; };`, `struct S s = {1, 2};` sets `x` then `y`.
      // In `int arr[3] = {5, 6};` the values go to elements `0` and `1`.
      // One `#embed` expression can supply several consecutive values.
      auto *embed = dyn_cast<EmbedExpr>(entry->IgnoreImpCasts());
      size_t count = embed ? embed->getDataElementCount() : 1;
      for (size_t i = 0; i < count; ++i) {
        while (lists.size() > 1 && lists.back().done())
          lists.pop_back();
        emit_init_value(lists, entry, false);
      }
    }
    return true;
  }

private:
  // Track the source position of an initializer and the index it sets.
  // For example, in `{[2] = 9, 8}`, the value `8` has position `1` in the
  // list but goes to array element `3`.
  struct InitCursor {
    uint32_t id;
    unsigned position = 0;
    const RecordDecl *record;
    RecordDecl::field_iterator field;
    QualType element;
    uint64_t index = 0;
    uint64_t limit = UINT64_MAX;

    InitCursor(uint32_t id, QualType type, ASTContext &ctx) : id(id), record(type->getAsRecordDecl()) {
      if (record) {
        field = record->field_begin();
        skip_padding();
      } else if (auto *array = ctx.getAsArrayType(type)) {
        element = array->getElementType();
        if (auto *fixed = dyn_cast<ConstantArrayType>(array))
          limit = fixed->getSize().getLimitedValue();
      } else if (auto *vector = type->getAs<VectorType>()) {
        element = vector->getElementType();
        limit = vector->getNumElements();
      }
    }

    void skip_padding() {
      while (field != record->field_end() && field->isUnnamedBitField())
        ++field;
    }

    bool done() const { return record ? field == record->field_end() : element.isNull() || index >= limit; }
    QualType target_type() const { return record ? field->getType() : element; }
  };

  // Select the written initializer so `var_inits` and the aggregate
  // relations can use the same expression ID. Braces can enclose one
  // value. In `int x = {5};`, use `5`. In `char buf[] = {"abc"};`, the string
  // initializes the entire array. Do not assign the string to `buf[0]`
  // alone. Keep the written list for other aggregate initializers.
  Expr *written_initializer(Expr *entry, QualType target) {
    while (auto *list = dyn_cast<InitListExpr>(entry)) {
      if (auto *written = list->getSyntacticForm())
        list = written;
      if (target.isNull() || list->getNumInits() != 1 || !list->getInit(0))
        return list;
      Expr *value = list->getInit(0);
      if (!target->isScalarType() && !initializes_string(target, value))
        return list;
      entry = value;
    }
    return entry;
  }

  bool initializes_string(QualType target, Expr *entry) {
    auto *array = ctx.getAsArrayType(target);
    return array && array->getElementType()->isIntegerType() && isa<StringLiteral>(entry->IgnoreParenImpCasts());
  }

  // Decide whether an initializer needs an inner list for braces that
  // the author omitted. Reconstruct the inner lists only for C. In C++,
  // the visitor uses the written list. For a list without inner braces,
  // `element_inits` can omit the values of individual fields.
  //
  // For example, use the following declaration inside a function.
  //
  //   `struct Pair { int a, b; } other;`
  //
  // In `struct Pair p[] = {1, 2};`, both numbers initialize `p[0]`.
  // Return `true` for the first number so the caller starts an inner
  // list. In `struct Pair p[] = {other};` after assigning both fields
  // of `other`, one copy initializes `p[0]`. Return `false` because that
  // value supplies the whole pair.
  bool needs_inner_list(QualType target, Expr *entry) {
    if (isa<InitListExpr>(entry) || entry->getType().isNull() || ctx.getLangOpts().CPlusPlus)
      return false;
    if (target->isRecordType())
      return !ctx.typesAreCompatible(target.getUnqualifiedType(), entry->getType().getUnqualifiedType());
    if (target->isVectorType())
      return !entry->getType()->isVectorType();
    return target->isArrayType() && !initializes_string(target, entry);
  }

  // Create an initializer list ID for omitted braces so a query can
  // follow the same links as for an explicit list. For example, treat
  // `.obj.a = 1` like `.obj = { .a = 1 }`. Use the inner list ID as the
  // value of `obj` in the first `field_inits` row and as the parent
  // of `a` in the second row.
  uint32_t inner_list(QualType type, SourceLocation begin, SourceLocation end) {
    uint32_t id = writer.fresh_id();
    writer.row(Rel::generated_nodes, id, "Initializer");
    writer.row(Rel::exprs, id, "InitListExpr", enc_func());
    writer.row(Rel::expr_types, id, emit_type(type), "prvalue", enc_func());
    ::emit_location(writer, ctx.getSourceManager(), ctx.getLangOpts(), id, CharSourceRange::getTokenRange(begin, end));
    return id;
  }

  void emit_init_value(std::vector<InitCursor> &lists, Expr *entry, bool designated) {
    while (!lists.back().done()) {
      auto &list = lists.back();
      QualType target = list.target_type();
      if (!needs_inner_list(target, entry)) {
        emit_init(list, node_id(written_initializer(entry, target)), designated);
        return;
      }
      uint32_t child = inner_list(target, entry->getBeginLoc(), entry->getEndLoc());
      emit_init(list, child, designated);
      lists.emplace_back(child, target, ctx);
      // An explicit index can precede fields without names. After
      // `struct Pair { int a, b; };`, `struct Pair p[2] = { [1] = 4, 5 };`
      // selects `p[1]`. Mark the row for `p[1]` as designated. Clear the
      // flag for the row that assigns `4` to `a` because the author did
      // not name the field.
      designated = false;
    }
  }

  void emit_init(InitCursor &list, uint32_t value, bool designated) {
    if (list.record) {
      writer.row(Rel::field_inits, list.id, value, usr_id(*list.field), list.position, designated);
      if (list.record->isUnion())
        list.field = list.record->field_end();
      else {
        ++list.field;
        list.skip_padding();
      }
    } else {
      writer.row(Rel::element_inits, list.id, value, list.index++, list.position, designated);
    }
    ++list.position;
  }

  // Follow each field or index in a designated initializer. Keep the
  // last destination so the next initializer goes to the correct field
  // or element. For example, in `[1 ... 2][0].a`, `depth` selects the
  // range, then the index `0`, then the field `a`.
  //
  // Use `shared_value` for the ID of an inner list that supplies the same
  // value to several elements. Only the last destination of every range
  // has `last_path` set. For `[1 ... 2].a = 7, 8` in an array of pairs
  // with fields `a` and `b`, keep the list for element `2` open so `8`
  // goes to its field `b`.
  void emit_designators(std::vector<InitCursor> &lists, DesignatedInitExpr *de, unsigned depth, uint32_t &shared_value,
                        bool last_path) {
    if (depth >= de->size() || !de->getInit())
      return;
    auto *d = de->getDesignator(depth);
    const size_t parent = lists.size() - 1;
    auto &list = lists[parent];
    uint64_t first = 0, last = 0;
    if (d->isFieldDesignator()) {
      // Keep the selected field for a named initializer. For example,
      // after `struct S { int x; };`, `struct S s = {.x = 1};` selects `x`.
      auto *field = d->getFieldDecl();
      if (!list.record || !field || field->getParent()->getCanonicalDecl() != list.record->getCanonicalDecl())
        return;
      list.field = RecordDecl::field_iterator(DeclContext::decl_iterator(field));
    } else {
      auto index = [&](Expr *expr, uint64_t &result) {
        Expr::EvalResult value;
        if (!expr || expr->isValueDependent() || !expr->EvaluateAsInt(value, ctx))
          return false;
        result = value.Val.getInt().getLimitedValue();
        return result < list.limit;
      };
      if (list.element.isNull())
        return;
      if (d->isArrayRangeDesignator()) {
        // A GNU range can use one value for several elements. For example,
        // in `int arr[5] = {[1 ... 3] = 7};`, elements `1`, `2` and `3` share one
        // source position.
        if (!index(de->getArrayRangeStart(*d), first) || !index(de->getArrayRangeEnd(*d), last))
          return;
      } else {
        // Keep the selected element index. For example, `int arr[3] = {[2] = 5};`
        // puts `5` in element `2`.
        if (!index(de->getArrayIndex(*d), first))
          return;
        last = first;
      }
    }

    unsigned position = list.position;
    QualType target = list.target_type();
    // A range can select whole structures or one field in each `struct`.
    // For example, let `table` have the following type.
    //
    //   `struct Pair { int a, b; } table[3];`
    //
    // With `[1 ... 2] = 7, 8`, both structures receive the list `{7, 8}`.
    // With `[1 ... 2].a = 7, 8`, both fields named `a` receive `7`. Only
    // `table[2].b` receives `8` because the range ends at the field `a`.
    Expr *value = de->getInit();
    for (uint64_t i = first; i <= last; ++i) {
      lists[parent].position = position;
      lists[parent].index = i;
      bool final = last_path && i == last;
      if (depth + 1 < de->size()) {
        auto *next = de->getDesignator(depth + 1);
        uint32_t child = inner_list(target, next->getBeginLoc(), de->getEndLoc());
        emit_init(lists[parent], child, true);
        lists.emplace_back(child, target, ctx);
        emit_designators(lists, de, depth + 1, shared_value, final);
      } else if (needs_inner_list(target, value)) {
        if (!shared_value)
          shared_value = inner_list(target, value->getBeginLoc(), value->getEndLoc());
        emit_init(lists[parent], shared_value, true);
        if (final) {
          lists.emplace_back(shared_value, target, ctx);
          emit_init_value(lists, value, false);
        }
      } else {
        emit_init_value(lists, value, true);
      }
      if (i != last)
        lists.erase(lists.begin() + parent + 1, lists.end());
    }
  }

  // Identify the function or block literal that owns the current facts.
  // Use `0` outside a function or block literal. In a C++ lambda, the
  // visitor changes the owner of `__func__` only. A `return` in that
  // lambda can still link to the enclosing function in `returns`.
  uint32_t enc_func() const { return current_function_id; }

  void emit_enum_constants(const EnumDecl *ed, uint32_t enum_tid, bool in_project_file) {
    unsigned index = 0;
    for (const EnumConstantDecl *ecd : ed->enumerators()) {
      uint32_t eid = usr_id(ecd);
      if (!eid) {
        llvm::errs() << "relic: no USR for enum constant " << ecd->getNameAsString() << "\n";
        index++;
        continue;
      }
      llvm::SmallString<32> buf;
      ecd->getInitVal().toString(buf, 10);
      if (in_project_file) {
        expression_owner(eid, ecd->getInitExpr(), "EnumValue");
        tracer.declaration_lines(eid, ecd);
        emit_location(eid, ecd);
        emit_member_name(eid, ecd);
        emit_attributes(eid, ecd);
        emit_comment_binding(eid, ecd);
      }
      writer.row(Rel::enum_constants, eid, ecd->getNameAsString(), buf.c_str(), enum_tid, index);
      index++;
    }
  }

  void emit_enum_reference(Expr *expr, const EnumConstantDecl *constant) {
    uint32_t id = usr_id(constant);
    if (!id)
      return;
    writer.row(Rel::decl_refs_enum_const, node_id(expr), id, enc_func());

    // Keep all constants of a referenced `enum`. The visitor can skip an
    // external header or an implicit instance such as `S<int>::value`.
    // If only the named constant survives, a `switch` with one case can
    // appear to cover the entire `enum`.
    const auto *ed = cast<EnumDecl>(constant->getDeclContext());
    bool local = in_project(ed->getLocation(), ctx.getSourceManager());
    if ((!local || ed->getInstantiatedFromMemberEnum()) && referenced_enums.insert(ed).second) {
      if (uint32_t tid = emit_type(ctx.getCanonicalTagType(ed)))
        emit_enum_constants(ed, tid, local);
    }
  }

  // Link the root expression to the declaration or type that needs it.
  // Use `"Initializer"`, `"Width"`, `"Condition"`, `"Message"` or `"EnumValue"`
  // for declaration values. Use `"Bound"`, `"TypeOf"` or `"Alignment"`
  // for bounds, type operands and alignment expressions. The role tells
  // a query which owner to follow in `expr_owners`.
  void expression_owner(uint32_t owner, const Expr *expr, const char *role) {
    if (expr)
      writer.row(Rel::expr_owners, node_id(expr), owner, role);
  }

  // Visit the implicit conversions of a variable array bound so the
  // query can find the read. In `void f(int n) { int a[n]; }`, Clang
  // stores the name `n` in the written type and the conversion that
  // reads `n` in the array type. The type visitor handles the name.
  void visit_bound_conversions(VariableArrayTypeLoc array) {
    for (Expr *e = array.getTypePtr()->getSizeExpr(); e != array.getSizeExpr();) {
      auto *cast = dyn_cast_or_null<ImplicitCastExpr>(e);
      if (!cast)
        break;
      WalkUpFromImplicitCastExpr(cast);
      e = cast->getSubExpr();
    }
  }

  // Link the expressions in a type to their owner in `expr_owners`.
  // Use `"Bound"` for an array bound and `"TypeOf"` for an expression
  // inside `typeof`. In `enum { N = 4 }; typedef int Row[N]; Row table[2];`,
  // the `typedef` supplies `N` and `table` supplies `2`. Stop at an alias.
  // For a function pointer, follow the return type and handle each
  // parameter as a separate declaration.
  void type_operands(uint32_t owner, TypeLoc loc) {
    for (; loc; loc = next_decl_type(loc)) {
      if (auto array = loc.getAs<ArrayTypeLoc>())
        expression_owner(owner, array.getSizeExpr(), "Bound");
      if (auto type = loc.getAs<TypeOfExprTypeLoc>())
        expression_owner(owner, type.getUnderlyingExpr(), "TypeOf");
    }
  }

  // Record array dimensions from the name outwards. For example, in
  // `void f(int n, int m) { int (*rows[n])[m]; }`, `rows` has `n` pointer elements.
  // The pointer count in `array_dimensions` is `0` for `n`. The next bound
  // `m` counts the elements in each row. Its pointer count is `1`.
  // Stop at a `typedef` because the alias declaration owns its bounds.
  void emit_dimensions(uint32_t site, TypeSourceInfo *info) {
    if (!info)
      return;
    type_operands(site, info->getTypeLoc());
    unsigned dimension = 0, pointers = 0;
    for (TypeLoc loc = info->getTypeLoc(); loc; loc = next_decl_type(loc)) {
      if (loc.getAs<FunctionTypeLoc>())
        break;
      // The attribute can repeat a resolved pointer or array at
      // the keyword. Count only the dimensions inside the written
      // operand. An array alias supplies no written bound here.
      if (auto child = attributed_child(loc); child && *child)
        continue;
      if (loc.getAs<PointerTypeLoc>())
        ++pointers;
      if (auto array = loc.getAs<ArrayTypeLoc>()) {
        Expr *bound = array.getSizeExpr();
        // Check the bound expression before classifying a dimension. In
        // `int a[3][m]`, the byte size of the whole array can vary. The outer
        // bound `3` remains constant even when `m` changes. A parameter
        // with `[*]` has kind `"star"`. Empty brackets `[]` give `"unspecified"`.
        // In a C++ template, a bound that depends on a template argument
        // has kind `"dependent"` until Clang knows the argument.
        const char *kind;
        if (!bound)
          kind = array.getTypePtr()->getSizeModifier() == ArraySizeModifier::Star ? "star" : "unspecified";
        else if (bound->isValueDependent() || bound->isTypeDependent())
          kind = "dependent";
        else
          kind = array.getAs<ConstantArrayTypeLoc>() || bound->isIntegerConstantExpr(ctx) ? "constant" : "variable";
        writer.row(Rel::array_dimensions, site, dimension++, pointers, bound ? node_id(bound) : 0, kind);
      }
    }
  }

  // Check the type inside `typeof` separately. For example, in
  // `typeof(int (*)[n])`, `getNextTypeLoc()` stops at `typeof`. Use the inner
  // `TypeSourceInfo` to find `n`.
  TypeLoc next_decl_type(TypeLoc loc) {
    if (auto child = attributed_child(loc))
      return *child;
    if (auto type = loc.getAs<TypeOfTypeLoc>())
      if (auto *info = type.getUnmodifiedTInfo())
        return info->getTypeLoc();
    return loc.getNextTypeLoc();
  }

  // Keep the child positions that Clang supplies. Inside a function
  // with parameters `int n` and `int (*q)[n]`, the declaration
  // `int (*p)[n] = q;` has `q` in `DeclStmt::children()`. Clang omits `n`.
  // Append the missing bounds after `q` in `stmt_child`. Stop at a
  // `typedef` because a use of the alias does not evaluate its bounds
  // again.
  void emit_decl_type_children(DeclStmt *ds, uint32_t stmt_id, uint32_t index) {
    llvm::SmallPtrSet<const Stmt *, 8> seen;
    auto append = [&](Expr *expr) {
      if (seen.empty())
        for (Stmt *child : ds->children())
          seen.insert(child);
      if (seen.insert(expr).second)
        writer.row(Rel::stmt_child, stmt_id, node_id(expr), index++, enc_func());
    };

    for (Decl *decl : ds->decls()) {
      TypeSourceInfo *info = nullptr;
      if (auto *var = dyn_cast<VarDecl>(decl))
        info = var->getTypeSourceInfo();
      else if (auto *alias = dyn_cast<TypedefNameDecl>(decl))
        info = alias->getTypeSourceInfo();
      if (!info)
        continue;

      for (TypeLoc loc = info->getTypeLoc(); loc; loc = next_decl_type(loc)) {
        // Check the result type of the operand of `typeof`. For example, the
        // block in `typeof(({ int a[n]; 0; }))` declares a variable-length array.
        // The result has type `int`, so `typeof` does not evaluate the block.
        if (auto type = loc.getAs<TypeOfExprTypeLoc>()) {
          if (Expr *operand = type.getUnderlyingExpr()) {
            append(operand);
            // A dependent type can acquire a run-time bound when Clang creates
            // an instance of the template.
            if (!operand->isTypeDependent() && !operand->getType()->isVariablyModifiedType())
              writer.row(Rel::stmt_role, stmt_id, node_id(operand), "unevaluated", enc_func());
          }
          continue;
        }
        auto array = loc.getAs<VariableArrayTypeLoc>();
        if (!array)
          continue;
        Expr *bound = array.getTypePtr()->getSizeExpr();
        if (!bound)
          continue;
        append(bound);

        visit_bound_conversions(array);
      }
    }
  }

  void emit_cfg(const FunctionDecl *fd) {
    if (!fd || !fd->hasBody() || !fd->isThisDeclarationADefinition())
      return;

    std::unique_ptr<clang::CFG> cfg = clang::CFG::buildCFG(fd, fd->getBody(), &ctx, clang::CFG::BuildOptions());
    if (!cfg)
      return;

    // Give each step of a split declaration a separate ID. For
    // `int a(void); int b(int);`, Clang splits `int x = a(), y = b(x);`
    // inside a function into two steps. If both steps used one `DeclStmt`
    // ID, the path from the declaration of `x` through `b(x)` to the
    // declaration of `y` would look like a loop.
    std::unordered_map<const Stmt *, const DeclStmt *> split;
    for (const auto &[step, source] : cfg->synthetic_stmts())
      split.emplace(step, source);

    for (const auto &block : *cfg) {
      uint32_t prev_id = 0;
      for (const auto &elem : *block) {
        if (const auto stmt_elem = elem.getAs<clang::CFGStmt>()) {
          const Stmt *stmt = stmt_elem->getStmt();
          if (stmt) {
            auto id = node_id(stmt);
            // The AST visitor does not visit statements that Clang creates for
            // the control-flow graph. Give each split declaration the location
            // of the individual variable.
            writer.row(Rel::cfg_nodes, id, stmt->getStmtClassName(), enc_func());
            if (auto it = split.find(stmt); it != split.end()) {
              const auto *decl = cast<DeclStmt>(stmt)->getSingleDecl();
              writer.row(Rel::cfg_decls, id, node_id(it->second), node_id(decl));
              auto loc = decl->getLocation();
              tracer.emit_location(id, loc.isValid() ? SourceRange(loc) : stmt->getSourceRange());
            } else {
              emit_location(id, stmt);
            }
            if (prev_id != 0)
              writer.row(Rel::cfg_edge, prev_id, id, enc_func());
            prev_id = id;
          }
        }
      }
      // Link the last statement of a block to the first statement of each
      // successor block.
      if (prev_id != 0) {
        for (const CFGBlock *succ : block->succs()) {
          if (!succ)
            continue;
          // Follow empty blocks to the next statement. An edge back to the
          // start of a loop can pass through an empty block.
          std::set<const CFGBlock *> visited;
          std::vector<uint32_t> targets;
          collect_block_entries(succ, visited, targets);
          for (uint32_t target : targets)
            writer.row(Rel::cfg_edge, prev_id, target, enc_func());
        }
      }
    }
  }

  void collect_block_entries(const CFGBlock *b, std::set<const CFGBlock *> &visited, std::vector<uint32_t> &out) {
    // Stop at a block that the search already visited to avoid a cycle.
    if (!b || !visited.insert(b).second)
      return;
    uint32_t id = block_first_stmt_id(b);
    if (id != 0)
      out.push_back(id);
    else
      for (const CFGBlock *succ : b->succs())
        collect_block_entries(succ, visited, out);
  }

  uint32_t block_first_stmt_id(const CFGBlock *b) {
    for (const auto &elem : *b) {
      if (const auto stmt_elem = elem.getAs<clang::CFGStmt>()) {
        const Stmt *stmt = stmt_elem->getStmt();
        if (stmt)
          return node_id(stmt);
      }
    }
    return 0;
  }

  // Identify the parts of a control statement in `stmt_role`. A query
  // can select `"init"`, `"cond"`, `"then"`, `"else"`, `"body"` or `"inc"`
  // without a child index. For a C++ range loop, only the body has a
  // role here. The visitor records `"unevaluated"` separately for
  // operands in a declaration.
  void emit_stmt_roles(Stmt *s, uint32_t parent_id, uint32_t enc) {
    auto role = [&](const char *r, const Stmt *child) {
      if (child)
        writer.row(Rel::stmt_role, parent_id, node_id(child), r, enc);
    };
    if (auto *is = dyn_cast<IfStmt>(s)) {
      role("init", is->getInit());
      role("cond", is->getCond());
      role("then", is->getThen());
      role("else", is->getElse());
    } else if (auto *ws = dyn_cast<WhileStmt>(s)) {
      role("cond", ws->getCond());
      role("body", ws->getBody());
    } else if (auto *ds = dyn_cast<DoStmt>(s)) {
      role("cond", ds->getCond());
      role("body", ds->getBody());
    } else if (auto *fs = dyn_cast<ForStmt>(s)) {
      role("init", fs->getInit());
      role("cond", fs->getCond());
      role("inc", fs->getInc());
      role("body", fs->getBody());
    } else if (auto *rf = dyn_cast<CXXForRangeStmt>(s)) {
      role("body", rf->getBody());
    } else if (auto *sw = dyn_cast<SwitchStmt>(s)) {
      role("init", sw->getInit());
      role("cond", sw->getCond());
      role("body", sw->getBody());
    }
  }

  void emit_jumpinfo(Stmt *s, uint32_t stmt_id, uint32_t enc) {
    const Stmt *target = nullptr;
    std::string label;
    if (auto *gs = dyn_cast<GotoStmt>(s)) {
      // Clang supplies the destination label with the `goto` statement.
      target = gs->getLabel() ? gs->getLabel()->getStmt() : nullptr;
      if (gs->getLabel())
        label = gs->getLabel()->getName().str();
    } else if (isa<BreakStmt>(s)) {
      // A `break` exits the nearest enclosing loop or `switch`.
      target = loops_switches.empty() ? nullptr : loops_switches.back();
    } else if (isa<ContinueStmt>(s)) {
      // A `continue` targets the nearest loop. Skip any intervening `switch`.
      target = nearest_loop();
    } else {
      return;
    }
    if (target)
      writer.row(Rel::jump, stmt_id, flatten_ws(label), node_id(target), enc);
  }

  const Stmt *nearest_loop() {
    for (auto it = loops_switches.rbegin(); it != loops_switches.rend(); ++it)
      if (!isa<SwitchStmt>(*it))
        return *it;
    return nullptr;
  }

  // Identify a C parameter that belongs only to a function type.
  // In `void f(int n, void (*cb)(int n, int a[n]));`, the inner
  // `n` has no position in the parameter list of `f`. Check the
  // declaration itself because both names have parameter index zero.
  static bool callback_parameter(const VarDecl *decl) {
    auto *param = dyn_cast<ParmVarDecl>(decl);
    if (!param || param->getLangOpts().CPlusPlus)
      return false;
    auto *context = param->getDeclContext();
    if (auto *fn = dyn_cast_or_null<FunctionDecl>(context))
      return !llvm::is_contained(fn->parameters(), param);
    if (auto *block = dyn_cast_or_null<BlockDecl>(context))
      return !llvm::is_contained(block->parameters(), param);
    return true;
  }

  // Decide whether `VisitVarDecl` must skip a parameter. A function
  // definition or block literal introduces variables for its body. A prototype
  // can use different names. A function pointer declaration such as
  // `void (*fp)(int x);` also names a parameter without defining a variable `x`.
  // Keep ordinary variables and the parameters of a function or block body.
  static bool skip_prototype_param(const VarDecl *vrd) {
    const auto *p = dyn_cast<ParmVarDecl>(vrd);
    if (!p)
      return false; // Keep an ordinary variable.
    if (callback_parameter(p))
      return true;
    if (auto *block = dyn_cast_or_null<BlockDecl>(p->getDeclContext())) {
      // In `^int(int (*cb)(int n)) { return cb(1); }` only `cb` is a
      // parameter of the block. The name `n` belongs to the prototype.
      auto params = block->parameters();
      return std::find(params.begin(), params.end(), p) == params.end();
    }
    const auto *fd = dyn_cast_or_null<FunctionDecl>(p->getDeclContext());
    return !fd || !fd->isThisDeclarationADefinition();
  }

  // Assign the same ID to an entity in different translation units.
  // The shared `FactWriter` maps each `key` to one ID during extraction.
  uint32_t label(const std::string &key) { return writer.label(key); }

  // Assign one ID to each AST node, such as a statement, expression or
  // declaration. A second visit to the same address reuses the ID.
  // A new translation unit has a new `FactVisitor` and an empty `node_ids`
  // map. Clang can then reuse an address without reusing the old ID.
  template <class Node> uint32_t node_id(const Node *n) {
    auto it = node_ids.find(n);
    if (it != node_ids.end())
      return it->second;
    uint32_t id = writer.fresh_id();
    node_ids[n] = id;
    return id;
  }

  // Identify the same entity across translation units. Start with
  // Clang's Unified Symbol Resolution (USR) string when available.
  // Add information when the USR alone would combine different entities.
  uint32_t usr_id(const Decl *d) {
    auto *field = dyn_cast<FieldDecl>(d);
    if (!field)
      return declaration_id(d);
    if (auto it = field_ids.find(field); it != field_ids.end())
      return it->second;

    // A header can declare a field named `run` with type `Callback *`.
    // Two builds can give `Callback` different signatures. Link `p->run` to
    // the field that Clang saw in the current build. Include layout changes
    // from packing options and bit-field widths.
    uint32_t base = declaration_id(field);
    auto *parent = field->getParent();
    if (!base || !parent->isCompleteDefinition() || parent->isInvalidDecl() || parent->isDependentType())
      return base;
    std::string key = "field:" + std::to_string(base) + ":" + std::to_string(type_id(ctx.getCanonicalTagType(parent))) +
                      ":" + std::to_string(type_id(field->getType(), TypeUse::Field)) + ":" +
                      std::to_string(field->getFieldIndex()) + ":" + std::to_string(ctx.getFieldOffset(field));
    if (field->isBitField())
      key += ":" + std::to_string(field->getBitWidthValue());
    uint32_t id = label(key);
    field_ids[field] = id;
    return id;
  }

  uint32_t declaration_id(const Decl *d) {
    // Identify a parameter by function and position. For example, one file
    // can start with `int f(int x);` and another with `int f(int y) { return y; }`.
    // The first declaration and the parameter USR can differ between files.
    // Position `0` links `x` and `y` even if an earlier declaration omitted the
    // name or had no parameter list.
    if (const auto *param = dyn_cast<ParmVarDecl>(d)) {
      // Clang can give two parameters the same USR when two
      // callbacks use the same name. A retained expression and
      // a recovered one can also refer to two AST nodes for the
      // same parameter. Use its exact name token. Two uses of
      // one macro argument have different token locations even
      // when both expand at the same line and column.
      if (callback_parameter(param)) {
        auto name = param->getLocation();
        if (name.isInvalid())
          return node_id(param);
        auto &id = callback_parameter_ids[name];
        if (!id)
          id = writer.fresh_id();
        return id;
      }
      // A block literal has one parameter list. Give the variable its own
      // ID so `var_decls` can link the declaration ID to the variable ID.
      if (isa_and_nonnull<BlockDecl>(param->getDeclContext()))
        return label("block-param:" + std::to_string(node_id(param)));
      // A parameter in a function pointer type belongs to the pointed-to
      // function. In `void (*fp)(int x);`, `x` has no position in the enclosing
      // function's parameter list.
      if (const auto *fd = dyn_cast_or_null<FunctionDecl>(param->getDeclContext())) {
        unsigned index = param->getFunctionScopeIndex();
        if (index < fd->getNumParams() && fd->getParamDecl(index) == param)
          if (uint32_t owner = usr_id(fd))
            return label("param:" + std::to_string(owner) + ":" + std::to_string(index));
      }
    }
    llvm::SmallString<128> usr;
    if (index::generateUSRForDecl(d, usr)) {
      // Identify an unnamed field by its declaration position. For
      // `struct S { union { int a, b; }; } s;`, `s.b` first selects the
      // unnamed `union` field. An unnamed bit-field such as `unsigned : 0;`
      // also has no USR. Keep the field index because a macro can put
      // several fields at one position. With `-fms-extensions` an implicit
      // field can have a named type. Test the field name itself.
      if (const auto *field = dyn_cast<FieldDecl>(d); field && !field->getIdentifier())
        return label("anonymous-field:" + std::to_string(usr_id(field->getParent())) + ":" +
                     source_site(field->getLocation()) + ":" + std::to_string(field->getFieldIndex()));
      return 0;
    }
    if (const auto *constant = dyn_cast<EnumConstantDecl>(d)) {
      const auto *ed = cast<EnumDecl>(constant->getDeclContext());
      return label("enum-constant:" + usr.str().str() + "@" + std::to_string(enum_definition_id(ed)));
    }
    // Two files with the same base name can define separate `static` helpers.
    // For example, Clang can give helpers in `left/io.c` and `right/io.c` the
    // same USR. Two local variables can also have the same byte offset
    // in their respective source files. Include the file of the function
    // definition even when both files share a prototype.
    const Decl *site = nullptr;
    if (const auto *fd = dyn_cast<FunctionDecl>(d)) {
      // Two lambdas in one `inline` function can have the same signature and
      // USR. Keep the parameters of each lambda separate.
      if (const auto *method = dyn_cast<CXXMethodDecl>(fd); method && method->getParent()->isLambda())
        return label("lambda:" + usr.str().str() + "@" + source_site(method->getParent()->getLocation()));
      if (fd->getFormalLinkage() == Linkage::Internal) {
        site = fd->getDefinition();
        if (!site)
          site = fd->getCanonicalDecl();
      }
    } else if (const auto *vd = dyn_cast<VarDecl>(d); vd && !vd->hasExternalFormalLinkage()) {
      site = vd->getCanonicalDecl();
    }
    if (site) {
      auto &sm = ctx.getSourceManager();
      auto loc = sm.getExpansionLoc(site->getLocation());
      if (auto file = sm.getFileEntryRefForID(sm.getFileID(loc))) {
        auto real = file->getFileEntry().tryGetRealPathName();
        llvm::SmallString<256> path(real.empty() ? file->getName() : real);
        sm.getFileManager().makeAbsolutePath(path);
        std::string key =
            "usr:" + usr.str().str() + "@" + std::filesystem::path(std::string(path)).lexically_normal().string();
        if (const auto *var = dyn_cast<VarDecl>(site); var && var->isLocalVarDecl())
          key += macro_position(site->getLocation());
        return label(key);
      }
    }
    return label("usr:" + usr.str().str());
  }

  // Give each `enum` definition an ID so a `switch` and its constants
  // refer to the same definition. Two files can declare `enum E { V };`
  // with the same USR. Even in one header, a build option can add an
  // enumerator or change the value of `V`. Keep the constants for each
  // definition together.
  uint32_t enum_definition_id(const EnumDecl *ed) {
    auto [it, inserted] = enum_ids.try_emplace(ed, 0);
    if (inserted) {
      std::string key = "enum:" + source_site(ed->getLocation()) + macro_position(ed->getLocation());
      if (auto base = ed->getIntegerType(); !base.isNull() && !base->isDependentType())
        key += ":base" + std::to_string(type_id(base));
      for (const auto *constant : ed->enumerators()) {
        llvm::SmallString<32> value;
        constant->getInitVal().toString(value, 10);
        key += "@" + source_site(constant->getLocation()) + ":" + constant->getNameAsString();
        key += "=" + value.str().str();
      }
      it->second = label(key);
    }
    return it->second;
  }

  // Distinguish two variables with the same name at one macro invocation.
  // For example, `SCOPE` declares a local `n` in each block.
  //
  //   `#define SCOPE(x) { int n = (x); }`
  //   `#define BOTH SCOPE(a) SCOPE(b)`
  //   `void f(int a, int b) { BOTH }`
  //
  // Both copies of `n` point to `BOTH`. Trace each token through the
  // expansions to distinguish the two uses of `SCOPE`.
  std::string macro_position(SourceLocation loc) const {
    auto &sm = ctx.getSourceManager();
    std::string position;
    while (loc.isMacroID()) {
      // Keep the source position of each inner invocation. For example,
      // with `#define ID(x) x` and `#define SCOPE(x) { int n = (x); }`,
      // `ID(SCOPE(a) SCOPE(b))` supplies one argument to `ID`. Clang can
      // split the argument into two parts. Both tokens can have offset
      // `0` in their own part. Their call positions distinguish them.
      if (sm.isMacroArgExpansion(loc)) {
        auto spelling = sm.getImmediateSpellingLoc(loc);
        position += ":arg(" + source_site(sm.getExpansionLoc(spelling)) + macro_position(spelling) + ")";
      } else {
        position += "@" + std::to_string(sm.getDecomposedLoc(loc).second);
      }
      loc = sm.getImmediateExpansionRange(loc).getBegin();
    }
    return position;
  }

  // Choose how much type information to include in a key. For example,
  // a C header can declare `enum E; struct S { enum E *p; };` before a
  // definition of `E`. A write to `p` in one file must still match a read
  // in another file that has no definition of `E`.
  //
  // Use `Fact` for type facts and keep the available definition. Use
  // `Field` for a field ID. After a pointer in the field type, use
  // `FieldPointee` to exclude the definition. Apply the same rule to
  // callback signatures.
  enum class TypeUse { Fact, Field, FieldPointee };

  // Find different C tags that still have the same key. For example,
  // a header with `_Static_assert(sizeof(struct { int n; }) > 0, "");`
  // declares an unnamed record each time a file includes the header.
  // Mark both records before either can receive a type ID.
  void find_repeated_tags() {
    std::unordered_map<std::string, const TagDecl *> seen;
    for (const auto &entry : decl_index.tag_declarators) {
      auto *tag = entry.first;
      auto key = tag_position(tag);
      if (key.empty())
        continue;
      auto [it, inserted] = seen.try_emplace(std::move(key), tag);
      if (!inserted) {
        repeated_tags.insert(it->second);
        repeated_tags.insert(tag);
      }
    }
  }

  // Trace the tag and its `#include` directives to the enclosing file.
  // Use physical offsets because `#line` can give two tokens the same
  // line and column. An invalid `stop` selects the entire include path.
  std::string tag_source_path(SourceLocation loc, FileID stop = {}) const {
    auto &sm = ctx.getSourceManager();
    std::string key;
    while (loc.isValid()) {
      auto [file, offset] = sm.getDecomposedExpansionLoc(loc);
      if (file.isInvalid())
        break;
      auto path = absolute_name(sm.getBufferName(sm.getExpansionLoc(loc)));
      key += ":source(" + path + "@" + std::to_string(offset) + macro_position(loc) + ")";
      if (file == stop)
        break;
      loc = sm.getIncludeLoc(file);
    }
    return key;
  }

  // Distinguish tags that can share a type USR. For example, in
  // `int a(void (*)(struct S *));` and
  // `int b(void (*)(struct S *));`, each callback declares its own
  // `struct S` if no earlier declaration is visible. Clang can put both
  // tags at file scope in the AST. Check the parameter list that declares
  // the tag or an enclosing record.
  std::string tag_position(const TagDecl *tag) const {
    // A macro can define two unnamed records at the same expansion
    // position. Without a tag or a `typedef` name, the type USR can be
    // the same for both. Apply the same rule to a header in C and C++.
    bool local = tag->getDeclContext()->isFunctionOrMethod() || (!tag->isImplicit() && !tag->hasNameForLinkage());
    // In `struct { struct I { int n; } x; } v;` at file scope in C,
    // `struct I` must match a prior file declaration. The unnamed
    // parent alone gives `I` no local scope. Check for a prototype
    // that declares a parent, including a forward declaration.
    for (auto *parent = tag; parent && !local; parent = dyn_cast<TagDecl>(parent->getLexicalDeclContext()))
      local = decl_index.prototype_tags.contains(parent->getCanonicalDecl());
    if (!local)
      return {};
    auto loc = tag->getLocation();
    std::string key = ":local(" + source_site(loc) + macro_position(loc) + ")";
    // A header can declare `int NAME(struct { int n; } *);` twice under
    // different definitions of `NAME`. Use the expanded name so a command
    // that reads only one declaration keeps the same type ID for it.
    //
    // A header can also define a callback field named `cb` in both
    // `struct A` and `struct B`. Follow all enclosing records to find
    // the names even if the inner records have no names.
    // In `typedef struct { int (*cb)(struct S *); } A, B;`, Clang can
    // use `A` for linkage. If an `#ifdef` surrounds only `A,`, use the
    // indexed name `B` in both builds for `struct S`. The index also
    // supplies variable names after Clang visits the record.
    for (auto *parent = tag; parent; parent = dyn_cast<TagDecl>(parent->getLexicalDeclContext())) {
      auto *first = decl_index.tag_declarators.lookup(parent->getCanonicalDecl());
      if (parent != tag) {
        auto pos = parent->getLocation();
        auto *alias = first ? nullptr : parent->getTypedefNameForAnonDecl();
        std::string name = alias ? alias->getNameAsString() : parent->getNameAsString();
        key += ":record(" + name + "@" + source_site(pos) + macro_position(pos) + ")";
      }
      if (first)
        key += ":declarator(" + first->getNameAsString() + ")";
    }
    if (auto block = decl_index.tag_blocks.lookup(tag); block.isValid()) {
      key += ":block(" + source_site(block) + macro_position(block) + ")";
      if (auto *fn = type_function(tag)) {
        auto pos = fn->getLocation();
        key += ":function(" + fn->getNameAsString() + "@" + source_site(pos) + macro_position(pos) + ")";
        // A header can start a new scope, for example in a `for` loop.
        // Trace each inclusion up to the function to separate its local
        // tags. Files that include the whole function still share its IDs.
        auto &sm = ctx.getSourceManager();
        auto function_file = sm.getFileID(sm.getExpansionLoc(pos));
        if (sm.getFileID(sm.getExpansionLoc(loc)) != function_file)
          key += tag_source_path(loc, function_file);
      }
    }
    if (repeated_tags.contains(tag))
      key += tag_source_path(loc);
    return key;
  }

  // Include C type information that Clang can omit from a type USR.
  // Preserve the differences through pointers, arrays and function types.
  // For example, an array of callbacks must distinguish `int (*)()` from
  // `void (*)()`. Save the result for each qualified type to avoid reading
  // the same nested callback signature many times.
  const std::string &type_suffix(QualType type, TypeUse use = TypeUse::Fact) {
    auto [it, inserted] = type_suffixes[static_cast<unsigned>(use)].try_emplace(type.getAsOpaquePtr());
    auto &suffix = it->second;
    if (!inserted)
      return suffix;

    // The placeholders `auto` and `__auto_type` can have the same USR.
    // Keep their keywords separate so each type use has one spelling.
    if (const auto *placeholder = dyn_cast<AutoType>(type.getTypePtr()))
      suffix = ":auto:" + std::to_string(static_cast<unsigned>(placeholder->getKeyword()));
    else if (const auto *ed = type->getAsEnumDecl()) {
      // A file can declare `enum E : int;` without the full definition.
      // Use the USR for an `enum` with a fixed underlying type so both files
      // can refer to the same `enum`.
      if (use != TypeUse::FieldPointee && !ed->isFixed() && ed->isCompleteDefinition())
        suffix = "@" + std::to_string(enum_definition_id(ed));
    } else if (auto pointee = type->getPointeeType(); !pointee.isNull()) {
      auto child = use == TypeUse::Fact ? use : TypeUse::FieldPointee;
      if (const auto &part = type_suffix(pointee, child); !part.empty())
        suffix = ":ptr(" + part + ")";
    } else if (const auto *array = ctx.getAsArrayType(type)) {
      if (const auto &part = type_suffix(array->getElementType(), use); !part.empty())
        suffix = ":array(" + part + ")";
      // Distinguish array parameters with a common type USR. For example,
      // `void f(int a[4]);`, `void f(int a[const 4]);` and
      // `void f(int a[static 4]);` can share a USR for the array type.
      // Keep the qualifier `const` and the minimum length that `static`
      // requires on the type at each declaration.
      if (array->getIndexTypeCVRQualifiers() || array->getSizeModifier() != ArraySizeModifier::Normal)
        suffix += ":brackets(" + std::to_string(array->getIndexTypeCVRQualifiers()) + ":" +
                  std::to_string(static_cast<unsigned>(array->getSizeModifier())) + ")";
      // Keep the bound of a variable-length array with the declaration.
      // One macro invocation can supply two bounds with different expressions.
      if (auto *vla = dyn_cast<VariableArrayType>(array)) {
        if (auto *size = vla->getSizeExpr()) {
          std::string bound;
          llvm::raw_string_ostream out(bound);
          auto policy = ctx.getPrintingPolicy();
          policy.AnonymousTagLocations = false;
          size->printPretty(out, nullptr, policy);
          auto loc = size->getExprLoc();
          suffix += ":vla(" + source_site(loc) + macro_position(loc) + ":" + bound + ")";
        }
      }
    } else if (const auto *vector = type->getAs<VectorType>()) {
      if (const auto &part = type_suffix(vector->getElementType(), use); !part.empty())
        suffix = ":vector(" + part + ")";
    } else if (const auto *complex = type->getAs<ComplexType>()) {
      if (const auto &part = type_suffix(complex->getElementType(), use); !part.empty())
        suffix = ":complex(" + part + ")";
    } else if (const auto *atomic = type->getAs<AtomicType>()) {
      suffix = ":atomic:" + std::to_string(type_id(atomic->getValueType(), use));
    } else if (const auto *bits = type->getAs<BitIntType>()) {
      suffix = bits->isUnsigned() ? ":unsigned:" : ":signed:";
      suffix += std::to_string(bits->getNumBits());
    } else if (const auto *fn = type->getAs<FunctionType>()) {
      // In C before C23, `int f();` has no prototype. The type USR can
      // omit the return type. Include its ID to distinguish functions
      // with different results. For `TypeUse::Fact`, use the ID in
      // `func_ret_types`. For a callback field, `TypeUse::FieldPointee`
      // can omit an `enum` definition from the return type key.
      if (const auto *proto = dyn_cast<FunctionProtoType>(fn)) {
        const auto &ret = type_suffix(fn->getReturnType(), use);
        if (!ret.empty())
          suffix = ":return(" + ret + ")";
        // On AArch64, a callback can require streaming mode on entry.
        // Include the mode in the function type.
        if (unsigned attrs = proto->getAArch64SMEAttributes())
          suffix += ":sme" + std::to_string(attrs);
        // Clang can give different function effects the same USR.
        // In C, `void a(void) __attribute__((nonblocking));` and
        // `void b(void) __attribute__((nonallocating));` need separate
        // type IDs. Sort the effects so that their order in the source
        // cannot change the ID of an equivalent type.
        if (!ctx.getLangOpts().CPlusPlus) {
          auto effects = PPTracer::function_effects(proto);
          llvm::sort(effects, [](const auto &a, const auto &b) { return a.name < b.name; });
          for (auto effect : effects)
            suffix += ":effect(" + effect.name.str() + ")";
        }
        for (unsigned i = 0; i < proto->getNumParams(); ++i) {
          const auto &part = type_suffix(proto->getParamType(i), use);
          auto info = proto->getExtParameterInfo(i).getOpaqueValue();
          if (!part.empty() || info)
            suffix += ":param" + std::to_string(i) + "(" + std::to_string(info) + part + ")";
        }
      } else {
        suffix = ":unprototyped:" + std::to_string(type_id(fn->getReturnType(), use));
      }

      // Keep `noreturn` and the calling convention in a callback type. Otherwise,
      // a pointer to a function that returns could inherit `noreturn`. A calling
      // convention also restricts which functions a pointer can call.
      auto info = fn->getExtInfo();
      if (info != FunctionType::ExtInfo()) {
        suffix += ":cc" + std::to_string(info.getCC());
        if (info.getHasRegParm())
          suffix += ":reg" + std::to_string(info.getRegParm());
        if (info.getNoReturn())
          suffix += ":noreturn";
        if (info.getProducesResult())
          suffix += ":produces_result";
        if (info.getNoCallerSavedRegs())
          suffix += ":no_caller_saved_regs";
        if (info.getNoCfCheck())
          suffix += ":nocf_check";
        if (info.getCmseNSCall())
          suffix += ":cmse_nonsecure_call";
      }
    }
    // A header can declare `long *p;` for two targets. The pointer
    // sizes can agree even when the sizes of `long` differ. The pointer
    // case above includes the properties of `long`. Add the size and
    // alignment of the pointer itself here. Use the built-in kind
    // to distinguish signed and unsigned plain `char`.
    // Record declarations share an ID with their forward declarations.
    // Use `record_layouts` to select the layout of a specific definition.
    if (auto *builtin = type->getAs<BuiltinType>()) {
      suffix += ":kind" + std::to_string(builtin->getKind());
      if (type->isRealFloatingType())
        suffix += ":precision" + std::to_string(llvm::APFloat::semanticsPrecision(ctx.getFloatTypeSemantics(type)));
    }
    if (auto *ed = type->getAsEnumDecl(); ed && ed->isFixed() && !ed->getIntegerType().isNull())
      suffix += ":base" + std::to_string(type_id(ed->getIntegerType()));
    if (!type->isDependentType() && !type->isSizelessType() && !type->isPlaceholderType() &&
        (type->isBuiltinType() || !type->getPointeeType().isNull() || type->isConstantArrayType() ||
         type->isVectorType() || type->isAnyComplexType() || type->isAtomicType() || type->isBitIntType())) {
      if (auto size = ctx.getTypeSizeInCharsIfKnown(type))
        suffix += ":layout" + std::to_string(size->getQuantity()) + "," +
                  std::to_string(ctx.getTypeAlignInChars(type).getQuantity());
    }
    // Two blocks in one macro can each define a `struct` named `Tmp`.
    // Use `#define BLOCK { struct Tmp; struct Tmp { int n; }; }` and
    // `#define BOTH BLOCK BLOCK`. In `void f(void) { BOTH }` use the first
    // declaration in each block. Each forward declaration then shares
    // an ID with its own definition. The macro path also separates
    // two unnamed records in one expansion, even with identical fields.
    if (auto *tag = type->getAsTagDecl())
      suffix += tag_position(tag->getCanonicalDecl());
    if (type.hasAddressSpace())
      suffix += ":as" + std::to_string(static_cast<unsigned>(type.getAddressSpace()));
    return suffix;
  }

  // Give the same type the same ID across translation units. Use the
  // canonical type and the extra type information from `type_suffix`.
  // Return `0` if the type is absent or Clang cannot supply a USR.
  uint32_t type_id(QualType qt, TypeUse use = TypeUse::Fact) {
    if (qt.isNull())
      return 0;
    auto canonical = qt.getCanonicalType();
    llvm::SmallString<128> usr;
    if (index::generateUSRForType(canonical, ctx, usr))
      return 0;
    return label("type:" + usr.str().str() + type_suffix(canonical, use));
  }

  // Record the source range of a node with an existing ID. For example,
  // a function definition uses the ID of the function.
  template <class Node> void emit_location(uint32_t id, const Node *n) {
    ::emit_location(writer, ctx.getSourceManager(), ctx.getLangOpts(), id,
                    CharSourceRange::getTokenRange(n->getBeginLoc(), n->getEndLoc()));
  }

  // Record the source range of an expression and return the node ID.
  // A second visit to the expression uses the same ID.
  uint32_t emit_location_by_node_id(Expr *e) {
    uint32_t id = node_id(e);
    emit_location(id, e);
    return id;
  }

  // Record the source text of an expression on one line. Use the existing
  // expression ID so a query can find the text from the expression.
  void emit_expr_text(uint32_t id, Expr *e) {
    SourceManager &sm = ctx.getSourceManager();
    llvm::StringRef raw =
        Lexer::getSourceText(CharSourceRange::getTokenRange(e->getSourceRange()), sm, ctx.getLangOpts());
    // A macro can combine tokens from different source positions. If the
    // macro adds parentheses around an argument, use the original argument
    // text when possible. Otherwise, print the AST with the argument
    // expressions in place of the parameters.
    std::string expanded;
    if (raw.empty() && (e->getBeginLoc().isMacroID() || e->getEndLoc().isMacroID())) {
      Expr *inner = e->IgnoreParens();
      if (inner != e && sm.isMacroArgExpansion(inner->getBeginLoc()))
        raw = Lexer::getSourceText(CharSourceRange::getTokenRange(inner->getSourceRange()), sm, ctx.getLangOpts());
      if (raw.empty()) {
        llvm::raw_string_ostream out(expanded);
        e->printPretty(out, nullptr, ctx.getPrintingPolicy());
        raw = expanded;
      }
    }
    if (raw.empty())
      return;

    // Replace tabs and line breaks with spaces. A row in `expr_text` must
    // stay on one line, with tabs only between columns.
    writer.row(Rel::expr_text, id, flatten_ws(raw), enc_func());
  }

  // Record the value as text when Clang can calculate the value.
  // A query can then compare values without parsing the source text.
  void emit_const_value(uint32_t id, Expr *e) {
    if (auto *sl = dyn_cast<StringLiteral>(e)) {
      std::string content;
      if (sl->getCharByteWidth() == 1) {
        content = sl->getString().str();
      } else {
        // For a wider string, keep ASCII code units and replace each
        // other code unit with `?`. Different strings can then have the
        // same text in `const_values`.
        for (unsigned i = 0; i < sl->getLength(); i++) {
          uint32_t cu = sl->getCodeUnit(i);
          content.push_back(cu < 0x80 ? static_cast<char>(cu) : '?');
        }
      }
      writer.constant(id, content, enc_func());
      return;
    }

    QualType t = e->getType();
    if (t.isNull())
      return;
    // C headers often define `NULL` as `((void *)0)`. Keep the value on the
    // pointer expression so a query can join the value to the assignment.
    if (t->isPointerType() || t->isNullPtrType()) {
      if (e->isNullPointerConstant(ctx, Expr::NPC_ValueDependentIsNotNull))
        writer.constant(id, "0", enc_func());
      return;
    }
    if (!t->isIntegralOrEnumerationType() && !t->isRealFloatingType())
      return;

    Expr::EvalResult res;
    if (e->EvaluateAsRValue(res, ctx)) {
      llvm::SmallString<32> buf;
      if (res.Val.isInt())
        res.Val.getInt().toString(buf, 10);
      else if (res.Val.isFloat())
        res.Val.getFloat().toString(buf);
      else
        return;
      writer.constant(id, buf.str(), enc_func());
    }
  }

  uint32_t emit_type(QualType qt) {
    if (qt.isNull())
      return 0;
    qt = qt.getCanonicalType();
    auto id = type_id(qt);
    if (!id)
      return 0;

    // Keep each qualifier on the type that the qualifier changes. For
    // example, in `const volatile int *restrict p;`, `restrict` applies to the
    // pointer. The recursive call records `const` and `volatile` on `int`. Clang
    // can also copy element qualifiers to the array type. Record each
    // qualifier once on the element at the end of the `Array` link.
    if (!qt->isArrayType()) {
      if (qt.isConstQualified())
        writer.row(Rel::type_qualifiers, id, "const");
      if (qt.isVolatileQualified())
        writer.row(Rel::type_qualifiers, id, "volatile");
      if (qt.isRestrictQualified())
        writer.row(Rel::type_qualifiers, id, "restrict");
    }

    // Link a qualified type to the type without the outer qualifiers.
    // For example, `derived_types` links `const int` to `int` with the qualifier
    // `const`. Record both types so a query can follow the link.
    if (qt.hasLocalQualifiers()) {
      if (uint32_t base_id = emit_type(qt.getUnqualifiedType()))
        writer.row(Rel::derived_types, id, qt.getQualifiers().getAsString(), base_id);
    }

    // Link each pointer type to the type of the object or function at the
    // other end of the pointer. For example, `int *` points to `int`.
    auto ptype = qt->getPointeeType();
    if (!ptype.isNull()) {
      // Repeat the operation for each level. For `char **`, the `types` table
      // must contain `char **`, `char *` and `char`.
      auto element_id = emit_type(ptype);
      if (element_id)
        writer.row(Rel::derived_types, id, type_kind(qt), element_id);
      // Measure the pointer itself. The size of the target can be unknown.
      auto sz = ctx.getTypeSizeInCharsIfKnown(qt);
      int64_t size = sz ? sz->getQuantity() : 0; // Use `0` if Clang cannot supply a size.
      int64_t align = sz ? ctx.getTypeAlignInChars(qt).getQuantity() : 0;
      writer.row(Rel::pointer_sizes, id, size, align);
    }

    // Link each array to the element type. For example, `int[3]` has element
    // type `int` and `char[]` has element type `char` even without a bound.
    if (auto atype = ctx.getAsArrayType(qt)) {
      auto element_id = emit_type(atype->getElementType());
      if (element_id)
        writer.row(Rel::derived_types, id, type_kind(qt), element_id);
      // For a constant bound, keep the element count as well as the byte size.
      if (auto const_array = dyn_cast<ConstantArrayType>(atype)) {
        auto sz = ctx.getTypeSizeInCharsIfKnown(qt);
        int64_t size = sz ? sz->getQuantity() : 0; // Use `0` if Clang cannot supply a size.
        int64_t align = sz ? ctx.getTypeAlignInChars(qt).getQuantity() : 0;
        writer.row(Rel::array_sizes, id, const_array->getSize().getZExtValue(), size, align);
      }
    }

    // A complex number has two components. For `_Complex double`, both
    // components have type `double`. The size includes both components.
    // The alignment can equal the alignment of one `double`.
    if (auto *complex_type = qt->getAs<ComplexType>()) {
      if (auto element = emit_type(complex_type->getElementType()))
        writer.row(Rel::derived_types, id, "Complex", element);
      if (!qt->isDependentType())
        writer.row(Rel::complex_sizes, id, ctx.getTypeSizeInChars(qt).getQuantity(),
                   ctx.getTypeAlignInChars(qt).getQuantity());
    }

    // Keep the element count separate from the storage size. For example,
    // a vector of three floats can occupy 16 bytes. The padding contributes
    // to `sizeof` but does not add a fourth element.
    if (auto *vector = qt->getAs<VectorType>()) {
      if (auto element = emit_type(vector->getElementType()))
        writer.row(Rel::derived_types, id, "Vector", element);
      if (!qt->isDependentType())
        writer.row(Rel::vector_sizes, id, vector->getNumElements(), ctx.getTypeSizeInChars(qt).getQuantity(),
                   ctx.getTypeAlignInChars(qt).getQuantity());
    }

    // Record the kind, size, sign and alignment of built-in types such
    // as `int`, `char` and `void`.
    if (const BuiltinType *bt = qt->getAs<BuiltinType>()) {
      auto sz = ctx.getTypeSizeInCharsIfKnown(qt);
      int64_t size = sz ? sz->getQuantity() : 0; // Use `0` for `void` or an unknown size.
      int64_t align = sz ? ctx.getTypeAlignInChars(qt).getQuantity() : 0;
      writer.row(Rel::builtin_types, id, builtin_kind(bt), size, type_sign(qt), align);
      // A scalable vector can hold more elements on a wider processor.
      // Keep the minimum count per vector separate from the number of
      // vectors in a tuple. The Arm counter type `svcount_t` has no elements.
      if (bt->isSizelessVectorType() && !bt->isSVECount()) {
        auto info = ctx.getBuiltinVectorTypeInfo(bt);
        writer.row(Rel::scalable_vectors, id, emit_type(info.ElementType), info.EC.getKnownMinValue(), info.NumVectors);
      }
    }

    // Record the kind of each `struct`, `class`, `union` and `enum`. A forward
    // declaration can identify the kind before the size is available.
    if (auto decl_type = qt->getAsTagDecl()) {
      writer.row(Rel::user_types, id, decl_kind(qt));
      if (auto sz = ctx.getTypeSizeInCharsIfKnown(qt))
        writer.row(Rel::user_type_sizes, id, sz->getQuantity(), ctx.getTypeAlignInChars(qt).getQuantity());
    }

    // Record the return type even if a function type has no prototype.
    // For a prototype such as `int(int, char)`, keep `int` and `char` in parameter
    // order. In C before C23, `void()` supplies no parameter types.
    if (qt->isFunctionType()) {
      if (auto ft = qt->getAs<FunctionType>()) {
        auto ret_id = emit_type(ft->getReturnType());
        if (ret_id)
          writer.row(Rel::func_ret_types, id, ret_id);
        if (auto fpt = dyn_cast<FunctionProtoType>(ft)) {
          if (fpt->isVariadic())
            writer.row(Rel::func_variadic_types, id);
          unsigned i = 0;
          for (QualType param : fpt->getParamTypes()) {
            auto param_id = emit_type(param);
            if (param_id)
              writer.row(Rel::func_param_types, id, i, param_id);
            i++;
          }
        }
      }
    }

    writer.row(Rel::types, id, flatten_ws(qt.getAsString()));
    return id;
  }

  // Keep the type spelling that Clang prints when it differs from
  // the canonical type. In `typedef int Count; Count n;`, `written_type`
  // can give `"Count"` for `n` even though its type ID refers to `int`.
  void emit_written_type(uint32_t id, QualType qt) {
    if (qt.isNull())
      return;
    std::string written = flatten_ws(qt.getAsString());
    if (written != flatten_ws(qt.getCanonicalType().getAsString()))
      writer.row(Rel::written_type, id, written);
  }

  // Read the value of an attribute argument so a query can compare
  // the value with the source text. For example, with `#define FMT 1`,
  // `format(printf, FMT, 2)` has value `1` for its second argument.
  // Read the value from the attribute even if the expanded tokens have
  // no single source range.
  void emit_attribute_values(uint32_t id, const Attr *a) {
    auto integer = [&](unsigned pos, int value) {
      writer.row(Rel::attribute_arg_constants, id, pos, "Integer", std::to_string(value));
    };
    if (auto *format = dyn_cast<FormatAttr>(a)) {
      writer.row(Rel::attribute_arg_names, id, 0, format->getType()->getName().str());
      integer(1, format->getFormatIdx());
      integer(2, format->getFirstArg());
    } else if (auto *cleanup = dyn_cast<CleanupAttr>(a)) {
      writer.row(Rel::attribute_arg_names, id, 0, cleanup->getFunctionDecl()->getNameAsString());
    } else if (auto *nonnull = dyn_cast<NonNullAttr>(a)) {
      // Clang sorts the parameter indexes in `nonnull`. In `nonnull(3, 1)`,
      // the first argument in the source is `3`. Using the sorted order would
      // associate the value `1` with the text `3`.
      for (auto index : nonnull->args())
        writer.row(Rel::nonnull_params, id, index.getSourceIndex());
    } else if (auto *size = dyn_cast<AllocSizeAttr>(a)) {
      integer(0, size->getElemSizeParam().getSourceIndex());
      if (auto count = size->getNumElemsParam(); count.isValid())
        integer(1, count.getSourceIndex());
    } else if (auto *section = dyn_cast<SectionAttr>(a)) {
      writer.row(Rel::attribute_arg_constants, id, 0, "String", flatten_ws(section->getName()));
    } else if (auto *alias = dyn_cast<AliasAttr>(a)) {
      writer.row(Rel::attribute_arg_constants, id, 0, "String", flatten_ws(alias->getAliasee()));
    } else if (auto [type, position] = attribute_type(a); type) {
      type_operands(id, type->getTypeLoc());
      if (auto tid = emit_type(type->getType()))
        writer.row(Rel::attribute_arg_types, id, position, tid);
    } else if (auto *alignment = dyn_cast<AlignedAttr>(a)) {
      // Distinguish a type from an expression in an alignment attribute.
      // `_Alignas(double)` names a type. For `aligned(sizeof(double))`,
      // link the attribute to its expression in `attribute_arg_exprs`. A query can
      // then use `const_values` to find the size that Clang calculated.
      if (alignment->isAlignmentExpr()) {
        if (auto *expr = alignment->getAlignmentExpr()) {
          expression_owner(id, expr, "Alignment");
          writer.row(Rel::attribute_arg_exprs, id, 0, node_id(expr));
        }
      }
    }
  }

  // Record an explicit declaration or statement attribute so a query
  // can find its owner, source text and arguments.
  void emit_attr(uint32_t id, const Attr *a) {
    if (a->isImplicit())
      return;
    const IdentifierInfo *name = a->getAttrName();
    if (!name)
      return;

    llvm::StringRef text =
        Lexer::getSourceText(CharSourceRange::getTokenRange(a->getRange()), ctx.getSourceManager(), ctx.getLangOpts());
    uint32_t attr_id = node_id(a);
    writer.row(Rel::attributes, attr_id, id, name->getName().str(), flatten_ws(text));
    if (a->getRange().isValid())
      tracer.emit_location(attr_id, a->getRange());
    tracer.attribute_dependencies(a->getRange(), [&](uint32_t use, const char *kind) {
      writer.row(Rel::macro_dependencies, attr_id, use, kind);
    });

    emit_attribute_values(attr_id, a);

    // Split the attribute arguments only at commas in the outer list.
    // For example, `section("a,b")` contains one string argument. Keep the
    // text between the delimiters. Add a NUL byte after the text for
    // the raw lexer.
    if (!text.contains('('))
      return;
    std::string source = text.str();
    auto begin = source.c_str();
    // The raw lexer needs a file position even when a macro argument
    // supplies the attribute. Map the attribute location to its file.
    auto file_loc = ctx.getSourceManager().getFileLoc(a->getLocation());
    Lexer lexer(file_loc, ctx.getLangOpts(), begin, begin, begin + source.size());
    unsigned depth = 0, pos = 0;
    size_t start = 0;
    // Find the start of the attribute value. In `message="x=y"`, only the
    // first equals sign introduces the value. Other attributes can contain
    // ordinary assignment expressions.
    bool named = isa<AvailabilityAttr, ExternalSourceSymbolAttr>(a);
    unsigned arg_tokens = 0;
    StringRef label;
    Token tok;
    for (;;) {
      lexer.LexFromRawLexer(tok);
      if (tok.is(tok::eof))
        break;
      if (named && depth == 1) {
        if (arg_tokens == 0 && tok.is(tok::raw_identifier))
          label = tok.getRawIdentifier();
        if (arg_tokens == 1 && tok.is(tok::equal) && !label.empty())
          writer.row(Rel::attribute_arg_labels, attr_id, pos, flatten_ws(label));
        ++arg_tokens;
      }
      size_t end = lexer.getBufferLocation() - begin;
      if (tok.isOneOf(tok::l_paren, tok::l_square, tok::l_brace)) {
        if (++depth == 1)
          start = end;
        continue;
      }
      bool close = tok.isOneOf(tok::r_paren, tok::r_square, tok::r_brace);
      if (depth == 1 && (close || tok.is(tok::comma))) {
        auto arg = text.slice(start, end - tok.getLength()).trim();
        if (!arg.empty())
          writer.row(Rel::attribute_args, attr_id, pos++, flatten_ws(arg));
        arg_tokens = 0;
        label = {};
        start = end;
      }
      if (close && (!depth || --depth == 0))
        break;
    }
  }

  void emit_attributes(uint32_t id, const Decl *d) {
    if (!d->hasAttrs())
      return;
    for (const Attr *a : d->attrs()) {
      // An earlier project declaration supplies the explicit attributes
      // of a function or variable. Keep inherited attributes from outside
      // the project because the visitor can skip the earlier declaration.
      // For a tag, the visitor processes attributes on the definition.
      // Keep alignment inherited from a forward declaration too.
      if (a->isInherited() && !isa<TagDecl>(d) && in_project(a->getLocation(), ctx.getSourceManager()))
        continue;
      emit_attr(id, a);
    }
  }

  // Check whether a comment can describe a field or enumerator.
  // Allow intervening attributes. For a trailing comment, also allow
  // a final comma or, for a field, a final semicolon.
  //
  // For example, consider a field with a type attribute.
  //
  //   `int v __attribute__((vector_size(16))); ///< lanes`
  //
  // Clang can end the field range before the attribute and omit the
  // `Attr` node. Read to the end of the attribute list. Ignore comments
  // and commas inside the arguments. The trailing comment can then
  // describe `v`.
  bool member_gap(FileID file, StringRef buf, unsigned start, unsigned stop, bool trailing, bool field) {
    auto &sm = ctx.getSourceManager();
    Lexer lexer(sm.getLocForStartOfFile(file), ctx.getLangOpts(), buf.begin(), buf.begin() + start, buf.end());
    Token tok;
    auto next = [&]() {
      lexer.LexFromRawLexer(tok);
      return !tok.is(tok::eof) && sm.getFileOffset(tok.getLocation()) < stop;
    };
    while (next()) {
      if (trailing && (tok.is(tok::comma) || (field && tok.is(tok::semi))))
        return !next();
      auto close = tok::r_square;
      if (tok.is(tok::raw_identifier)) {
        // A macro can supply a type attribute. With
        // `#define VEC(n) __attribute__((vector_size(n)))`, `VEC(16)` can
        // set the vector size without a separate `Attr` node. Skip the
        // whole invocation when checking the gap before the comment.
        auto end = tracer.attribute_macro_end(tok.getLocation());
        if (end.isValid()) {
          while (tok.getLocation() != end)
            if (!next())
              return false;
          continue;
        }
        auto word = tok.getRawIdentifier();
        if (word != "__attribute__" && word != "__attribute" && word != "__declspec")
          return false;
        if (!next() || !tok.is(tok::l_paren))
          return false;
        close = tok::r_paren;
      } else if (!tok.is(tok::l_square))
        return false;
      auto open = tok.getKind();
      unsigned depth = 1;
      while (depth) {
        if (!next())
          return false;
        if (tok.is(open))
          ++depth;
        else if (tok.is(close))
          --depth;
      }
    }
    return true;
  }

  // Select the documentation comment for a field or enumerator.
  // A trailing comment can follow several members on one line. For
  // example, in `enum E { A, B }; ///< docs for E`, the closing brace
  // separates the comment from `A` and `B`. The comment describes `E`.
  const RawComment *member_comment(const Decl *d) {
    auto &sm = ctx.getSourceManager();
    auto begin = sm.getExpansionLoc(d->getBeginLoc());
    auto end = last_character(sm, ctx.getLangOpts(), CharSourceRange::getTokenRange(d->getSourceRange()));
    if (begin.isInvalid() || end.isInvalid() || !sm.isWrittenInSameFile(begin, end))
      return nullptr;
    auto [file, first] = sm.getDecomposedLoc(begin);
    auto *comments = ctx.Comments.getCommentsInFile(file);
    auto buf = sm.getBufferDataOrNone(file);
    if (!comments || !buf)
      return nullptr;

    bool first_member = documented_starts.insert({d->getDeclContext(), begin}).second;
    unsigned after = sm.getFileOffset(end) + 1;
    auto next = comments->lower_bound(after);
    while (next != comments->end() && !next->second->isDocumentation())
      ++next;
    if (next != comments->end() && next->second->isTrailingComment() &&
        sm.getSpellingLineNumber(end) == sm.getSpellingLineNumber(next->second->getBeginLoc())) {
      // If a declaration ends in a macro, use the end of the invocation.
      // With `#define ATTR __attribute__((aligned(8)))`, start the search
      // for a comment in `int x ATTR;` after `ATTR`.
      for (auto *attr : d->attrs()) {
        if (!attr->getLocation().isMacroID())
          continue;
        auto last = last_character(sm, ctx.getLangOpts(), CharSourceRange::getTokenRange(attr->getRange()));
        if (last.isValid() && sm.isWrittenInSameFile(begin, last))
          after = std::max(after, sm.getFileOffset(last) + 1);
      }
      if (after <= next->first && member_gap(file, *buf, after, next->first, true, isa<FieldDecl>(d)))
        return next->second;
    }

    // Several fields can share a type. In `int x, y;` both ranges start at
    // `int`. A leading comment describes `x`. A trailing comment can describe `y`.
    auto prev = comments->lower_bound(first);
    while (prev != comments->begin() && !std::prev(prev)->second->isDocumentation())
      --prev;
    if (prev == comments->begin() || !first_member)
      return nullptr;
    auto *doc = std::prev(prev)->second;
    if (!doc->isDocumentation() || doc->isTrailingComment() ||
        !member_gap(file, *buf, sm.getFileOffset(doc->getEndLoc()), first, false, false))
      return nullptr;
    return doc;
  }

  // Remember which declarations already have a leading comment.
  // For `/** first */ int a, b;`, only `a` can claim the comment.
  llvm::DenseSet<std::pair<const DeclContext *, SourceLocation>> documented_starts;

  // Link each documentation comment to the entity that the declaration
  // introduces. Leave the entity without a link if no comment applies.
  void emit_comment_binding(uint32_t entity_id, const Decl *d) {
    const RawComment *rc = isa<EnumConstantDecl, FieldDecl>(d) ? member_comment(d) : ctx.getRawCommentForAnyRedecl(d);
    if (rc)
      tracer.bind_comment(rc->getSourceRange(), entity_id);
  }

  // Check the declarations and values a function uses before reusing
  // its facts. Clang uses `ODRHash` to compare definitions. For example,
  // `return K;` can have the same hash in two builds. A build option can
  // change the value of `K` or select a different declaration. Include
  // those differences in the reuse key.
  class Dependencies : public ConstDynamicRecursiveASTVisitor {
    FactVisitor &visitor;
    ODRHash &hash;
    const Decl *type_owner = nullptr;
    TypeLoc written_root;

  public:
    Dependencies(FactVisitor &visitor, ODRHash &hash) : visitor(visitor), hash(hash) {}

    llvm::FoldingSetNodeID sites;

    // A type in a cast or `sizeof` can span several parameter lists.
    // Use the same chain as the main visit to identify their owners.
    bool TraverseTypeLoc(TypeLoc loc, bool traverse_qualifier = true) override {
      llvm::SaveAndRestore chain(written_root, type_chain_root(written_root, loc));
      if (auto child = visitor.attributed_child(loc))
        return VisitTypeLoc(loc) && (!*child || TraverseTypeLoc(*child));
      return ConstDynamicRecursiveASTVisitor::TraverseTypeLoc(loc, traverse_qualifier);
    }

    // Apply the same exclusion as `VisitTypeLoc` in the main visit.
    // In `int a = N, *b;` with `#define N 1`, the pointer type spans
    // the initializer of `a`. Changing `N` must not duplicate `b`.
    bool TraverseDecl(const Decl *decl) override {
      auto previous = type_owner;
      type_owner = decl;
      bool ok = written_implicit_field(decl) ? TraverseFieldDecl(cast<FieldDecl>(decl))
                                             : ConstDynamicRecursiveASTVisitor::TraverseDecl(decl);
      type_owner = previous;
      return ok;
    }

    // Keep an interior expansion in the reuse key. Two headers can
    // both specify `#define SEP ,`. In `f(a SEP b)`, reusing the call
    // across builds would link the comma to the wrong definition.
    void add_macro_sources(SourceRange range, SourceRange skip = {}, SourceLocation delimiter = {},
                           bool statement_or_decl = false) {
      visitor.tracer.macro_dependencies(
          range, skip,
          [&](uint32_t use, const char *kind) {
            sites.AddInteger(use);
            sites.AddString(kind);
          },
          delimiter, statement_or_decl);
    }

    void add_span(SourceRange range) {
      // Include the source position. The `#if` and `#else` branches can contain
      // the same code on different lines.
      const auto &sm = visitor.ctx.getSourceManager();
      for (auto loc : {range.getBegin(), range.getEnd()}) {
        auto pl = sm.getPresumedLoc(loc);
        if (pl.isValid()) {
          // Two commands can spell the same include directory as a
          // relative path and an absolute path. Normalize each file name
          // once so both commands can share the declaration.
          auto [entry, first] = visitor.source_paths.try_emplace(pl.getFilename());
          if (first)
            entry->second = visitor.absolute_name(pl.getFilename());
          sites.AddString(entry->second);
          sites.AddInteger(pl.getLine());
          sites.AddInteger(pl.getColumn());
        }
      }
    }

    void add_attributes(const Decl *decl) {
      if (const auto *fn = dyn_cast<FunctionDecl>(decl)) {
        // A shared header can declare `static int f(int);`. Each source file can
        // define a separate `f`. Keep a prototype for each definition.
        if (fn->getFormalLinkage() == Linkage::Internal)
          sites.AddInteger(visitor.usr_id(fn));
        sites.AddInteger(static_cast<unsigned>(fn->getStorageClass()));
        sites.AddBoolean(fn->isInlineSpecified());
        sites.AddBoolean(written_noreturn(fn));
        sites.AddBoolean(fn->isNoReturn());
        sites.AddBoolean(fn->hasWrittenPrototype());
        sites.AddBoolean(fn->hasInheritedPrototype());
        // Include the return type spelling in the key for declaration reuse.
        // The same header can use `_Bool` in C17 and `bool` in C23.
        sites.AddString(visitor.return_spelling(fn->getDeclaredReturnType()));
      }
      // A macro can add or remove `extern` at the same position. Include the
      // storage class because the variable ID and type can stay the same.
      if (auto *var = dyn_cast<VarDecl>(decl))
        sites.AddInteger(static_cast<unsigned>(var->getStorageClass()));
      for (auto *attr : decl->attrs()) {
        visitor.tracer.attribute_dependencies(attr->getRange(), [&](uint32_t use, const char *kind) {
          sites.AddInteger(use);
          sites.AddString(kind);
        });
        sites.AddInteger(static_cast<unsigned>(attr->getKind()));
        std::string text;
        llvm::raw_string_ostream out(text);
        attr->printPretty(out, visitor.ctx.getPrintingPolicy());
        sites.AddString(text);
      }
    }

    bool VisitDecl(const Decl *decl) override {
      if (auto *tag = dyn_cast<TagDecl>(decl)) {
        // A build option can add a variable after the closing brace
        // without changing the source range of the tag itself. Compile
        // `struct S { int n; } NAME;` with `-DNAME=` and with `-DNAME=x`.
        // Only the first build gives a standalone tag.
        sites.AddBoolean(standalone_tag(tag));
        // A macro can define two identical records at the same invocation.
        // Keep both declarations when the records have different type IDs.
        if (auto position = visitor.tag_position(tag->getCanonicalDecl()); !position.empty())
          sites.AddString(position);
        // With `-fpack-struct=1`, the only field in `struct S { int n; };`
        // still starts at byte zero. The alignment of `S` can change even
        // when all field positions stay the same.
        if (auto *rd = dyn_cast<RecordDecl>(tag); rd && visitor.has_record_layout(rd)) {
          QualType type = visitor.ctx.getCanonicalTagType(rd);
          sites.AddInteger(visitor.ctx.getTypeSizeInChars(type).getQuantity());
          sites.AddInteger(visitor.ctx.getTypeAlignInChars(type).getQuantity());
          // The language standard can change the properties of a record
          // without changing its size. For example, `class S { int n; };`
          // is plain old data in C++11. In C++98 the private field
          // excludes `S`. Give the two definitions different IDs.
          sites.AddBoolean(type.isPODType(visitor.ctx));
          sites.AddBoolean(type->isStandardLayoutType());
        }
        auto it = visitor.decl_index.scopes.find(tag);
        sites.AddString(it == visitor.decl_index.scopes.end() ? type_scope(tag) : it->second);
        // A macro can change the name of the enclosing function while
        // the tag in a callback parameter stays at the same position.
        if (auto *fn = visitor.type_function(tag))
          sites.AddInteger(visitor.usr_id(fn));
      }
      if (!visitor.ctx.getLangOpts().CPlusPlus) {
        auto range = visitor.decl_index.declaration_range(decl);
        add_macro_sources(range, visitor.decl_index.earlier_declarators.lookup(decl),
                          visitor.declaration_delimiter(decl, range), true);
      }
      add_span(decl->getSourceRange());
      // An inferred type can change with the target even when the
      // declaration has no written type to visit. In C23, compile
      // `auto n = 0x100000000;` on x86 Linux with `-m32` and `-m64`.
      // The first target selects `long long` and the second selects `long`.
      if (auto *value = dyn_cast<ValueDecl>(decl); value && !value->getType().isNull())
        sites.AddInteger(visitor.type_id(value->getType()));
      // Include the position of each name before reusing a declaration.
      // A conditional directive can move a parameter name to another
      // line without moving the type or array bound. A macro can move
      // the name to another column. For example, `DECLARE(x, x)` gives
      // the same name with `#define DECLARE(a, b) int a` and with
      // `#define DECLARE(a, b) int b`. Each command needs its own column.
      if (auto *named = dyn_cast<NamedDecl>(decl); named && named->getIdentifier() && named->getLocation().isValid()) {
        auto loc = visitor.name_position(named->getLocation());
        sites.AddString(visitor.source_site(loc));
        sites.AddBoolean(loc.isMacroID());
      }
      if (auto *fd = dyn_cast<FunctionDecl>(decl))
        if (auto *alias = visitor.function_alias(fd))
          sites.AddInteger(visitor.alias_id(alias));
      // Keep the name of a parameter in a prototype. A macro can change the
      // name without changing the type.
      if (auto *param = dyn_cast<ParmVarDecl>(decl))
        sites.AddString(param->getName());
      add_attributes(decl);
      if (const auto *ed = dyn_cast<EnumDecl>(decl); ed && ed->isCompleteDefinition())
        sites.AddInteger(visitor.enum_definition_id(ed));
      return true;
    }

    bool VisitStmt(const Stmt *stmt) override {
      // Include the ID of each macro use. Two commands can expand different
      // macros to the same value.
      if (auto use = visitor.generating_macro(stmt))
        sites.AddInteger(use);
      if (auto *expr = dyn_cast<Expr>(stmt))
        visitor.macro_tokens(expr, [&](uint32_t use) { sites.AddInteger(use); });
      visitor.statement_dependencies(stmt, [&](uint32_t use, const char *kind) {
        sites.AddInteger(use);
        sites.AddString(kind);
      });
      add_span(stmt->getSourceRange());
      return true;
    }

    bool VisitDeclRefExpr(const DeclRefExpr *ref) override {
      auto *decl = ref->getDecl();
      // Block and callback parameter IDs are local to the current
      // tree. Use the parameter position in the source to compare
      // repeated builds.
      if (auto *param = dyn_cast<ParmVarDecl>(decl);
          param && (callback_parameter(param) || isa<BlockDecl>(param->getDeclContext())))
        add_span(decl->getSourceRange());
      else
        sites.AddInteger(visitor.usr_id(decl));
      add_attributes(decl);
      if (auto *constant = dyn_cast<EnumConstantDecl>(decl))
        hash.AddStructuralValue(APValue(constant->getInitVal()));
      return true;
    }

    // Include the field layout. A packing option can change offsets even
    // if the record declaration and member expressions have identical text.
    bool VisitFieldDecl(const FieldDecl *field) override {
      sites.AddInteger(visitor.usr_id(field));
      return true;
    }

    bool VisitMemberExpr(const MemberExpr *ref) override {
      if (isa<FieldDecl, EnumConstantDecl>(ref->getMemberDecl()))
        sites.AddInteger(visitor.usr_id(ref->getMemberDecl()));
      if (auto *field = dyn_cast<FieldDecl>(ref->getMemberDecl()); field && field->getIdentifier())
        add_macro_sources(ref->getMemberLoc());
      return true;
    }

    // Check the fields and array elements of an aggregate before reusing
    // an initializer that omits inner braces. For example, a build option
    // can change the order of the fields in `Pair`.
    //
    //   `struct Pair { int a, b; };`
    //   `struct Outer { struct Pair obj; } x = {1, 2};`
    //
    // With `struct Pair { int b, a; };` instead, the declaration of `Outer`
    // and the initializer stay the same. The value `1` now goes to `b`
    // and `2` goes to `a`. Keep the two sets of field links separate.
    llvm::SmallPtrSet<const RecordDecl *, 8> init_records;

    void add_init_fields(QualType type) {
      if (type.isNull())
        return;
      while (auto *array = visitor.ctx.getAsArrayType(type)) {
        hash.AddQualType(type.getCanonicalType());
        type = array->getElementType();
      }
      const auto *record = type->getAsRecordDecl();
      if (!record || !init_records.insert(record).second)
        return;
      for (const auto *field : record->fields()) {
        sites.AddInteger(visitor.usr_id(field));
        hash.AddQualType(field->getType().getCanonicalType());
        add_init_fields(field->getType());
      }
    }

    bool VisitInitListExpr(const InitListExpr *list) override {
      add_init_fields(list->getType());
      return true;
    }

    // Include the identity of the selected field. Two `union` members can
    // have the same offset. A `-D` option can select a different member.
    bool VisitOffsetOfExpr(const OffsetOfExpr *expr) override {
      for (unsigned i = 0; i < expr->getNumComponents(); ++i) {
        const auto &part = expr->getComponent(i);
        if (part.getKind() == OffsetOfNode::Field) {
          sites.AddInteger(visitor.usr_id(part.getField()));
          if (part.getField()->getDeclName())
            add_macro_sources(part.getEndLoc());
        }
      }
      return true;
    }

    bool VisitExpr(const Expr *expr) override {
      auto type = expr->getType();
      if (type.isNull())
        return true;
      hash.AddQualType(type.getCanonicalType());
      sites.AddString(visitor.type_suffix(type.getCanonicalType()));
      // Check values that depend on the enclosing declaration or target.
      // The structural hash already covers the operators. Evaluating every
      // operator again would repeat work for long macro expansions.
      if (!isa<DeclRefExpr, UnaryExprOrTypeTraitExpr, OffsetOfExpr>(expr))
        return true;
      if (!expr->isValueDependent() && !expr->isTypeDependent() &&
          (type->isIntegralOrEnumerationType() || type->isRealFloatingType())) {
        Expr::EvalResult result;
        bool folded = expr->EvaluateAsRValue(result, visitor.ctx) && (result.Val.isInt() || result.Val.isFloat());
        hash.AddBoolean(folded);
        if (folded)
          hash.AddStructuralValue(result.Val);
      }
      return true;
    }

    // Include the written destination type in the reuse key too.
    // Two aliases for one vector type can have different declarations.
    bool VisitConvertVectorExpr(const ConvertVectorExpr *expr) override {
      auto *info = expr->getTypeSourceInfo();
      return !info || TraverseTypeLoc(info->getTypeLoc());
    }

    bool VisitTypeLoc(TypeLoc loc) override {
      if (!loc.isNull()) {
        // A C++ visit to a shared header cannot supply the links
        // from the written types to their C declarations.
        sites.AddBoolean(visitor.ctx.getLangOpts().CPlusPlus);
        // Two branches of `#if` can each supply `int` in `extern int x;`.
        // The variable keeps its ID. Its type mention must point to the
        // line that the current command selected.
        auto range = visitor.type_range(loc);
        visitor.type_macro_dependencies(loc, range, type_owner, written_root, [&](uint32_t use, const char *kind) {
          sites.AddInteger(use);
          sites.AddString(kind);
        });
        add_span(range);
        // Check the original array bound. Two commands can give `N`
        // different values in `void f(int a[N]);`. The adjusted parameter
        // type is `int *` in both cases. Keep the two bounds separate.
        if (auto array = loc.getAs<ArrayTypeLoc>()) {
          sites.AddInteger(static_cast<unsigned>(array.getTypePtr()->getSizeModifier()));
          if (auto *bound = array.getSizeExpr())
            hash.AddStmt(bound);
        }
        if (auto alias = loc.getAs<TypedefTypeLoc>())
          sites.AddInteger(visitor.alias_id(alias.getTypePtr()->getDecl()));
        if (auto vector = loc.getAs<VectorTypeLoc>(); vector && !visitor.ctx.getLangOpts().CPlusPlus)
          if (!TraverseTypeLoc(visitor.vector_element(vector)))
            return false;
        // Keep the operator name for `typeof` and `typeof_unqual`. A macro can
        // select either operator at the same position. If `x` has no qualifiers,
        // both `typeof(x)` and `typeof_unqual(x)` give the same type.
        if (auto t = loc.getAs<TypeOfExprTypeLoc>())
          sites.AddBoolean(t.getTypePtr()->getKind() == TypeOfKind::Unqualified);
        if (auto t = loc.getAs<TypeOfTypeLoc>())
          sites.AddBoolean(t.getTypePtr()->getKind() == TypeOfKind::Unqualified);
        hash.AddQualType(loc.getType().getCanonicalType());
        sites.AddString(visitor.type_suffix(loc.getType().getCanonicalType()));
      }
      return true;
    }
  };

  // Keep the IDs of a shared type expression in every compilation.
  // In `typeof(sizeof(int)) a = N, b;`, the visit to `a` allocates
  // the IDs for `sizeof` and `int`. If `N` changes, reusing only `b`
  // would point to the old expression. Reuse the group when all its
  // declarations match. Keep other declarations independent.
  std::string declaration_key(const Decl *decl) {
    auto key = decl_key(decl);
    auto it = decl_index.shared_types.find(decl->getBeginLoc());
    if (key.empty() || it == decl_index.shared_types.end())
      return key;
    auto &group = it->second;
    if (group.key.empty()) {
      llvm::FoldingSetNodeID members;
      for (auto *member : group.declarations) {
        // A missing source position prevents reuse. No member can
        // reuse the shared expression if another must visit it again.
        auto member_key = decl_key(member);
        if (member_key.empty())
          return "";
        members.AddString(member_key);
      }
      group.key = ":shared:" + std::to_string(members.ComputeHash());
    }
    return key + group.key;
  }

  // Decide when a later compilation can reuse facts for a declaration.
  // Return an empty key if the visitor must read the declaration again.
  //
  // A header can contain a prototype and a definition of one function.
  // Both declarations have the same USR. A key with only the USR would
  // cause the visitor to skip the definition after reading the prototype.
  //
  // Use the declaration kind to distinguish different declarations that
  // a macro can produce at one position. Include the USR for a named
  // entity. Keep the source position to separate a prototype from its
  // definition and to identify an unnamed declaration such as a static
  // assertion.
  //
  // Different `-D` options can change the code on one header line. Use
  // `ODRHash` for the structure of the declaration. For example, a variable
  // contributes the type and the initializer, if present. Identical
  // structures give the same hash. A match alone cannot establish
  // that two declarations have the same meaning. The key also includes
  // a hash of the dependencies and their positions. A collision in
  // both hashes can still hide a difference at the same name and position.
  std::string decl_key(const Decl *d) {
    ODRHash hash;
    const char *kind;
    if (const auto *fd = dyn_cast<FunctionDecl>(d)) {
      kind = "fn";
      hash.AddFunctionDecl(fd);
    } else if (const auto *vd = dyn_cast<VarDecl>(d)) {
      if (isa<ParmVarDecl>(vd) || !vd->hasGlobalStorage())
        return "";
      kind = "var";
      hash.AddQualType(vd->getType());
      if (vd->hasInit())
        hash.AddStmt(vd->getInit());
    } else if (const auto *rd = dyn_cast<RecordDecl>(d)) {
      // Only a complete definition has fields. Skip the key for a forward
      // declaration. For a definition, include each field type even when
      // a macro such as `MAX_SIZE` in `BYTE b[MAX_SIZE];` expands to thousands
      // of nodes. A change to the bound can change the layout.
      if (!rd->isCompleteDefinition())
        return "";
      kind = "record";
      hash.AddRecordDecl(rd);
    } else if (const auto *ed = dyn_cast<EnumDecl>(d)) {
      if (!ed->isCompleteDefinition())
        return "";
      kind = "enum";
      hash.AddEnumDecl(ed);
    } else if (const auto *td = dyn_cast<TypedefNameDecl>(d)) {
      kind = "typedef";
      hash.AddQualType(td->getUnderlyingType());
    } else if (const auto *sa = dyn_cast<StaticAssertDecl>(d)) {
      // A static assertion has no name. For example, identify
      // `_Static_assert(sizeof(int) >= 2, "int too small");` by the
      // source position and the condition.
      kind = "assert";
      hash.AddStmt(sa->getAssertExpr());
    } else if (const auto *cd = dyn_cast<ConceptDecl>(d)) {
      kind = "concept";
      hash.AddStmt(cd->getConstraintExpr());
    } else if (const auto *fa = dyn_cast<FileScopeAsmDecl>(d)) {
      kind = "asm";
      hash.AddStmt(fa->getAsmStringExpr());
    } else {
      return "";
    }

    Dependencies deps(*this, hash);
    // With `#define TWICE(x) extern int x; extern int x;`, both
    // declarations in `TWICE(n)` have the same name and type. Keep
    // each name's position in the expansion to retain both type uses.
    if (d->getLocation().isMacroID() && !ctx.getLangOpts().CPlusPlus)
      deps.sites.AddString(macro_position(d->getLocation()));
    deps.TraverseDecl(d);

    // Include the USR for a named declaration. Use the kind and position
    // to distinguish declarations without names.
    llvm::SmallString<128> usr;
    if (const auto *nd = dyn_cast<NamedDecl>(d))
      index::generateUSRForDecl(nd, usr);

    std::string where = source_site(d->getLocation());
    if (where.empty())
      return "";
    return std::string(kind) + ":" + usr.str().str() + "@" + where + "#" + std::to_string(hash.CalculateHash()) + ":" +
           std::to_string(deps.sites.ComputeHash());
  }

  // Resolve a file name to the absolute path that `emit_location` uses.
  // A header can have a different relative path in each build directory.
  std::string absolute_name(StringRef name) const {
    llvm::SmallString<256> path(name);
    ctx.getSourceManager().getFileManager().makeAbsolutePath(path);
    return std::filesystem::path(std::string(path)).lexically_normal().string();
  }

  std::string source_site(SourceLocation loc) const {
    SourceManager &sm = ctx.getSourceManager();
    PresumedLoc pl = sm.getPresumedLoc(loc);
    if (pl.isInvalid())
      return "";
    return absolute_name(pl.getFilename()) + ":" + std::to_string(pl.getLine()) + ":" + std::to_string(pl.getColumn());
  }

  ASTContext &ctx;
  PPTracer &tracer;
  FactWriter &writer;
  DeclarationIndex decl_index{ctx.getSourceManager(), tracer};
  const Decl *type_owner = nullptr;
  TypeLoc written_root;
  llvm::DenseMap<const Decl *, TypeLoc> declaration_types;
  std::unique_ptr<IdentifierTable> parameter_names;
  std::unique_ptr<TypeNameParser> type_parser;
  llvm::DenseMap<SourceLocation, TypeSourceInfo *> restored_typeofs;
  llvm::DenseMap<SourceLocation, uint32_t> callback_parameter_ids;
  llvm::DenseMap<std::pair<uint32_t, unsigned>, uint32_t> type_use_ids;
  struct TypePath {
    uint32_t declaration = 0;
    uint32_t attribute = 0;
    unsigned argument = 0;
    uint32_t parent = 0;
    unsigned position = 0;
    llvm::ArrayRef<ParmVarDecl *> params;
  } type_path;
  llvm::DenseSet<const TagDecl *> repeated_tags;
  const FunctionDecl *current_function = nullptr;
  const LambdaExpr *pending_lambda = nullptr;
  struct NameScope {
    const Decl *body = nullptr;
    uint32_t function = 0;
  } name_scope;
  struct InferredVariable {
    TypeLoc placeholder;
    uint32_t declaration = 0;
  } inferred_variable;
  struct TypeOperand {
    const Expr *expr = nullptr;
    unsigned position = 0;
    TypeLoc root;
  } type_operand;
  const Stmt *current_block = nullptr;
  uint32_t current_function_id = 0;
  std::unordered_map<const void *, uint32_t> node_ids;
  std::unordered_map<const TypedefNameDecl *, uint32_t> aliases;
  std::unordered_set<uint32_t> emitted_aliases;
  llvm::SmallPtrSet<const FunctionDecl *, 32> emitted_functions;
  llvm::SmallPtrSet<const EnumDecl *, 8> referenced_enums;
  llvm::DenseMap<const RecordDecl *, bool> pending_layouts;
  llvm::DenseMap<const FieldDecl *, uint32_t> field_ids;
  std::unordered_map<const EnumDecl *, uint32_t> enum_ids;
  std::unordered_map<std::string, std::string> source_paths;
  // Keep one cache for each `TypeUse` value. Update the array size
  // if a new value needs a different key.
  std::unordered_map<const void *, std::string> type_suffixes[3];
  std::vector<const Stmt *> loops_switches;
};
