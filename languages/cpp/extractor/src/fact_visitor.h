// FactVisitor: walks a translation unit's Clang AST and emits the facts.
#pragma once

#include "fact_writer.h"
#include "pp_tracer.h"
#include "util.h"

#include "clang/AST/ASTContext.h"
#include "clang/AST/DynamicRecursiveASTVisitor.h"
#include "clang/AST/Mangle.h"
#include "clang/AST/ODRHash.h"
#include "clang/AST/RecursiveASTVisitor.h"
#include "clang/Analysis/CFG.h"
#include "clang/Basic/Builtins.h"
#include "clang/Basic/SourceManager.h"
#include "clang/Index/USRGeneration.h"
#include "clang/Lex/Lexer.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/FoldingSet.h"
#include "llvm/ADT/SmallPtrSet.h"
#include "llvm/ADT/SmallString.h"
#include "llvm/Support/raw_ostream.h"
#include <algorithm>
#include <cstdint>
#include <filesystem>
#include <set>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

using namespace clang;

class FactVisitor : public RecursiveASTVisitor<FactVisitor> {
public:
  FactVisitor(ASTContext &ctx, FactWriter &writer, PPTracer &tracer) : ctx(ctx), tracer(tracer), writer(writer) {}

  // A tag inside a typedef or callback parameter can be a sibling
  // of the declarator in the AST. Index the written type before emitting
  // sites, since the tag can be visited before its owning declarator.
  class DeclarationIndex : public DynamicRecursiveASTVisitor {
    SourceManager &sm;

  public:
    explicit DeclarationIndex(SourceManager &sm) : sm(sm) {}
    std::unordered_map<const TagDecl *, const char *> scopes;
    std::unordered_set<const TagDecl *> declarations;

    std::vector<const NamedDecl *> symbols;

    // In void a(void) ATTR, b(void) ATTR, the declarations start at
    // the same void. A leading attribute applies to both, but a trailing
    // one belongs only to the declarator it follows.
    struct Declarators {
      SourceLocation first, last;
    };
    llvm::DenseMap<SourceLocation, Declarators> groups;
    llvm::DenseMap<const FunctionDecl *, SourceLocation> preceding;

    bool TraverseDecl(Decl *decl) override {
      if (!decl || !in_project(decl->getLocation(), sm))
        return true;
      if (auto *tag = dyn_cast<TagDecl>(decl))
        declarations.insert(tag);
      if (decl->getLocation().isValid() && !decl->isImplicit() && !decl->isInvalidDecl()) {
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
      auto *previous = owner;
      if (isa<TypedefNameDecl>(decl))
        owner = "Typedef";
      else if (isa<ParmVarDecl>(decl))
        owner = "Prototype";
      else if (isa<TagDecl>(decl))
        owner = nullptr;
      bool ok = DynamicRecursiveASTVisitor::TraverseDecl(decl);
      owner = previous;
      return ok;
    }

    bool VisitTypeLoc(TypeLoc loc) override {
      // The tag can be inside an expression in the type, as in
      // typedef int A[sizeof(struct T { int n; })].
      if (owner)
        if (auto tag = loc.getAs<TagTypeLoc>(); tag && tag.getTypePtr()->isTagOwned())
          scopes[tag.getDecl()] = owner;
      return true;
    }

  private:
    const char *owner = nullptr;
  };

  void extract(TranslationUnitDecl *unit) {
    decl_index.TraverseDecl(unit);
    // A header can be shared by Linux and Darwin builds. Even if
    // reuse_decl skips its body, each target needs its own symbol.
    if (!ctx.getLangOpts().CPlusPlus) {
      ASTNameGenerator names(ctx);
      llvm::SmallPtrSet<const NamedDecl *, 32> seen;
      for (auto *decl : decl_index.symbols) {
        if (decl->isInvalidDecl() || !seen.insert(decl).second)
          continue;
        // A later prototype can supply an asm label for the whole chain.
        auto name = names.getName(decl);
        if (!name.empty())
          if (auto id = usr_id(decl))
            writer.row(Rel::linker_symbols, writer.compilation_id(), id, flatten_ws(name),
                       decl->hasAttr<AsmLabelAttr>());
      }
    }
    TraverseDecl(unit);
  }

  bool TraverseDecl(Decl *d) {
    if (!d)
      return RecursiveASTVisitor::TraverseDecl(d);

    // Only interested in declarations that are in the project, not system headers.
    if (!in_project(d->getLocation(), ctx.getSourceManager()))
      return true;

    // A site may be compiled directly, included, or seen with different flags.
    // Share it only when the declaration and its resolved dependencies agree.
    std::string key = current_function ? "" : decl_key(d);
    if (!key.empty() && writer.reuse_decl(key))
      return true;
    size_t start = writer.node_count();

    // Record current function context, so we can emit the enclosing function
    // for statements and expressions.
    const FunctionDecl *fd = dyn_cast<FunctionDecl>(d);
    const FunctionDecl *prev = current_function;
    uint32_t prev_id = current_function_id;
    if (fd) {
      current_function = fd;
      current_function_id = usr_id(fd);
    }

    // emit the control-flow graph for this function,
    // if it has one.
    emit_cfg(fd);

    // let the RecursiveASTVisitor machinery visit this declaration and its
    // children.
    bool r = RecursiveASTVisitor::TraverseDecl(d);

    if (!key.empty())
      writer.finish_decl(key, start);
    current_function = prev;
    current_function_id = prev_id;

    return r;
  }

  bool TraverseStmt(Stmt *s) {
    // Only loops and switches, so we can find the target of a break/continue.
    bool track =
        s && (isa<ForStmt>(s) || isa<WhileStmt>(s) || isa<DoStmt>(s) || isa<CXXForRangeStmt>(s) || isa<SwitchStmt>(s));
    if (track)
      loops_switches.push_back(s);

    // Track the current block scope (CompoundStmt = { … }) for this statement.
    const Stmt *prev_block = current_block;
    if (s && isa<CompoundStmt>(s)) {
      uint32_t enclosing_block = current_block ? node_id(current_block) : 0;
      writer.row(Rel::blockscope, node_id(s), enclosing_block, enc_func());
      current_block = s;
    }

    // Let the RecursiveASTVisitor machinery visit this statement and its children.
    bool r = RecursiveASTVisitor::TraverseStmt(s);

    current_block = prev_block;
    if (track)
      loops_switches.pop_back();
    return r;
  }

  // A builtin such as __builtin_abs has no written declaration. A header
  // outside the project can also supply the only declaration of a function.
  // Record its name and return type at a use, even if the use only takes
  // its address. Only a visited declaration contributes a func_decls row.
  void emit_function(uint32_t func_id, const FunctionDecl *fd) {
    if (!emitted_functions.insert(fd).second)
      return;
    writer.row(Rel::functions, func_id, fd->getNameAsString(), func_kind(fd), fd->isVariadic() ? 1 : 0);
    if (fd->isImplicit())
      writer.row(Rel::generated_nodes, func_id, "Function");
    if (unsigned builtin = fd->getBuiltinID()) {
      writer.row(Rel::builtin_functions, func_id);
      // __builtin_elementwise_abs has a placeholder void result. Its
      // calls can return int or long in the same file. Use expr_types
      // for those calls instead of assigning void to the function.
      if (fd->isImplicit() && ctx.BuiltinInfo.hasCustomTypechecking(builtin))
        return;
    }
    if (auto ret = emit_type(fd->getReturnType()))
      writer.row(Rel::func_ret, func_id, ret);
  }

  // A definition inherits noreturn from an earlier prototype. The
  // function summary includes it, but only the prototype spelled it.
  static bool written_noreturn(const FunctionDecl *fn) {
    for (auto *attr : fn->attrs())
      if (isa<C11NoReturnAttr, CXX11NoReturnAttr, NoReturnAttr>(attr) && !attr->isInherited() && !attr->isImplicit())
        return true;
    // The GNU spelling can change the written function type directly.
    // In typeof(die) stop, desugaring would copy die's noreturn to stop.
    // Inspect only the signature spelled at this site.
    if (auto *info = fn->getTypeSourceInfo()) {
      if (auto signature = info->getTypeLoc().getAsAdjusted<FunctionTypeLoc>())
        return signature.getTypePtr()->getNoReturnAttr();
    }
    return false;
  }

  // The GNU spelling sets a bit on the written function type. Match
  // it to the expanded attribute token, excluding callback parameters
  // and attributes on declarations inside the function body.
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
    // A returned function pointer can have parameters of its own.
    // In void (*f(int))(Callback cb), neither list describes f's attributes.
    auto in_parameters = [&](SourceLocation loc) {
      for (TypeLoc t = signature; t; t = t.getNextTypeLoc()) {
        if (auto function = t.getAs<FunctionTypeLoc>()) {
          auto left = function.getLParenLoc(), right = function.getRParenLoc();
          if (left.isValid() && right.isValid() && sm.isBeforeInTranslationUnit(left, loc) &&
              sm.isBeforeInTranslationUnit(loc, right))
            return true;
        }
      }
      return false;
    };
    auto first = decl_index.groups.lookup(begin).first;
    auto previous = decl_index.preceding.lookup(fn);
    // In a K&R definition, the parameters follow the closing parenthesis.
    if (!fn->hasWrittenPrototype() && fn->getNumParams() && fn->doesThisDeclarationHaveABody())
      for (auto *param : fn->parameters())
        if (param->getBeginLoc().isValid() && sm.isBeforeInTranslationUnit(param->getBeginLoc(), end))
          end = param->getBeginLoc();
    if (end.isInvalid())
      return;
    for (auto [loc, following, comma, brace] : tracer.noreturn_sites()) {
      // A function returning an inline struct can contain a field
      // with its own noreturn callback inside the struct's braces.
      if (brace.isValid() && sm.isBeforeInTranslationUnit(begin, brace))
        continue;
      if (previous.isValid() && first.isValid() && sm.isBeforeInTranslationUnit(first, loc) &&
          (comma.isInvalid() || !sm.isBeforeInTranslationUnit(previous, comma)))
        continue;
      if ((following != begin && sm.isBeforeInTranslationUnit(loc, begin)) || sm.isBeforeInTranslationUnit(end, loc))
        continue;
      if (in_parameters(loc))
        continue;
      auto attr = writer.fresh_id();
      auto range = CharSourceRange::getTokenRange(loc, loc);
      auto text = Lexer::getSourceText(range, sm, ctx.getLangOpts());
      writer.row(Rel::attributes, attr, function, "noreturn", flatten_ws(text));
      ::emit_location(writer, sm, ctx.getLangOpts(), attr, range);
    }
  }

