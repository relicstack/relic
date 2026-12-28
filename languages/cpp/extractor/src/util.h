// Small, stateless helpers for the relic extractor: classify AST nodes into the
// kind strings the .facts format uses, and sanitize source text. None of these
// touch the writer or visitor state, so they live apart from the extraction
// machinery in fact_visitor.h.
#pragma once

#include "clang/AST/Decl.h"
#include "clang/AST/DeclCXX.h"
#include "clang/AST/Expr.h"
#include "clang/AST/ExprCXX.h"
#include "clang/AST/Stmt.h"
#include "clang/AST/StmtCXX.h"
#include "clang/Basic/FileManager.h"
#include "clang/Basic/SourceManager.h"
#include "llvm/ADT/SmallString.h"
#include "llvm/ADT/StringRef.h"
#include "llvm/Support/CommandLine.h"
#include <cctype>
#include <filesystem>
#include <string>

using namespace clang;

// Only declarations under this directory are extracted.
extern llvm::cl::opt<std::string> ProjectRoot;

// The specific kind of a variable declaration. Classified by scope, not
// storage: a `static` local still has global *storage* but is a local variable,
// so it is "Local" (matching how a function-local is normally understood).
inline const char *var_kind(const VarDecl *vd) {
  if (isa<ParmVarDecl>(vd))
    return "Parameter";
  if (vd->isLocalVarDecl()) // block scope, including static locals
    return "Local";
  return "Global";
}

// The storage-class specifier as written on a declaration, or "" when none was
// written.
inline const char *storage_spec(StorageClass sc) {
  switch (sc) {
  case SC_Static:
    return "static";
  case SC_Extern:
    return "extern";
  case SC_Register:
    return "register";
  default:
    return "";
  }
}

// Whether a variable declaration is the definition, a tentative definition
// (a file-scope `int x;` with no initializer), or just a declaration
// (`extern int x;`).
inline const char *var_def_kind(const VarDecl *vd) {
  switch (vd->isThisDeclarationADefinition()) {
  case VarDecl::Definition:
    return "definition";
  case VarDecl::TentativeDefinition:
    return "tentative";
  default:
    return "declaration";
  }
}

// The specific kind of a call expression.
inline const char *call_kind(const CallExpr *ce) {
  if (isa<CXXMemberCallExpr>(ce))
    return "Method";
  if (isa<CXXOperatorCallExpr>(ce))
    return "Operator";
  return "Function";
}

// Flatten tabs and newlines to spaces so a string is safe as a single field in
// the tab-separated, one-row-per-line .facts format.
inline std::string flatten_ws(llvm::StringRef raw) {
  std::string out;
  out.reserve(raw.size());
  for (char c : raw)
    out.push_back((c == '\t' || c == '\n' || c == '\r') ? ' ' : c);
  return out;
}

// Classify a comment by its opening: doc (///, //!, /**, /*!), a line comment (//), or a
// block comment (/* */).
inline const char *comment_kind(llvm::StringRef t) {
  if (t.starts_with("///") || t.starts_with("//!") || t.starts_with("/**") || t.starts_with("/*!"))
    return "doc";
  if (t.starts_with("//"))
    return "line";
  return "block";
}

// The specific kind of a function declaration.
inline const char *func_kind(const FunctionDecl *fd) {
  if (isa<CXXConstructorDecl>(fd))
    return "Constructor";
  if (isa<CXXDestructorDecl>(fd))
    return "Destructor";
  if (isa<CXXMethodDecl>(fd))
    return "Method";
  return "Function";
}

// The kind string for a statement, usually Clang's statement class name. `if
// constexpr`, `if consteval`, and `if !consteval` are all one IfStmt class in
// Clang, so split them into distinct kinds; otherwise a query cannot tell them
// from a plain `if`. See docs/stmt-kinds.md.
inline const char *stmt_kind(const Stmt *s) {
  if (const auto *is = dyn_cast<IfStmt>(s)) {
    if (is->isConstexpr())
      return "ConstexprIfStmt";
    if (is->isConsteval())
      return is->isNegatedConsteval() ? "NegatedConstevalIfStmt" : "ConstevalIfStmt";
  }
  return s->getStmtClassName();
}

// Return the same Decl for a parameter no matter which declaration or definition
// of its function it appears in. This will lead to consistent USRs for parameters
// across translation units, and consistent node ids for parameters across
// declarations of the same function.
inline const Decl *canonical_param(const ParmVarDecl *p) {
  // Not every parameter belongs to a function: `void (*fp)(int x);` declares
  // one inside a type, with no function to canonicalize against.
  const auto *fd = dyn_cast_or_null<FunctionDecl>(p->getDeclContext());
  if (!fd)
    return p;
  // The first declaration is the one that minted the USR, so it is the canonical
  // one. This returns the same whether decl asks or def asks.
  const FunctionDecl *first = fd->getCanonicalDecl();
  // Get the parameter index.
  unsigned i = p->getFunctionScopeIndex();
  // Account for C allowing fewer parameters in a declaration than the
  // definition has.
  if (!first || i >= first->getNumParams())
    return p;
  return first->getParamDecl(i);
}

// Operator-specific kind name for a binary operator, so exprs distinguishes
// `a + b` from `a - b` (Clang keeps them as one BinaryOperator class, split
// only by opcode). Covers plain, compound-assign, and `=`.
inline const char *binop_kind(BinaryOperatorKind op) {
  switch (op) {
  case BO_Mul:
    return "Mul";
  case BO_Div:
    return "Div";
  case BO_Rem:
    return "Rem";
  case BO_Add:
    return "Add";
  case BO_Sub:
    return "Sub";
  case BO_Shl:
    return "Shl";
  case BO_Shr:
    return "Shr";
  case BO_LT:
    return "LT";
  case BO_GT:
    return "GT";
  case BO_LE:
    return "LE";
  case BO_GE:
    return "GE";
  case BO_EQ:
    return "EQ";
  case BO_NE:
    return "NE";
  case BO_And:
    return "BitAnd";
  case BO_Xor:
    return "BitXor";
  case BO_Or:
    return "BitOr";
  case BO_LAnd:
    return "LAnd";
  case BO_LOr:
    return "LOr";
  case BO_Assign:
    return "Assign";
  case BO_MulAssign:
    return "MulAssign";
  case BO_DivAssign:
    return "DivAssign";
  case BO_RemAssign:
    return "RemAssign";
  case BO_AddAssign:
    return "AddAssign";
  case BO_SubAssign:
    return "SubAssign";
  case BO_ShlAssign:
    return "ShlAssign";
  case BO_ShrAssign:
    return "ShrAssign";
  case BO_AndAssign:
    return "AndAssign";
  case BO_XorAssign:
    return "XorAssign";
  case BO_OrAssign:
    return "OrAssign";
  case BO_Comma:
    return "Comma";
  case BO_PtrMemD:
    return "PtrMemD";
  case BO_PtrMemI:
    return "PtrMemI";
  case BO_Cmp:
    return "Cmp";
  }
  return "BinaryOperator";
}

// Operator kind for a binary operator, refining pointer arithmetic that the opcode alone
// hides: `p + i` / `i + p` -> "PointerAdd", `p - i` -> "PointerSub", `p - q` -> "PointerDiff".
// Everything else defers to the opcode-based binop_kind above.
inline const char *binop_kind(const BinaryOperator *bo) {
  BinaryOperatorKind op = bo->getOpcode();
  bool lhs_ptr = bo->getLHS()->getType()->isPointerType();
  bool rhs_ptr = bo->getRHS()->getType()->isPointerType();
  if (op == BO_Add && (lhs_ptr || rhs_ptr))
    return "PointerAdd";
  if (op == BO_Sub && lhs_ptr)
    return rhs_ptr ? "PointerDiff" : "PointerSub";
  return binop_kind(op);
}

// Operator-specific kind name for a unary operator, so exprs distinguishes
// deref
// `*p` from address-of `&x` etc. (again one UnaryOperator class in Clang).
inline const char *unop_kind(UnaryOperatorKind op) {
  switch (op) {
  case UO_PostInc:
    return "PostInc";
  case UO_PostDec:
    return "PostDec";
  case UO_PreInc:
    return "PreInc";
  case UO_PreDec:
    return "PreDec";
  case UO_AddrOf:
    return "AddrOf";
  case UO_Deref:
    return "Deref";
  case UO_Plus:
    return "Plus";
  case UO_Minus:
    return "Minus";
  case UO_Not:
    return "Not"; // ~ (bitwise)
  case UO_LNot:
    return "LNot"; // ! (logical)
  case UO_Real:
    return "Real";
  case UO_Imag:
    return "Imag";
  case UO_Extension:
    return "Extension";
  case UO_Coawait:
    return "Coawait";
  }
  return "UnaryOperator";
}

// The value category of an expression: an lvalue names a storage location, an
// xvalue an expiring object, a prvalue a plain value.
inline const char *value_cat(const Expr *e) {
  if (e->isLValue())
    return "lvalue";
  if (e->isXValue())
    return "xvalue";
  return "prvalue";
}