  // Keep the entity summary used by existing queries. In extern int x;
  // int x = 1; only the first declaration site carries extern.
  void emit_specifier(uint32_t entity, uint32_t site, const char *spec) {
    writer.row(Rel::decl_specifiers, entity, spec);
    writer.row(Rel::decl_site_specifiers, site, spec);
  }

  bool VisitFunctionDecl(FunctionDecl *fd) {
    uint32_t func_id = usr_id(fd);
    if (!func_id) {
      llvm::errs() << "relic: no USR for function " << fd->getNameAsString() << "\n";
      return true;
    }

    // If this is a definition, emit its location.
    if (fd->isThisDeclarationADefinition())
      emit_location(func_id, fd);

    // Record the function itself, attributes (e.g. noreturn), and any comment binding.
    emit_function(func_id, fd);
    emit_written_type(func_id, fd->getReturnType());
    emit_attributes(func_id, fd);
    emit_comment_binding(func_id, fd);

    // Record function's storage class and specifiers as written (static/inline/noreturn, etc)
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

    // Record function parameters, locations, and types.
    unsigned pos = 0;
    for (ParmVarDecl *param : fd->parameters()) {
      uint32_t param_id = usr_id(param);
      if (!param_id) {
        llvm::errs() << "relic: no USR for parameter " << param->getNameAsString() << "\n";
        pos++;
        continue;
      }

      // In void f(int x); void f(int y) {}, x and y share a parameter
      // ID. Keep each written name on its own site. A function declared
      // through a typedef can have parameters with no written site here.
      if (!param->isImplicit()) {
        uint32_t site = node_id(param);
        writer.row(Rel::param_decls, site, node_id(fd), pos, param_id, param->getNameAsString());
        emit_location(site, param);
        // VisitVarDecl skips prototype parameters. Keep their attributes
        // here so a nonnull on the prototype also joins the parameter
        // used in the body, even if its name changes in the definition.
        if (!fd->isThisDeclarationADefinition()) {
          emit_attributes(param_id, param);
          emit_dimensions(site, param->getTypeSourceInfo());
        }
      }

      auto tid = type_id(param->getType());
      emit_type(param->getType());
      emit_written_type(param_id, param->getType());
      // In void copy(int n, int a[static n]), getType() gives int *.
      // Read the brackets at this declaration. The definition can use a
      // different bound or spell the same parameter as a pointer.
      if (auto *info = param->getTypeSourceInfo(); info && !param->isImplicit()) {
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

    // Record this declaration site (prototype or definition) as its own entity
    // with a fresh node id, so a function's separate declarations stay
    // distinguishable even though they share one func_id.
    uint32_t decl_id = node_id(fd);
    writer.row(Rel::func_decls, decl_id, func_id, fd->isThisDeclarationADefinition() ? 1 : 0);
    if (auto *alias = function_alias(fd))
      writer.row(Rel::func_decl_typedefs, decl_id, emit_alias(alias));
    // In C17, `int f(void); int f();` gives the second declaration
    // the first one's prototype. Its empty parentheses alone say nothing
    // about the number of parameters.
    writer.row(Rel::func_prototypes, decl_id,
               fd->hasWrittenPrototype()     ? "written"
               : fd->hasInheritedPrototype() ? "inherited"
                                             : "none");
    tracer.declaration_lines(decl_id, fd);
    emit_location(decl_id, fd);

    return true;
  }

  bool VisitVarDecl(VarDecl *vrd) {
    // A prototype's parameters are re-declared in the definition; skip them so we
    // record each parameter once, from the definition.
    if (skip_prototype_param(vrd))
      return true;

    uint32_t id = usr_id(vrd);
    if (!id) {
      llvm::errs() << "relic: no USR for variable " << vrd->getNameAsString() << "\n";
      return true;
    }

    // Emit the variable's type
    auto tid = type_id(vrd->getType());
    emit_type(vrd->getType());
    emit_written_type(id, vrd->getType());

    // If this is a VLA variable (e.g. T v[n]), link it to the expression node
    // that computes its size at runtime.
    if (const VariableArrayType *vla = ctx.getAsVariableArrayType(vrd->getType()))
      if (Expr *se = vla->getSizeExpr()) {
        // For [n] the written type gives us n, but the array size also
        // includes the implicit load of n.
        TraverseStmt(se);
        writer.row(Rel::vla_sizes, id, node_id(se->IgnoreImpCasts()));
      }

    // Record the variable itself
    writer.row(Rel::variables, id, vrd->getNameAsString(), var_kind(vrd), tid, enc_func());
    emit_location(id, vrd);
    emit_attributes(id, vrd);
    emit_comment_binding(id, vrd);

    // Record the declaration site
    uint32_t decl_id = node_id(vrd);
    emit_dimensions(decl_id, vrd->getTypeSourceInfo());
    writer.row(Rel::var_decls, decl_id, id, var_def_kind(vrd));
    tracer.declaration_lines(decl_id, vrd);
    emit_location(decl_id, vrd);

    // Record storage/cv specifiers as written (static/extern/register/const/volatile)
    if (const char *s = storage_spec(vrd->getStorageClass()); *s)
      emit_specifier(id, decl_id, s);
    if (vrd->getType().isConstQualified())
      emit_specifier(id, decl_id, "const");
    if (vrd->getType().isVolatileQualified())
      emit_specifier(id, decl_id, "volatile");

    // Is it initialized (e.g. `int x = 5;`)? If so, record the initializer
    // expression node.
    if (vrd->hasInit()) {
      Expr *root = vrd->getInit();
      if (auto *list = dyn_cast<InitListExpr>(root); list && list->getSyntacticForm())
        root = list->getSyntacticForm();
      // In for (int x : values), Clang visits values and skips the
      // implicit initializer of x. It has no exprs row to join here.
      if (!vrd->isCXXForRangeDecl())
        expression_owner(decl_id, root, "Initializer");
      Expr *init = vrd->getInit()->IgnoreImpCasts();
      // Use the written list ID shared by field_inits and element_inits.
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
      // Two local extern declarations can name the same variable.
      // Keep the site for each statement as well as the shared entity.
      // Only variables contribute to decl_stmt_vars.
      if (auto *vd = dyn_cast<VarDecl>(d)) {
        uint32_t var_id = usr_id(vd);
        if (var_id)
          writer.row(Rel::decl_stmt_vars, stmt_id, index, var_id, enc_func());
        else
          llvm::errs() << "relic: no USR for variable in DeclStmt " << vd->getNameAsString() << "\n";
      }
      if (in_project(d->getLocation(), ctx.getSourceManager()) && !d->isImplicit()) {
        // In struct S { int x; } a, b; the tag occupies slot 0.
        // Join its declaration site, since a forward declaration of S
        // has the same type ID but belongs to a different statement.
        if ((isa<VarDecl, FunctionDecl>(d) && usr_id(d)) || (isa<TypedefNameDecl>(d) && !d->isInvalidDecl()) ||
            (isa<TagDecl>(d) && has_tag_site(cast<TagDecl>(d))) || isa<StaticAssertDecl>(d))
          writer.row(Rel::decl_stmt_decls, stmt_id, index, node_id(d));
      }
      index++;
    }

    return true;
  }

  // In C a tag declared inside a record can be visible outside it.
  // Use the lexical context to answer where the declaration was written.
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

  bool has_tag_site(TagDecl *decl) {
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

  void emit_tag_site(TagDecl *decl, const char *scope) {
    auto type = emit_type(ctx.getCanonicalTagType(decl));
    if (!type)
      return;
    auto site = node_id(decl);
    writer.row(Rel::tag_decls, site, type, decl->getNameAsString(), decl->isThisDeclarationADefinition());
    writer.row(Rel::type_decl_scopes, site, scope);
    emit_location(site, decl);
  }

  bool VisitRecordDecl(RecordDecl *rd) {
    if (!rd->isCompleteDefinition() || rd->isInvalidDecl())
      return true;

    // Emit canonical (sugar/typedefs stripped) type for the record.
    QualType rt = ctx.getCanonicalTagType(rd);
    emit_type(rt);

    // Emit the record itself, its location, attributes, and any comment binding.
    uint32_t record_tid = type_id(rt);
    if (!record_tid)
      return true;
    emit_location(record_tid, rd);
    emit_attributes(record_tid, rd);
    emit_comment_binding(record_tid, rd);

    // Record the record's fields, their types, and their locations.
    for (FieldDecl *field : rd->fields()) {
      uint32_t fid = usr_id(field);
      if (!fid) {
        llvm::errs() << "relic: no USR for field " << field->getNameAsString() << "\n";
        continue;
      }

      if (field->isImplicit())
        writer.row(Rel::generated_nodes, fid, "Field");

      // If this field is a bitfield, record its width (`: N`) in bits.
      if (field->isBitField()) {
        expression_owner(fid, field->getBitWidth(), "Width");
        unsigned width = field->getBitWidthValue();
        writer.row(Rel::bit_fields, fid, width, width);
      }

      // Get field offset (in bits), e.g. for `struct S { int x; char y; }`, `y`
      // is at offset 32 (4 bytes * 8 bits).
      uint64_t bit_offset = ctx.getFieldOffset(field);

      // Emit the field's type, its location, attributes, etc to its record.
      auto ftid = type_id(field->getType());
      emit_type(field->getType());
      emit_written_type(fid, field->getType());
      if (auto *info = field->getTypeSourceInfo())
        type_operands(fid, info->getTypeLoc());
      emit_attributes(fid, field);
      emit_comment_binding(fid, field);
      emit_location(fid, field);
      writer.row(Rel::fields, fid, field->getNameAsString(), ftid, record_tid, field->getFieldIndex(), bit_offset / 8,
                 bit_offset % 8);
    }

    return true;
  }

  bool VisitEnumDecl(EnumDecl *ed) {
    // If enum has no body, skip it.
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

    return true;
  }

  // Handler run; uses a typedef for the whole function. In Count run(int),
  // only the return type is a typedef. Stop at the function signature.
  const TypedefNameDecl *function_alias(const FunctionDecl *fd) {
    auto *info = fd->getTypeSourceInfo();
    if (!info)
      return nullptr;
    auto loc = info->getTypeLoc();
    if (auto alias = loc.getAsAdjusted<TypedefTypeLoc>())
      return alias.getTypePtr()->getDecl();

    // In Task stop __attribute__((noreturn)), Clang can replace the
    // typedef with a function type located entirely on the Task token.
    // Recover it only for a single file-scope name with a matching
    // signature. A lookup outside a block cannot resolve local shadowing.
    auto signature = loc.getAsAdjusted<FunctionTypeLoc>();
    if (ctx.getLangOpts().CPlusPlus || !fd->getLexicalDeclContext()->isTranslationUnit() || !signature ||
        signature.getBeginLoc().isInvalid() || signature.getBeginLoc() != signature.getEndLoc())
      return nullptr;
    auto &sm = ctx.getSourceManager();
    Token token;
    if (Lexer::getRawToken(sm.getSpellingLoc(signature.getBeginLoc()), token, sm, ctx.getLangOpts()) ||
        !token.is(tok::raw_identifier))
      return nullptr;
    // The function can inherit a prototype from an earlier declaration.
    // Compare the written signature without the added calling attributes.
    const auto *fn = signature.getTypePtr();
    auto *name = &ctx.Idents.get(token.getRawIdentifier());
    for (auto *decl : ctx.getTranslationUnitDecl()->lookup(name)) {
      auto *alias = dyn_cast<TypedefNameDecl>(decl);
      // Lookup returns the last declaration, even if a repeated typedef
      // comes after this function. Find the one visible at its name.
      while (alias && !sm.isBeforeInTranslationUnit(alias->getLocation(), fd->getLocation()))
        alias = alias->getPreviousDecl();
      if (!alias)
        continue;
      auto *base = alias->getUnderlyingType()->getAs<FunctionType>();
      if (!base || !ctx.hasSameType(base->getReturnType(), fn->getReturnType()))
        continue;
      auto *a = dyn_cast<FunctionProtoType>(base);
      auto *b = dyn_cast<FunctionProtoType>(fn);
      if (!a || !b)
        return a == b ? alias : nullptr;
      if (a->isVariadic() == b->isVariadic() && a->getNumParams() == b->getNumParams() &&
          std::equal(a->param_type_begin(), a->param_type_end(), b->param_type_begin(),
                     [&](QualType x, QualType y) { return ctx.hasSameType(x, y); }))
        return alias;
    }
    return nullptr;
  }

  // In `typedef Count Size;`, keep Count as the immediate base even
  // though the canonical type of both names is int. In `typedef Count *P;`
  // the base is a pointer. In project code, Count has its own type use.
  static const TypedefNameDecl *base_alias(const TypedefNameDecl *decl) {
    QualType base = decl->getUnderlyingType();
    // In `typedef Count (Size);` the parentheses wrap the name. Look
    // through them, but stop at a pointer, array or typeof operator.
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
    // Two commands can select different aliases at one site, even when
    // both aliases resolve to int. A local alias can also shadow a global.
    auto *base = base_alias(decl);
    uint32_t parent = base ? alias_id(base) : 0;
    std::string site = source_site(decl->getLocation()) + macro_position(decl->getLocation());
    // Two typedefs in one expansion share the invocation location.
    auto &sm = ctx.getSourceManager();
    // A name made with ## is spelled in a temporary buffer. Its offset
    // depends on earlier pastes, so use the written typedef token too.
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

  // A project declaration can use a typedef from a system header. Keep
  // the referenced chain without inventing declaration sites in the project.
  uint32_t emit_alias(const TypedefNameDecl *decl) {
    auto id = alias_id(decl);
    if (emitted_aliases.insert(id).second) {
      auto *base = base_alias(decl);
      // Two aliases of int can have different declaration forms. Keep
      // the form on the alias, including aliases from external headers.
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
      writer.row(Rel::type_decl_scopes, site, type_scope(decl));
      writer.row(Rel::typedef_decls, site, emit_alias(decl));
      emit_location(site, decl);
    }
    return true;
  }

  // VisitTypeLoc visits each syntactic occurrence (mention) of a type.
  bool VisitTypeLoc(TypeLoc tl) {
    // This resolves to a materialized type.
    QualType qt = tl.getType();
    emit_type(qt);

    uint32_t tid = type_id(qt);
    if (!tid || tl.getBeginLoc().isInvalid())
      return true;

    // we explicitly need a fresh id here, TypeLoc is a transient value and
    // can't use node_id.
    uint32_t mention_id = writer.fresh_id();
    emit_location(mention_id, &tl);
    writer.row(Rel::type_uses, mention_id, tid, enc_func());

    // A type introduced only inside a prototype or sizeof may be
    // absent from the declaration list. Visit its fields and nested
    // tags too. An ordinary reference does not own its declaration.
    if (auto tag = tl.getAs<TagTypeLoc>(); tag && tag.getTypePtr()->isTagOwned())
      if (decl_index.declarations.insert(tag.getDecl()).second)
        TraverseDecl(tag.getDecl());

    if (auto type = tl.getAs<TypedefTypeLoc>())
      writer.row(Rel::typedef_uses, mention_id, emit_alias(type.getTypePtr()->getDecl()));

    // typeof(x) and typeof(y) can both resolve to int. Keep the operand
    // on the written use so a query can tell which declaration it names.
    if (auto type = tl.getAs<TypeOfExprTypeLoc>()) {
      if (auto *operand = type.getUnderlyingExpr()) {
        // IgnoreParens also selects a branch of _Generic. Keep the
        // selection itself when it is the operand of typeof.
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
    // Emit the attribute ( e.g. `[[fallthrough]]`, `[[likely]]`,
    // GNU `__attribute__((...))`), etc )
    for (const Attr *a : as->getAttrs())
      emit_attr(id, a);

    return true;
  }

  // In INC(1) + INC(2) the first token comes from INC, but the
  // addition belongs to the code that supplied the plus sign.
  uint32_t generating_macro(const Stmt *stmt) const {
    // A conversion has no written operator of its own. For example,
    // converting ADD(ONE, 2) to long belongs with the sum, not ONE.
    if (auto *cast = dyn_cast<ImplicitCastExpr>(stmt))
      return generating_macro(cast->getSubExpr());
    if (auto *constant = dyn_cast<ConstantExpr>(stmt))
      return generating_macro(constant->getSubExpr());
    if (auto *member = dyn_cast<MemberExpr>(stmt); member && member->getOperatorLoc().isValid())
      return tracer.expansion_id(member->getOperatorLoc());
    // For CALL(f) defined as f(), the callee can be a macro argument.
    // The closing delimiter identifies the invocation supplying the call.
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
  // For example, the ADD macro adds two values.
  //
  //   #define ADD(a, b) a + b
  //   int total = ADD(x, y);
  //
  // Clang sees x + y. The caller wrote x and y, but the macro supplied
  // the plus sign. Each variable has a source range in its own argument.
  // For the sum, argument_spelling returns an invalid range.
  SourceRange argument_spelling(SourceRange range) const {
    auto &sm = ctx.getSourceManager();

    // The first and last tokens can come from different macros.
    // The two loops trace each token back to the same macro argument.
    //
    //   #define NAME check
    //   #define LOG(n, ...) sink(n, ##__VA_ARGS__)
    //   LOG(n, NAME(n));
    //
    // With ##, Clang can substitute the arguments of LOG before Clang
    // expands NAME. The function name check comes from NAME. The closing
    // parenthesis of check(n) comes from the second argument of LOG.
    // Trace check back to NAME to find the full range of NAME(n).
    for (auto begin = range.getBegin(); begin.isMacroID();) {
      SourceLocation first;
      if (sm.isMacroArgExpansion(begin, &first)) {
        for (auto end = range.getEnd(); end.isMacroID();) {
          SourceLocation last;
          // A macro can use one parameter twice, as in #define TWICE(x) x + x.
          // The two uses of x have different locations in the definition.
          // Compare the locations to exclude the sum from the range of x.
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

  // Record the position of each expression inside a macro argument.
  // A query can then distinguish two calls in the same argument.
  //
  // For example, CHECK passes the result of a test to sink.
  //
  //   #define CHECK(test) sink(test)
  //   CHECK(f(x) || f(y));
  //
  // For both calls to f, locations gives the full range of CHECK.
  // For each call, emit_macro_arg_location writes a row to macro_arg_locations.
  // One row points to f(x). The other points to f(y). A query can now
  // highlight each call separately.
  void emit_macro_arg_location(uint32_t id, const Expr *expr) {
    auto &sm = ctx.getSourceManager();
    auto range = argument_spelling(expr->getSourceRange());
    if (range.isInvalid())
      return;

    // A macro can pass its argument to another macro. For example,
    // #define FORWARD(x) CHECK(x) passes x to CHECK. Continue past
    // CHECK to find the argument that the caller supplied to FORWARD.
    for (auto next = argument_spelling(range); next.isValid(); next = argument_spelling(range))
      range = next;

    // A macro name can represent a complete expansion. For example,
    // if LIMIT expands to 20, the source text in CHECK(n == LIMIT) is
    // n == LIMIT. Clang cannot give a separate range for part of LIMIT.
    auto &lang = ctx.getLangOpts();
    auto written = Lexer::makeFileCharRange(CharSourceRange::getTokenRange(range), sm, lang);

    // In the CHECK example, the macro definition supplies the call to sink.
    // Clang can give sink the full range of CHECK. Do not record a row
    // for sink in macro_arg_locations. The argument contains no call to sink.
    auto invocation = sm.getExpansionLoc(expr->getBeginLoc());
    if (written.isInvalid() || !sm.isWrittenInSameFile(invocation, written.getBegin()) ||
        sm.getFileOffset(written.getBegin()) <= sm.getFileOffset(invocation))
      return;
    ::emit_location(writer, sm, lang, id, written, Rel::macro_arg_locations);
  }

  // sizeof(T) and (T)x have no child expression for T. Include
  // tokens from the written type as well as the expression boundaries.
  template <typename Record> void macro_tokens(const Expr *expr, Record record) const {
    auto add = [&](SourceLocation loc) {
      if (auto use = tracer.expansion_id(loc))
        record(use);
    };
    add(expr->getBeginLoc());
    add(expr->getEndLoc());
    // A cast can wrap a whole statement expression. Scan the type
    // between its parentheses, leaving the value to expr_child.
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

  // A single expression can mention several types, for example in
  // _Generic. Check every association, including unselected ones.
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
    // In _Generic(a, int *: 1, default: 2), an int array a matches
    // int * after conversion. Keep the converted expression so a
    // query can follow it back to the original array.
    auto *control = expr->isExprPredicate() ? expr->getControllingExpr() : nullptr;
    auto type = control ? control->getType() : expr->getControllingType()->getType();
    auto id = node_id(expr);
    auto chosen = expr->isResultDependent() ? 0 : node_id(expr->getResultExpr());
    writer.row(Rel::generic_selections, id, control ? node_id(control) : 0, emit_type(type), chosen);

    // Keep every arm, including a default written before a typed arm.
    // A default has no type, so emit_type returns 0 for it.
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

    // Both sizeof(int) and sizeof x have type size_t. Keep the type
    // being measured too. For sizeof x, the operand may be an array
    // that would decay to a pointer in an ordinary expression.
    auto operand = expr->isArgumentType() ? 0 : node_id(expr->getArgumentExpr());
    writer.row(Rel::type_trait_operands, node_id(expr), op, emit_type(expr->getTypeOfArgument()), operand);
    return true;
  }

  bool VisitStmt(Stmt *s) {
    if (auto use = generating_macro(s))
      writer.row(Rel::macro_generated_by, node_id(s), use);
    // A node whose location is a macro expansion was produced by a macro; link it to
    // the innermost macro by name.
    if (s->getBeginLoc().isMacroID()) {
      llvm::StringRef mname = Lexer::getImmediateMacroName(s->getBeginLoc(), ctx.getSourceManager(), ctx.getLangOpts());
      if (!mname.empty())
        writer.row(Rel::macro_generated, node_id(s), mname.str());
    }

    // If this isn't an expression, it is a statement :D
    Expr *expr = dyn_cast<Expr>(s);
    if (!expr) {
      // Emit the statement and its location
      uint32_t stmt_id = node_id(s);
      writer.row(Rel::stmts, stmt_id, stmt_kind(s), enc_func());
      emit_location(stmt_id, s);

      // If this is a control statement, tag each child of a control statement
      // with its semantic role (e.g. cond/then/else/while/switch), so a query
      // can ask for "the if's condition" directly.
      emit_stmt_roles(s, stmt_id, enc_func());

      // If this is a control statement, resolve a jump statement to its destination,
      // e.g. break -> nearest enclosing loop or switch, continue -> nearest
      // enclosing loop, goto L -> the label L.
      emit_jumpinfo(s, stmt_id, enc_func());

      // Record only the parent->child edges here. A child may be a statement or
      // an expression (e.g. an `if`'s condition); either way its id is the same
      // one it gets when it is visited on its own, and that visit records its
      // location and text, so this loop does not repeat them. Null slots (the
      // omitted clauses of `for (;;)`, a bare `return;`) emit no row but still
      // advance the index, so a child's position stays stable.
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

    // Eveything else is an expression. Record its kind and type, and the parent-child
    // edges to its children, so a query can walk the AST.
    const char *kind;
    if (auto *bo = dyn_cast<BinaryOperator>(expr))
      kind = binop_kind(bo);
    else if (auto *uo = dyn_cast<UnaryOperator>(expr))
      kind = unop_kind(uo->getOpcode());
    else
      kind = expr->getStmtClassName();

    uint32_t expr_id = node_id(expr);
    // A cast written as (double)x can contain a second, implicit
    // conversion that reads x. Mark only the node Clang supplied.
    if (isa<ImplicitCastExpr>(expr))
      writer.row(Rel::generated_nodes, expr_id, "Conversion");
    else if (isa<ConstantExpr>(expr))
      writer.row(Rel::generated_nodes, expr_id, "Constant");
    else if (isa<OpaqueValueExpr>(expr))
      writer.row(Rel::generated_nodes, expr_id, "Reuse");
    else if (isa<ImplicitValueInitExpr>(expr))
      writer.row(Rel::generated_nodes, expr_id, "Value");
    else if (auto *literal = dyn_cast<CompoundLiteralExpr>(expr); literal && literal->getLParenLoc().isInvalid()) {
      // Passing p to a transparent union parameter can insert (U){p}.
      // A written compound literal has an opening parenthesis.
      writer.row(Rel::generated_nodes, expr_id, "Literal");
      if (auto *list = dyn_cast<InitListExpr>(literal->getInitializer()))
        writer.row(Rel::generated_nodes, node_id(list), "Initializer");
    }
    // In return __func__, the identifier is written but its string is not.
    if (auto *predefined = dyn_cast<PredefinedExpr>(expr))
      if (auto *value = predefined->getFunctionName())
        writer.row(Rel::generated_nodes, node_id(value), "Literal");
    // A type inside sizeof(int[n]) or (int (*)[n])p can contain an
    // expression that the ordinary child list leaves out.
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
    emit_macro_arg_location(expr_id, expr);
    emit_expr_text(expr_id, expr);
    emit_const_value(expr_id, expr);

    // In next() ?: 7, the test and the true arm share the result of
    // one call. Link the placeholder to the shared value, including
    // promotions. A child edge here would suggest another evaluation.
    if (auto *conditional = dyn_cast<BinaryConditionalOperator>(expr))
      writer.row(Rel::expr_reuse, node_id(conditional->getOpaqueValue()), node_id(conditional->getCommon()));

    // In sizeof(({ int x = n; x; })), the GNU statement expression ({ ... })
    // has one child, the CompoundStmt for { ... }. The loop below only keeps
    // Expr children, so it would skip the block. Link it here so a query can
    // follow stmt_child through the declaration to n and see that sizeof
    // does not read its value.
    if (auto *stmt_expr = dyn_cast<StmtExpr>(expr)) {
      writer.row(Rel::expr_child, expr_id, node_id(stmt_expr->getSubStmt()), 0, enc_func());
      return true;
    }

    // Record the parent-child edges.
    uint32_t index = 0;
    for (Stmt *ch : expr->children()) {
      Expr *child = dyn_cast_or_null<Expr>(ch);
      if (child) {
        // For (struct S){.x = 1}, traversal visits the written list.
        // Use its ID here too so expr_child leads to the field_inits row.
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

  bool VisitReturnStmt(ReturnStmt *rs) {
    Expr *ret = rs->getRetValue();
    if (!ret || !current_function)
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
    // The enclosing function is the caller (0 if the call is outside any
    // function, or if it has no USR).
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

    // Record the call and its callee
    uint32_t call_id = emit_location_by_node_id(ce);
    emit_expr_text(call_id, ce);
    if (callee) {
      writer.row(Rel::calls, call_id, caller_id, callee_id, call_kind(ce));
      emit_function(callee_id, callee);
    } else {
      // Indirect call (function pointer / vtable), no statically-known callee.
      // We record it with a null callee (0) with the pointer expression it goes
      // through, so we can later resolve the function pointer.
      writer.row(Rel::calls, call_id, caller_id, 0, "Indirect");
      writer.row(Rel::indirect_calls, call_id, node_id(ce->getCallee()->IgnoreImpCasts()), enc_func());
    }

    // Record args for both direct and indirect calls.
    for (unsigned i = 0; i < ce->getNumArgs(); i++) {
      Expr *arg = ce->getArg(i)->IgnoreImpCasts();
      uint32_t arg_id = emit_location_by_node_id(arg);
      emit_expr_text(arg_id, arg);
      writer.row(Rel::call_args, call_id, i, arg_id, enc_func());
    }

    return true;
  }

  bool VisitDeclRefExpr(DeclRefExpr *dre) {
    // In `enum E { V = 1, ALIAS = V }`, both constants have the value 1.
    // Link a use of ALIAS to its own declaration and keep it out of variable reads.
    if (auto *constant = dyn_cast<EnumConstantDecl>(dre->getDecl())) {
      emit_enum_reference(dre, constant);
      return true;
    }

    // If this is a FunctionDecl (not a var), emit decl_refs_func(ref_id, usr_id(func)).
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

    // when the referenced decl is a VarDecl, emit decl_refs_var(ref_id, usr_id(var))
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

    // record the variable declaration itself, so a reference to a
    // header-declared variable still has a name/type, similar
    // to call sites.
    if (!in_project(vrd->getLocation(), ctx.getSourceManager())) {
      uint32_t tid = type_id(vrd->getType());
      emit_type(vrd->getType());
      emit_written_type(var_id, vrd->getType());
      writer.row(Rel::variables, var_id, vrd->getNameAsString(), var_kind(vrd), tid, 0);
    }

    return true;
  }

  bool VisitMemberExpr(MemberExpr *me) {
    ValueDecl *vd = me->getMemberDecl();
    // In w->n the path can pass through an unnamed union field.
    // Only the intermediate member access is implicit.
    if (auto *field = dyn_cast<FieldDecl>(vd); field && field->isAnonymousStructOrUnion())
      writer.row(Rel::generated_nodes, node_id(me), "Member");
    // Given `struct S { enum { value = 5 }; }; S s;`, both `S::value` and
    // `s.value` name the same constant. Only `S::value` goes through
    // VisitDeclRefExpr. Record `s.value` here so a query for uses of
    // the constant finds both spellings.
    if (auto *constant = dyn_cast<EnumConstantDecl>(vd))
      emit_enum_reference(me, constant);
    uint32_t vd_id = usr_id(vd);
    if (!vd_id) {
      llvm::errs() << "relic: no USR for member " << vd->getNameAsString() << "\n";
      return true;
    }

    // Keep the member access even when the member is an enum constant.
    uint32_t expr_id = emit_location_by_node_id(me);
    emit_expr_text(expr_id, me);
    writer.row(Rel::member_refs, expr_id, vd_id, enc_func());
    return true;
  }

  // In offsetof(struct S, rows[i].id), rows and id name fields
  // without reading them. The index i is a normal expression child.
  bool VisitOffsetOfExpr(OffsetOfExpr *expr) {
    unsigned position = 0;
    for (unsigned i = 0; i < expr->getNumComponents(); ++i) {
      const auto &part = expr->getComponent(i);
      if (part.getKind() != OffsetOfNode::Field || !part.getField()->getDeclName())
        continue;
      auto field = usr_id(part.getField());
      if (field && part.getEndLoc().isValid()) {
        auto site = node_id(&part);
        tracer.emit_location(site, SourceRange(part.getEndLoc()));
        writer.row(Rel::offset_fields, node_id(expr), position, field, site);
      }
      ++position;
    }
    return true;
  }

  bool VisitArraySubscriptExpr(ArraySubscriptExpr *ase) {
    // In ((char *)p)[i] the cast changes the stride, but p still
    // supplies the base. Keep the written casts in expr_child. Only
    // follow conversions between pointers or arrays, so an address
    // computed from an integer does not name an array variable.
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

    // The index expression node, we can find the const indexes by joining
    // const_values(index_id, _), or exprs/decl_refs_var for a runtime one.
    uint32_t index_id = node_id(ase->getIdx()->IgnoreImpCasts());
    // Emit the array subscript expression.
    uint32_t ase_id = emit_location_by_node_id(ase);
    emit_expr_text(ase_id, ase);
    writer.row(Rel::subscript_refs, ase_id, array_id, index_id, enc_func());
    return true;
  }

  bool VisitBinaryOperator(BinaryOperator *bo) {
    // Compound assignment (`g += x`, `g |= x`, ...)
    if (bo->isCompoundAssignmentOp()) {
      Expr *lhs = bo->getLHS()->IgnoreParenImpCasts();
      Expr *rhs = bo->getRHS()->IgnoreParenImpCasts();
      uint32_t lhs_id = emit_location_by_node_id(lhs);
      uint32_t rhs_id = emit_location_by_node_id(rhs);
      emit_expr_text(lhs_id, lhs);
      emit_expr_text(rhs_id, rhs);
      writer.row(Rel::modifies, lhs_id, rhs_id, bo->getOpcodeStr().str(), enc_func());
      return true;
    }

    // Skip any binary operator that isn't a plain assignment (e.g `a && b`).
    if (bo->getOpcode() != BO_Assign)
      return true;

    // Record the lhs and rhs of a plain assignment.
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
    // Skip anything that isn't an increment or decrement (e.g. `*p`, `&x`, `!b`),
    // these get recorded in VisitStmt as exprs.
    if (!uo->isIncrementDecrementOp())
      return true;

    Expr *operand = uo->getSubExpr()->IgnoreParenImpCasts(); // the lvalue modified
    uint32_t operand_id = emit_location_by_node_id(operand);
    emit_expr_text(operand_id, operand);
    const char *kind = uo->isIncrementOp() ? "inc" : "dec";
    writer.row(Rel::modifies, operand_id, 0, kind, enc_func());
    return true;
  }

  bool VisitCStyleCastExpr(CStyleCastExpr *cast) {
    uint32_t cast_id = node_id(cast);
    uint32_t operand = node_id(cast->getSubExpr());
    auto kind = cast->getCastKindName();
    writer.row(Rel::casts, cast_id, kind, operand, 0);
    emit_written_type(cast_id, cast->getTypeAsWritten());
    return true;
  }

  // Conversions the compiler inserts, not written in the source (e.g. `long n = i`
  // adds an int->long cast, `f(arr)` decays the array to a pointer).
  bool VisitImplicitCastExpr(ImplicitCastExpr *cast) {
    writer.row(Rel::casts, node_id(cast), cast->getCastKindName(), node_id(cast->getSubExpr()), 1);
    return true;
  }

  // VisitInitListExpr walks an initializer list expression (e.g. `int arr[3] = {5, 6, 7}`
  // or `struct S s = {.x = 1, .y = 2}`).
  bool VisitInitListExpr(InitListExpr *ile) {
    // Use the syntactic form so {.a = 1, .a = 2} retains both occurrences of .a.
    if (auto *written = ile->getSyntacticForm())
      ile = written;
    QualType type = ile->getType();
    if (type.isNull() || type->isDependentType() ||
        (!type->isRecordType() && !type->isArrayType() && !type->isVectorType()))
      return true;

    // In `char s[] = {"abc"};` the string initializes the entire array.
    // An array of pointers such as `char *s[] = {"abc"};` has one element.
    if (type->isArrayType() && ile->isStringLiteralInit())
      return true;

    // struct Pair { int a, b; };
    // struct Outer { struct Pair obj; int tail; } s = { .obj.a = 1, 2, 3 };
    // The comma after 1 advances to obj.b. The comma after 2 advances to
    // tail. Keep the enclosing lists so we can return to the right field.
    std::vector<InitCursor> lists;
    lists.emplace_back(node_id(ile), type, ctx);
    for (Expr *entry : ile->inits()) {
      if (!entry || isa<ImplicitValueInitExpr>(entry))
        continue;
      if (auto *de = dyn_cast<DesignatedInitExpr>(entry)) {
        // A new designator such as .tail always starts at the written '{'.
        lists.erase(lists.begin() + 1, lists.end());
        uint32_t shared_value = 0;
        emit_designators(lists, de, 0, shared_value, true);
        continue;
      }

      // Positional initializers, e.g. `struct S s = {1, 2}` or `int arr[3] = {5, 6}`.
      // One #embed expression can supply several consecutive values.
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
  // Each open list has a source position and a destination. In {[2] = 9, 8}
  // the second entry has position 1 and destination index 3.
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

  // In `int x = {5};` and `char buf[] = {"abc"};` the braces wrap a
  // single value. The string initializes the entire array, not buf[0].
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

  // Given `struct Pair { int a, b; } other;`, both numbers in
  // `struct Pair p[] = {1, 2};` go into p[0]. In `struct Pair p[] = {other};`
  // a single struct copy fills p[0].
  bool needs_inner_list(QualType target, Expr *entry) {
    if (isa<InitListExpr>(entry) || entry->getType().isNull() || ctx.getLangOpts().CPlusPlus)
      return false;
    if (target->isRecordType())
      return !ctx.typesAreCompatible(target.getUnqualifiedType(), entry->getType().getUnqualifiedType());
    if (target->isVectorType())
      return !entry->getType()->isVectorType();
    return target->isArrayType() && !initializes_string(target, entry);
  }

  // Treat .obj.a = 1 like .obj = { .a = 1 }. The ID of the inner list
  // is the value of obj in the first row and the parent of a in the second.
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
      // In `struct Pair p[2] = { [1] = 4, 5 };` only the array index is
      // explicit. The first field of p[1] receives 4 by position.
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

  // A range can appear anywhere in a path, e.g. [1 ... 2][0].a.
  // Only the last destination determines where the next entry goes.
  void emit_designators(std::vector<InitCursor> &lists, DesignatedInitExpr *de, unsigned depth, uint32_t &shared_value,
                        bool last_path) {
    if (depth >= de->size() || !de->getInit())
      return;
    auto *d = de->getDesignator(depth);
    const size_t parent = lists.size() - 1;
    auto &list = lists[parent];
    uint64_t first = 0, last = 0;
    if (d->isFieldDesignator()) {
      // Field initializer, e.g. `struct S s = {.x = 1}`.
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
        // A GNU range such as `int arr[5] = {[1 ... 3] = 7}` uses one
        // source position for all three array elements.
        if (!index(de->getArrayRangeStart(*d), first) || !index(de->getArrayRangeEnd(*d), last))
          return;
      } else {
        // Array element initializer, e.g. `int arr[3] = {[2] = 5}`.
        if (!index(de->getArrayIndex(*d), first))
          return;
        last = first;
      }
    }

    unsigned position = list.position;
    QualType target = list.target_type();
    // For `struct Pair { int a, b; } table[3];` the last designator matters.
    //   [1 ... 2]   = 7, 8  Both structs receive the same {7, 8} list.
    //   [1 ... 2].a = 7, 8  Both receive a = 7. Only table[2] receives b = 8.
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

  // The enclosing function's id (0 outside any function).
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

    // Traversal can skip an external header or an implicit instantiation
    // such as S<int>::value. Keep the whole enum so a switch with only
    // one case cannot look exhaustive just because it names one constant.
    const auto *ed = cast<EnumDecl>(constant->getDeclContext());
    bool local = in_project(ed->getLocation(), ctx.getSourceManager());
    if ((!local || ed->getInstantiatedFromMemberEnum()) && referenced_enums.insert(ed).second) {
      if (uint32_t tid = emit_type(ctx.getCanonicalTagType(ed)))
        emit_enum_constants(ed, tid, local);
    }
  }

  void expression_owner(uint32_t owner, const Expr *expr, const char *role) {
    if (expr)
      writer.row(Rel::expr_owners, node_id(expr), owner, role);
  }

  // In typedef int Row[N]; Row table[2]; the typedef owns N and
  // table owns 2. Follow the written type without expanding aliases.
  // For a function pointer, the next type is the return type. Its
  // parameters are separate declarations.
  void type_operands(uint32_t owner, TypeLoc loc) {
    for (; loc; loc = next_decl_type(loc)) {
      if (auto array = loc.getAs<ArrayTypeLoc>())
        expression_owner(owner, array.getSizeExpr(), "Bound");
      if (auto type = loc.getAs<TypeOfExprTypeLoc>())
        expression_owner(owner, type.getUnderlyingExpr(), "TypeOf");
    }
  }

  // Follow the declarator from its name outwards. In int (*rows[n])[m],
  // [n] sizes the array and [m] sizes each pointed-to row. A typedef
  // ends the walk: its bounds belong to the typedef declaration.
  void emit_dimensions(uint32_t site, TypeSourceInfo *info) {
    if (!info)
      return;
    type_operands(site, info->getTypeLoc());
    unsigned dimension = 0, pointers = 0;
    for (TypeLoc loc = info->getTypeLoc(); loc; loc = next_decl_type(loc)) {
      if (loc.getAs<FunctionTypeLoc>())
        break;
      if (loc.getAs<PointerTypeLoc>())
        ++pointers;
      if (auto array = loc.getAs<ArrayTypeLoc>()) {
        Expr *bound = array.getSizeExpr();
        // In int a[3][m], even the outer array has variable byte size.
        // Test the bound itself to tell 3 apart from m.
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

  // In typeof(int (*)[n]), the type inside the parentheses has its own
  // TypeSourceInfo. getNextTypeLoc() stops at the typeof.
  static TypeLoc next_decl_type(TypeLoc loc) {
    if (auto type = loc.getAs<TypeOfTypeLoc>())
      if (auto *info = type.getUnmodifiedTInfo())
        return info->getTypeLoc();
    return loc.getNextTypeLoc();
  }

  // For int (*p)[n] = q, DeclStmt::children() gives us q but skips n.
  // Append missing bounds after the existing children so q keeps its index.
  // Walk the type as written: a use of a typedef does not evaluate its
  // bounds again.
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
        // In typeof(expr), even an expression that contains a VLA declaration
        // is unevaluated if its result has a fixed type, e.g. typeof(({ int a[n]; 0; })).
        if (auto type = loc.getAs<TypeOfExprTypeLoc>()) {
          if (Expr *operand = type.getUnderlyingExpr()) {
            append(operand);
            // A dependent type can acquire a runtime bound at instantiation.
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

        // The type visitor handles the written expression. Record just the
        // implicit casts around it, including the load in [n].
        for (Expr *e = bound; e != array.getSizeExpr();) {
          auto *cast = dyn_cast<ImplicitCastExpr>(e);
          if (!cast)
            break;
          WalkUpFromImplicitCastExpr(cast);
          e = cast->getSubExpr();
        }
      }
    }
  }

  void emit_cfg(const FunctionDecl *fd) {
    if (!fd || !fd->hasBody() || !fd->isThisDeclarationADefinition())
      return;

    std::unique_ptr<clang::CFG> cfg = clang::CFG::buildCFG(fd, fd->getBody(), &ctx, clang::CFG::BuildOptions());
    if (!cfg)
      return;

    // Clang splits "int x = a(), y = b(x);" into two steps. Keep their
    // IDs distinct. Reusing the written DeclStmt for both would make
    // b(x) appear to loop back to its own predecessor.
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
            // The AST visitor does not see statements created for the CFG.
            // Anchor split declarations at the individual declarator.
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
      // block -> block: the block's last statement flows to the first
      // statement of each successor block.
      if (prev_id != 0) {
        for (const CFGBlock *succ : block->succs()) {
          if (!succ)
            continue;
          // See through empty blocks (loop back-edges).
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
    // break cycles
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

  // Tag a control statement's semantically-named children (init/cond/then/else/
  // body/inc), this helps a query find the condition of an if-statement, or
  // the body of a loop, without having to traverse the AST and guess which
  // child is which.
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
      // `goto` label is available right away.
      target = gs->getLabel() ? gs->getLabel()->getStmt() : nullptr;
      if (gs->getLabel())
        label = gs->getLabel()->getName().str();
    } else if (isa<BreakStmt>(s)) {
      // `break` jumps to the nearest enclosing loop or switch.
      target = loops_switches.empty() ? nullptr : loops_switches.back();
    } else if (isa<ContinueStmt>(s)) {
      // `continue` jumps to the nearest enclosing loop, not switch.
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

  // True when `vrd` is a parameter of a function prototype (or of a non-function,
  // like `void (*fp)(int x)`). Such parameters are re-declared in the definition,
  // so VisitVarDecl skips them to record each parameter once, from the definition.
  // False for non-parameters and for the parameters of a function definition.
  static bool skip_prototype_param(const VarDecl *vrd) {
    const auto *p = dyn_cast<ParmVarDecl>(vrd);
    if (!p)
      return false; // not a parameter
    const auto *fd = dyn_cast_or_null<FunctionDecl>(p->getDeclContext());
    return !fd || !fd->isThisDeclarationADefinition();
  }

  // Map a string key to a stable id so the same key always yields the same id.
  uint32_t label(const std::string &key) { return writer.label(key); }

  // Fresh id for a one-off AST node, e.g., an expression, statement, or declaration
  // site. Keyed on the node pointer so every visit of the same node returns
  // the same id.
  template <class Node> uint32_t node_id(const Node *n) {
    auto it = node_ids.find(n);
    if (it != node_ids.end())
      return it->second;
    uint32_t id = writer.fresh_id();
    node_ids[n] = id;
    return id;
  }

  // Map a declaration to an ID that is stable across translation units.
  uint32_t usr_id(const Decl *d) {
    auto *field = dyn_cast<FieldDecl>(d);
    if (!field)
      return declaration_id(d);
    if (auto it = field_ids.find(field); it != field_ids.end())
      return it->second;

    // A header can declare Callback *run with a different signature in
    // each build. A use of p->run must join only to the field that the
    // compiler saw. Packing and bit widths can also change its layout.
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
    // One file can see int f(int x); first, another int f(int y) { ... }.
    // The first visible declaration and its parameter USR are local to
    // each translation unit. The function and slot identify x and y even
    // when the prototype leaves the name out or declares no parameters.
    if (const auto *param = dyn_cast<ParmVarDecl>(d)) {
      // A parameter inside a type such as void (*fp)(int x) does not
      // occupy a slot in the enclosing function.
      if (const auto *fd = dyn_cast_or_null<FunctionDecl>(param->getDeclContext())) {
        unsigned index = param->getFunctionScopeIndex();
        if (index < fd->getNumParams() && fd->getParamDecl(index) == param)
          if (uint32_t owner = usr_id(fd))
            return label("param:" + std::to_string(owner) + ":" + std::to_string(index));
      }
    }
    llvm::SmallString<128> usr;
    if (index::generateUSRForDecl(d, usr)) {
      // In `struct S { union { int a, b; }; };` a path to .b passes
      // through an unnamed field. Its declaration site identifies it.
      if (const auto *field = dyn_cast<FieldDecl>(d); field && field->isAnonymousStructOrUnion())
        return label("anonymous-field:" + std::to_string(usr_id(field->getParent())) + ":" +
                     source_site(field->getLocation()) + ":" + std::to_string(field->getFieldIndex()));
      return 0;
    }
    if (const auto *constant = dyn_cast<EnumConstantDecl>(d)) {
      const auto *ed = cast<EnumDecl>(constant->getDeclContext());
      return label("enum-constant:" + usr.str().str() + "@" + std::to_string(enum_definition_id(ed)));
    }
    // Clang can give static helpers in left/io.c and right/io.c the
    // same USR. Their local variables can also have the same offset.
    // Use the physical file of the definition, even when both files
    // include the same prototype.
    const Decl *site = nullptr;
    if (const auto *fd = dyn_cast<FunctionDecl>(d)) {
      // Two lambdas with the same signature in an inline function can
      // share a USR. Each lambda has its own parameters.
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

  // Two files can both declare `enum E { V };` with the same USR. Even in
  // a shared header, a flag can add a case or change the value of V. Keep
  // each switch and its constants tied to the definition that Clang saw.
  uint32_t enum_definition_id(const EnumDecl *ed) {
    auto [it, inserted] = enum_ids.try_emplace(ed, 0);
    if (inserted) {
      std::string key = "enum:" + source_site(ed->getLocation()) + macro_position(ed->getLocation());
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

  // In #define BOTH SCOPE(a) SCOPE(b), both copies of a local n in
  // SCOPE have the location of BOTH. Follow the token back through
  // each expansion to distinguish the two uses of SCOPE.
  std::string macro_position(SourceLocation loc) const {
    auto &sm = ctx.getSourceManager();
    std::string position;
    while (loc.isMacroID()) {
      // ID(SCOPE(a) SCOPE(b)) substitutes one argument. Both tokens
      // can start a new chunk of that argument, so the offset alone
      // can be zero for both. Keep the two original invocation sites.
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

  // An enum pointer can appear in a header before the enum is defined.
  // Its field still connects writes in one file to reads in another.
  // Keep the definition on the emitted type, but leave it out of the
  // field identity once we follow a pointer, even inside a callback.
  enum class TypeUse { Fact, Field, FieldPointee };

  // Clang's type USR can omit part of a C type. Carry those differences
  // through pointers, arrays and function signatures. For example, an
  // array of callbacks must still distinguish int (*)() from void (*)().
  // Cache each qualified type so that repeated uses of a nested callback
  // do not have to walk its entire signature again.
  const std::string &type_suffix(QualType type, TypeUse use = TypeUse::Fact) {
    auto [it, inserted] = type_suffixes[static_cast<unsigned>(use)].try_emplace(type.getAsOpaquePtr());
    auto &suffix = it->second;
    if (!inserted)
      return suffix;

    if (const auto *ed = type->getAsEnumDecl()) {
      // A file can use `enum E : int;` without seeing the definition.
      // Keep the USR for fixed underlying types so both files agree.
      if (use != TypeUse::FieldPointee && !ed->isFixed() && ed->isCompleteDefinition())
        suffix = "@" + std::to_string(enum_definition_id(ed));
    } else if (auto pointee = type->getPointeeType(); !pointee.isNull()) {
      auto child = use == TypeUse::Fact ? use : TypeUse::FieldPointee;
      if (const auto &part = type_suffix(pointee, child); !part.empty())
        suffix = ":ptr(" + part + ")";
    } else if (const auto *array = ctx.getAsArrayType(type)) {
      if (const auto &part = type_suffix(array->getElementType(), use); !part.empty())
        suffix = ":array(" + part + ")";
      // A VLA bound belongs to its declaration. Two bounds at the
      // same macro invocation can still refer to different expressions.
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
      // In pre-C23 C, f() has no prototype. Its USR omits even the
      // return type. Use the same ID that func_ret_types will emit.
      if (const auto *proto = dyn_cast<FunctionProtoType>(fn)) {
        const auto &ret = type_suffix(fn->getReturnType(), use);
        if (!ret.empty())
          suffix = ":return(" + ret + ")";
        // AArch64 callbacks can require streaming mode on entry.
        if (unsigned attrs = proto->getAArch64SMEAttributes())
          suffix += ":sme" + std::to_string(attrs);
        for (unsigned i = 0; i < proto->getNumParams(); ++i) {
          const auto &part = type_suffix(proto->getParamType(i), use);
          auto info = proto->getExtParameterInfo(i).getOpaqueValue();
          if (!part.empty() || info)
            suffix += ":param" + std::to_string(i) + "(" + std::to_string(info) + part + ")";
        }
      } else {
        suffix = ":unprototyped:" + std::to_string(type_id(fn->getReturnType(), use));
      }

      // A pointer to a noreturn function must not give an ordinary
      // callback the same attribute. Calling conventions also affect
      // which functions can be called through a pointer.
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
    // Two blocks in a macro can both define struct Tmp. A forward
    // declaration and its definition share the first declaration site.
    if (auto *tag = type->getAsTagDecl(); tag && tag->getDeclContext()->isFunctionOrMethod()) {
      auto loc = tag->getCanonicalDecl()->getLocation();
      suffix += ":local(" + source_site(loc) + macro_position(loc) + ")";
    }
    if (type.hasAddressSpace())
      suffix += ":as" + std::to_string(static_cast<unsigned>(type.getAddressSpace()));
    return suffix;
  }

  // Map a type to an id that is stable across translation units.
  // Returns 0 (the null id) when the type has no USR.
  uint32_t type_id(QualType qt, TypeUse use = TypeUse::Fact) {
    if (qt.isNull())
      return 0;
    auto canonical = qt.getCanonicalType();
    llvm::SmallString<128> usr;
    if (index::generateUSRForType(canonical, ctx, usr))
      return 0;
    return label("type:" + usr.str().str() + type_suffix(canonical, use));
  }

  // Record a node's source span under an already-known id (e.g. a usr).
  template <class Node> void emit_location(uint32_t id, const Node *n) {
    ::emit_location(writer, ctx.getSourceManager(), ctx.getLangOpts(), id,
                    CharSourceRange::getTokenRange(n->getBeginLoc(), n->getEndLoc()));
  }

  // Used with expression node to mint an id, record its source span, and
  // return the id.
  uint32_t emit_location_by_node_id(Expr *e) {
    uint32_t id = node_id(e);
    emit_location(id, e);
    return id;
  }

  // Write an expression's source text, flattened to a single line, under an
  // already created id.
  void emit_expr_text(uint32_t id, Expr *e) {
    SourceManager &sm = ctx.getSourceManager();
    llvm::StringRef raw =
        Lexer::getSourceText(CharSourceRange::getTokenRange(e->getSourceRange()), sm, ctx.getLangOpts());
    // A subexpression inside a macro need not correspond to a contiguous
    // source range. Prefer the argument as written when the macro wraps it
    // in parentheses. Otherwise print the AST with the arguments substituted.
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

    // .facts are tab-separated, one row per line, so we need to flatten any
    // tab/newline.
    writer.row(Rel::expr_text, id, flatten_ws(raw), enc_func());
  }

  // Fold a constant expression into a string
  void emit_const_value(uint32_t id, Expr *e) {
    if (auto *sl = dyn_cast<StringLiteral>(e)) {
      std::string content;
      if (sl->getCharByteWidth() == 1) {
        content = sl->getString().str();
      } else {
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
    // C headers commonly define NULL as ((void *)0). Preserve the value
    // on that pointer expression so it joins directly to the assignment.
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

    // In const volatile int *restrict p, restrict belongs to the pointer.
    // The recursive call for its pointee records const and volatile.
    // Clang carries an array's element qualifiers on the canonical array
    // too. Report them once, on the element reached by the Array edge.
    if (!qt->isArrayType()) {
      if (qt.isConstQualified())
        writer.row(Rel::type_qualifiers, id, "const");
      if (qt.isVolatileQualified())
        writer.row(Rel::type_qualifiers, id, "volatile");
      if (qt.isRestrictQualified())
        writer.row(Rel::type_qualifiers, id, "restrict");
    }

    // If this type carries top-level qualifier (e.g. `const int`), emit the
    // base type and link it to the derived type so we can see this qualified
    // type is const applied to that bare type.
    if (qt.hasLocalQualifiers()) {
      if (uint32_t base_id = emit_type(qt.getUnqualifiedType()))
        writer.row(Rel::derived_types, id, qt.getQualifiers().getAsString(), base_id);
    }

    // Pointer types (e.g. `int *`, `char **`) are derived from their pointee type,
    // so emit the pointee type and link it to the pointer type.
    auto ptype = qt->getPointeeType();
    if (!ptype.isNull()) {
      // Emit type so the pointee gets its own `types` node, and
      // recurses so `char **` fully decomposes.
      auto element_id = emit_type(ptype);
      if (element_id)
        writer.row(Rel::derived_types, id, type_kind(qt), element_id);
      // Write pointer size
      auto sz = ctx.getTypeSizeInCharsIfKnown(qt);
      int64_t size = sz ? sz->getQuantity() : 0; // 0 for void / incomplete
      int64_t align = sz ? ctx.getTypeAlignInChars(qt).getQuantity() : 0;
      writer.row(Rel::pointer_sizes, id, size, align);
    }

    // Array types (e.g. `int[3]`, `char[]`) are derived from their element type,
    // so emit the element type and link it to the array type.
    if (auto atype = ctx.getAsArrayType(qt)) {
      auto element_id = emit_type(atype->getElementType());
      if (element_id)
        writer.row(Rel::derived_types, id, type_kind(qt), element_id);
      // Get array size if known
      if (auto const_array = dyn_cast<ConstantArrayType>(atype)) {
        auto sz = ctx.getTypeSizeInCharsIfKnown(qt);
        int64_t size = sz ? sz->getQuantity() : 0; // 0 for void / incomplete
        int64_t align = sz ? ctx.getTypeAlignInChars(qt).getQuantity() : 0;
        writer.row(Rel::array_sizes, id, const_array->getSize().getZExtValue(), size, align);
      }
    }

    // Both parts of _Complex double have type double. The size belongs
    // to the pair, while its alignment can match a single component.
    if (auto *complex_type = qt->getAs<ComplexType>()) {
      if (auto element = emit_type(complex_type->getElementType()))
        writer.row(Rel::derived_types, id, "Complex", element);
      if (!qt->isDependentType())
        writer.row(Rel::complex_sizes, id, ctx.getTypeSizeInChars(qt).getQuantity(),
                   ctx.getTypeAlignInChars(qt).getQuantity());
    }

    // A three-element float vector can occupy 16 bytes. The lane count
    // excludes padding, but sizeof includes it.
    if (auto *vector = qt->getAs<VectorType>()) {
      if (auto element = emit_type(vector->getElementType()))
        writer.row(Rel::derived_types, id, "Vector", element);
      if (!qt->isDependentType())
        writer.row(Rel::vector_sizes, id, vector->getNumElements(), ctx.getTypeSizeInChars(qt).getQuantity(),
                   ctx.getTypeAlignInChars(qt).getQuantity());
    }

    // Builtin types (e.g. `int`, `char`, `void`)
    if (const BuiltinType *bt = qt->getAs<BuiltinType>()) {
      auto sz = ctx.getTypeSizeInCharsIfKnown(qt);
      int64_t size = sz ? sz->getQuantity() : 0; // 0 for void / incomplete
      int64_t align = sz ? ctx.getTypeAlignInChars(qt).getQuantity() : 0;
      writer.row(Rel::builtin_types, id, builtin_kind(bt), size, type_sign(qt), align);
    }

    // User-defined types (struct/class/union/enum)
    if (auto decl_type = qt->getAsTagDecl()) {
      writer.row(Rel::user_types, id, decl_kind(qt));
      if (auto sz = ctx.getTypeSizeInCharsIfKnown(qt))
        writer.row(Rel::user_type_sizes, id, sz->getQuantity(), ctx.getTypeAlignInChars(qt).getQuantity());
    }

    // Function types (e.g. `int(int, char)`, `void()`)
    if (qt->isFunctionType()) {
      if (auto ft = qt->getAs<FunctionType>()) {
        auto ret_id = emit_type(ft->getReturnType());
        if (ret_id)
          writer.row(Rel::func_ret_types, id, ret_id);
        if (auto fpt = dyn_cast<FunctionProtoType>(ft)) {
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

  // Record an as-written type spelling, but only when it differs from the canonical
  // type, i.e. a typedef/nickname was actually used.
  void emit_written_type(uint32_t id, QualType qt) {
    if (qt.isNull())
      return;
    std::string written = flatten_ws(qt.getAsString());
    if (written != flatten_ws(qt.getCanonicalType().getAsString()))
      writer.row(Rel::written_type, id, written);
  }

  // In format(printf, FMT, 2), the spelling FMT and its integer value
  // answer different questions. Read values from the attribute even when
  // a macro leaves no continuous source range to split into arguments.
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
      // Clang sorts these indexes. In nonnull(3, 1) the first written
      // argument is 3, so a sorted position would link 1 to the wrong text.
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
    } else if (auto *alignment = dyn_cast<AlignedAttr>(a)) {
      // _Alignas(double) names a type. With aligned(sizeof(double)),
      // the visitor walks the expression and records its folded value.
      if (alignment->isAlignmentExpr()) {
        if (auto *expr = alignment->getAlignmentExpr()) {
          expression_owner(id, expr, "Alignment");
          writer.row(Rel::attribute_arg_exprs, id, 0, node_id(expr));
        }
      } else if (auto *type = alignment->getAlignmentType()) {
        type_operands(id, type->getTypeLoc());
        if (auto tid = emit_type(type->getType()))
          writer.row(Rel::attribute_arg_types, id, 0, tid);
      }
    }
  }

  // Emit each source-written attribute on a declaration.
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

    emit_attribute_values(attr_id, a);

    // In section("a,b"), the comma belongs to the string. Split at
    // comma tokens in the outer argument list, keeping the source text
    // between delimiters. The raw lexer needs a NUL after the last byte.
    if (!text.contains('('))
      return;
    std::string source = text.str();
    auto begin = source.c_str();
    // An attribute passed to a macro can have a macro location even
    // when its entire argument list is available in the source file.
    auto file_loc = ctx.getSourceManager().getFileLoc(a->getLocation());
    Lexer lexer(file_loc, ctx.getLangOpts(), begin, begin, begin + source.size());
    unsigned depth = 0, pos = 0;
    size_t start = 0;
    // In message="x=y" only the first equals sign introduces a value.
    // Other attributes can contain ordinary assignment expressions.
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
      // A function or variable already has its written attribute on
      // the earlier declaration. For tags we visit only the definition,
      // which can inherit alignment from a forward declaration.
      if (a->isInherited() && !isa<TagDecl>(d) && in_project(a->getLocation(), ctx.getSourceManager()))
        continue;
      emit_attr(id, a);
    }
  }

  // The range of a field can stop before its type attributes. In
  // int v __attribute__((vector_size(16))); ///< lanes
  // there is no declaration Attr to tell us where the list ends.
  // Scan tokens so comments and commas inside arguments are harmless.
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
        // VEC(16) can expand to vector_size(16) without leaving an Attr.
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

  // A trailing comment can share a line with several members. In
  // enum E { A, B }; ///< docs for E
  // the closing brace separates the comment from both A and B.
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
      // For a macro such as int x ATTR; use the invocation's end.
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

    // In int x, y; both fields start at int. A leading comment
    // describes the first declarator. A trailing one can document y.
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

  llvm::DenseSet<std::pair<const DeclContext *, SourceLocation>> documented_starts;

  // Link a declaration's documentation comment (if any) to the entity it documents.
  void emit_comment_binding(uint32_t entity_id, const Decl *d) {
    const RawComment *rc = isa<EnumConstantDecl, FieldDecl>(d) ? member_comment(d) : ctx.getRawCommentForAnyRedecl(d);
    if (rc)
      tracer.bind_comment(rc->getSourceRange(), entity_id);
  }

  // ODRHash alone can treat "return K" as unchanged when a command
  // changes the value of K or selects a different declaration of K.
  class Dependencies : public ConstDynamicRecursiveASTVisitor {
    FactVisitor &visitor;
    ODRHash &hash;

  public:
    Dependencies(FactVisitor &visitor, ODRHash &hash) : visitor(visitor), hash(hash) {}

    llvm::FoldingSetNodeID sites;

    void add_span(SourceRange range) {
      // The same code can occur on different lines in #if and #else.
      const auto &sm = visitor.ctx.getSourceManager();
      for (auto loc : {range.getBegin(), range.getEnd()}) {
        auto pl = sm.getPresumedLoc(loc);
        if (pl.isValid()) {
          sites.AddInteger(pl.getLine());
          sites.AddInteger(pl.getColumn());
        }
      }
    }

    void add_attributes(const Decl *decl) {
      if (const auto *fn = dyn_cast<FunctionDecl>(decl)) {
        // A shared header can declare static int f(int) and leave each
        // source file to define it. Record the prototype for each owner.
        if (fn->getFormalLinkage() == Linkage::Internal)
          sites.AddInteger(visitor.usr_id(fn));
        sites.AddInteger(static_cast<unsigned>(fn->getStorageClass()));
        sites.AddBoolean(fn->isInlineSpecified());
        sites.AddBoolean(written_noreturn(fn));
        sites.AddBoolean(fn->isNoReturn());
        sites.AddBoolean(fn->hasWrittenPrototype());
        sites.AddBoolean(fn->hasInheritedPrototype());
      }
      // A macro can choose extern or no storage class at the same
      // source position without changing the type or variable ID.
      if (auto *var = dyn_cast<VarDecl>(decl))
        sites.AddInteger(static_cast<unsigned>(var->getStorageClass()));
      for (auto *attr : decl->attrs()) {
        sites.AddInteger(static_cast<unsigned>(attr->getKind()));
        std::string text;
        llvm::raw_string_ostream out(text);
        attr->printPretty(out, visitor.ctx.getPrintingPolicy());
        sites.AddString(text);
      }
    }

    bool VisitDecl(const Decl *decl) override {
      if (auto *tag = dyn_cast<TagDecl>(decl)) {
        auto it = visitor.decl_index.scopes.find(tag);
        sites.AddString(it == visitor.decl_index.scopes.end() ? type_scope(tag) : it->second);
      }
      add_span(decl->getSourceRange());
      if (auto *fd = dyn_cast<FunctionDecl>(decl))
        if (auto *alias = visitor.function_alias(fd))
          sites.AddInteger(visitor.alias_id(alias));
      // A macro can rename a prototype parameter without changing its type.
      if (auto *param = dyn_cast<ParmVarDecl>(decl))
        sites.AddString(param->getName());
      add_attributes(decl);
      if (const auto *ed = dyn_cast<EnumDecl>(decl); ed && ed->isCompleteDefinition())
        sites.AddInteger(visitor.enum_definition_id(ed));
      return true;
    }

    bool VisitStmt(const Stmt *stmt) override {
      // Two commands can expand different macros to the same value.
      if (auto use = visitor.generating_macro(stmt))
        sites.AddInteger(use);
      if (auto *expr = dyn_cast<Expr>(stmt))
        visitor.macro_tokens(expr, [&](uint32_t use) { sites.AddInteger(use); });
      add_span(stmt->getSourceRange());
      return true;
    }

    bool VisitDeclRefExpr(const DeclRefExpr *ref) override {
      auto *decl = ref->getDecl();
      sites.AddInteger(visitor.usr_id(decl));
      add_attributes(decl);
      if (auto *constant = dyn_cast<EnumConstantDecl>(decl))
        hash.AddStructuralValue(APValue(constant->getInitVal()));
      return true;
    }

    // A packing option changes offsets even when the record and
    // all its member expressions have exactly the same source text.
    bool VisitFieldDecl(const FieldDecl *field) override {
      sites.AddInteger(visitor.usr_id(field));
      return true;
    }

    bool VisitMemberExpr(const MemberExpr *ref) override {
      if (isa<FieldDecl, EnumConstantDecl>(ref->getMemberDecl()))
        sites.AddInteger(visitor.usr_id(ref->getMemberDecl()));
      return true;
    }

    // In `struct Outer { struct Pair obj; } x = {1, 2};` a flag can
    // reorder Pair's fields without changing Outer or the initializer.
    // Follow fields and array elements since their braces can be omitted.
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

    // Two union members can have the same offset. A different -D
    // selection must still keep the two field references separate.
    bool VisitOffsetOfExpr(const OffsetOfExpr *expr) override {
      for (unsigned i = 0; i < expr->getNumComponents(); ++i) {
        const auto &part = expr->getComponent(i);
        if (part.getKind() == OffsetOfNode::Field)
          sites.AddInteger(visitor.usr_id(part.getField()));
      }
      return true;
    }

    bool VisitExpr(const Expr *expr) override {
      auto type = expr->getType();
      if (type.isNull())
        return true;
      hash.AddQualType(type.getCanonicalType());
      sites.AddString(visitor.type_suffix(type.getCanonicalType()));
      // Check values supplied by the surrounding declaration or target.
      // Folding every enclosing operator would repeatedly evaluate long
      // macro expansions already covered by the structural hash.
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

    bool VisitTypeLoc(TypeLoc loc) override {
      if (!loc.isNull()) {
        // Two commands can supply different bounds in int a[N] while
        // the adjusted parameter type stays int * in both commands.
        if (auto array = loc.getAs<ArrayTypeLoc>()) {
          sites.AddInteger(static_cast<unsigned>(array.getTypePtr()->getSizeModifier()));
          if (auto *bound = array.getSizeExpr())
            hash.AddStmt(bound);
        }
        if (auto alias = loc.getAs<TypedefTypeLoc>())
          sites.AddInteger(visitor.alias_id(alias.getTypePtr()->getDecl()));
        // With an unqualified operand, typeof(x) and typeof_unqual(x)
        // produce the same type. A macro can choose either at this site.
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

  // What makes two walks of a declaration "the same one", for the dedup gate.
  // Empty means do not gate.
  //
  // The key includes the resolved dependencies and sites above, plus these fields.
  //   kind  what sort of declaration, so two different ones written at the
  //         same spot by one macro cannot collide.
  //   usr   the entity, when it has a name. A prototype and its definition
  //         share one, so this alone would let the first prototype seen
  //         suppress the definition.
  //   loc   which declaration of that entity this is, so prototype and
  //         definition stay apart. Also the whole identity for the unnamed
  //         kinds, like a static assertion.
  //   hash  what the declaration actually says. Two files that include a
  //         header under different -D flags parse different code from the same
  //         line; without this the first one seen would silently win. ODRHash
  //         is computed from contents, so two passes over the same text agree.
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
      // A struct carries expressions in its field types: `BYTE b[MAX_SIZE]` is
      // an array bound, and a macro like MAX_SIZE expands to thousands of
      // nodes. A forward declaration holds nothing, so leave it alone.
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
      // `_Static_assert(cond, "...")` holds a whole expression and has no name
      // at all, so it is keyed on where it is written and what it asserts.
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
    deps.TraverseDecl(d);

    // Named declarations add their entity; the unnamed ones rely on kind + loc.
    llvm::SmallString<128> usr;
    if (const auto *nd = dyn_cast<NamedDecl>(d))
      index::generateUSRForDecl(nd, usr);

    std::string where = source_site(d->getLocation());
    if (where.empty())
      return "";
    return std::string(kind) + ":" + usr.str().str() + "@" + where + "#" + std::to_string(hash.CalculateHash()) + ":" +
           std::to_string(deps.sites.ComputeHash());
  }

  std::string source_site(SourceLocation loc) const {
    SourceManager &sm = ctx.getSourceManager();
    PresumedLoc pl = sm.getPresumedLoc(loc);
    if (pl.isInvalid())
      return "";
    // Absolute and normalized, like emit_location: each translation unit is
    // compiled from its own directory, so the same header can be spelled
    // differently in each, and two spellings of one path would never match.
    llvm::SmallString<256> path(pl.getFilename());
    sm.getFileManager().makeAbsolutePath(path);
    return std::filesystem::path(std::string(path)).lexically_normal().string() + ":" + std::to_string(pl.getLine()) +
           ":" + std::to_string(pl.getColumn());
  }

  ASTContext &ctx;
  PPTracer &tracer;
  FactWriter &writer;
  DeclarationIndex decl_index{ctx.getSourceManager()};
  const FunctionDecl *current_function = nullptr;
  const Stmt *current_block = nullptr;
  uint32_t current_function_id = 0;
  std::unordered_map<const void *, uint32_t> node_ids;
  std::unordered_map<const TypedefNameDecl *, uint32_t> aliases;
  std::unordered_set<uint32_t> emitted_aliases;
  llvm::SmallPtrSet<const FunctionDecl *, 32> emitted_functions;
  llvm::SmallPtrSet<const EnumDecl *, 8> referenced_enums;
  llvm::DenseMap<const FieldDecl *, uint32_t> field_ids;
  std::unordered_map<const EnumDecl *, uint32_t> enum_ids;
  std::unordered_map<const void *, std::string> type_suffixes[3];
  std::vector<const Stmt *> loops_switches;
};