inline const char *type_kind(QualType qt) {
  // Sugar / specific node kinds first. These check the raw node (isa on
  // getTypePtr), so they must run before the isXType() predicates below, which
  // desugar to the canonical type - otherwise a typedef of a pointer would be
  // reported as "Pointer", never "Typedef".
  if (isa<TypedefType>(qt.getTypePtr()))
    return "Typedef";
  if (isa<AttributedType>(qt.getTypePtr()))
    return "Attributed";
  if (isa<DecayedType>(qt.getTypePtr()))
    return "Decayed";
  if (isa<PackExpansionType>(qt.getTypePtr()))
    return "PackExpansion";
  if (isa<SubstTemplateTypeParmPackType>(qt.getTypePtr()))
    return "SubstTemplatePack";
  if (isa<AutoType>(qt.getTypePtr()))
    return "Auto";
  if (isa<DeducedTemplateSpecializationType>(qt.getTypePtr()))
    return "DeducedTemplateSpecialization";
  if (isa<InjectedClassNameType>(qt.getTypePtr()))
    return "InjectedClassName";
  if (isa<UnaryTransformType>(qt.getTypePtr()))
    return "UnaryTransform";

  // Structural kinds. These desugar to the canonical type.
  if (qt->isPointerType())
    return "Pointer";
  if (qt->isReferenceType())
    return "Reference";
  if (qt->isArrayType())
    return "Array";
  if (qt->isFunctionType())
    return "Function";
  if (qt->isRecordType())
    return "Record";
  if (qt->isEnumeralType())
    return "Enum";
  if (qt->isBuiltinType())
    return "Builtin";
  if (qt->isTemplateTypeParmType())
    return "TemplateParam";
  if (qt->isDependentType())
    return "Dependent";
  if (qt->isVectorType())
    return "Vector";
  if (qt->isExtVectorType())
    return "ExtVector";
  if (qt->isMemberPointerType())
    return "MemberPointer";

  // catch-all
  return qt->getTypeClassName();
}

inline const char *type_sign(QualType qt) {
  if (qt->isSignedIntegerType())
    return "Signed";
  if (qt->isUnsignedIntegerType())
    return "Unsigned";
  return "None";
}

// A stable tag for which builtin a type is (Clang's BuiltinType::Kind), so `int` and `long`
// stay distinct even when they share size and sign. "Other" covers exotic (OpenCL / SVE /
// etc) builtins not relevant to C.
inline const char *builtin_kind(const BuiltinType *bt) {
  switch (bt->getKind()) {
  case BuiltinType::Void:
    return "Void";
  case BuiltinType::Bool:
    return "Bool";
  case BuiltinType::Char_U:
    return "Char_U";
  case BuiltinType::UChar:
    return "UChar";
  case BuiltinType::Char_S:
    return "Char_S";
  case BuiltinType::SChar:
    return "SChar";
  case BuiltinType::Short:
    return "Short";
  case BuiltinType::UShort:
    return "UShort";
  case BuiltinType::Int:
    return "Int";
  case BuiltinType::UInt:
    return "UInt";
  case BuiltinType::Long:
    return "Long";
  case BuiltinType::ULong:
    return "ULong";
  case BuiltinType::LongLong:
    return "LongLong";
  case BuiltinType::ULongLong:
    return "ULongLong";
  case BuiltinType::Int128:
    return "Int128";
  case BuiltinType::UInt128:
    return "UInt128";
  case BuiltinType::Float:
    return "Float";
  case BuiltinType::Double:
    return "Double";
  case BuiltinType::LongDouble:
    return "LongDouble";
  case BuiltinType::Float16:
    return "Float16";
  case BuiltinType::Float128:
    return "Float128";
  case BuiltinType::WChar_S:
    return "WChar_S";
  case BuiltinType::WChar_U:
    return "WChar_U";
  case BuiltinType::Char8:
    return "Char8";
  case BuiltinType::Char16:
    return "Char16";
  case BuiltinType::Char32:
    return "Char32";
  case BuiltinType::NullPtr:
    return "NullPtr";
  default:
    return "Other";
  }
}

// The tag kind of a struct/union/class/enum type, capitalized to match relic's
// kind convention ("Struct", "Union", "Class", "Enum"). Empty for non-tag types.
inline std::string decl_kind(QualType qt) {
  const TagDecl *td = qt->getAsTagDecl();
  if (!td)
    return "";
  std::string kind = td->getKindName().str(); // "struct" | "union" | "class" | "enum"
  if (!kind.empty())
    kind[0] = std::toupper(static_cast<unsigned char>(kind[0]));
  return kind;
}

// Is this location part of the project? Compared by path component.
// A location with no file (the translation unit itself, compiler builtins)
// counts as inside, so traversal can reach the real declarations underneath it.
inline bool in_project(SourceLocation loc, SourceManager &sm) {
  if (ProjectRoot.empty())
    return true;
  PresumedLoc pl = sm.getPresumedLoc(loc);
  if (pl.isInvalid())
    return true;

  llvm::SmallString<256> path(pl.getFilename());
  sm.getFileManager().makeAbsolutePath(path);
  auto file = std::filesystem::path(std::string(path)).lexically_normal();
  auto root = std::filesystem::path(std::string(ProjectRoot)).lexically_normal();
  auto rel = file.lexically_relative(root);
  return !rel.empty() && *rel.begin() != "..";
}