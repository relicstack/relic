// These functions classify Clang nodes and prepare source text for
// the `.facts` files. The functions do not read or change the state of
// `FactWriter` or `FactVisitor`. See `fact_visitor.h` for the traversal
// of the abstract syntax tree (AST).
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

// `ProjectRoot` limits which declarations and preprocessor events Relic records.
extern llvm::cl::opt<std::string> ProjectRoot;

// Classify a variable by scope. For example, a `static` variable inside
// a function keeps its value between calls. The name still has block
// scope, so Relic records `"Local"` in `variables`. A block declaration
// such as `extern int x;` also gives `"Local"`, even when the object
// has external linkage. A `static` data member of a C++ class has no
// local scope. Relic records `"Global"` for that member.
inline const char *var_kind(const VarDecl *vd) {
  if (isa<ParmVarDecl>(vd))
    return "Parameter";
  if (vd->isLocalVarDecl()) // Include `static` variables with block scope.
    return "Local";
  return "Global";
}

// Select the storage class for `decl_specifiers` and `decl_site_specifiers`.
// Use `static`, `extern` or `register` when the declaration specifies one
// of these classes. An empty string tells the caller to omit the row
// for other values, including `auto`, or for an omitted storage class.
// Clang records `thread_local` separately.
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

// Classify each declaration separately. For example, at file scope in C,
// `extern int x;` gives `"declaration"` and `int x;` gives `"tentative"`.
// The declaration `int x = 1;` supplies a value and gives `"definition"`.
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

// Classify a direct call for `calls` so a query can find method and
// operator calls separately. For example, use the C++ declarations
// `struct S { void run(); int operator+(int); }; S s; void f();`.
// In a function body, `s.run()` gives `"Method"`, `s + 1` gives `"Operator"`
// and `f()` gives `"Function"`.
inline const char *call_kind(const CallExpr *ce) {
  if (isa<CXXMemberCallExpr>(ce))
    return "Method";
  if (isa<CXXOperatorCallExpr>(ce))
    return "Operator";
  return "Function";
}

// Replace tabs and line breaks with spaces. A source excerpt must fit
// in one field of a tab-separated fact file. For command arguments,
// `FactWriter` uses its private function `fact_text` so the reader can
// recover the original tabs and line breaks.
inline std::string flatten_ws(llvm::StringRef raw) {
  std::string out;
  out.reserve(raw.size());
  for (char c : raw)
    out.push_back((c == '\t' || c == '\n' || c == '\r') ? ' ' : c);
  return out;
}

// Use the opening characters to classify a comment. Check documentation
// markers (`///`, `//!`, `/**` and `/*!`) first. Even `/**/` and `////`
// give `"doc"`. Otherwise, `//` gives `"line"` and `/*` gives `"block"`.
inline const char *comment_kind(llvm::StringRef t) {
  if (t.starts_with("///") || t.starts_with("//!") || t.starts_with("/**") || t.starts_with("/*!"))
    return "doc";
  if (t.starts_with("//"))
    return "line";
  return "block";
}

// Classify a function declaration for the `functions` relation. Check for
// constructors and destructors first. Clang also classifies both as methods.
inline const char *func_kind(const FunctionDecl *fd) {
  if (isa<CXXConstructorDecl>(fd))
    return "Constructor";
  if (isa<CXXDestructorDecl>(fd))
    return "Destructor";
  if (isa<CXXMethodDecl>(fd))
    return "Method";
  return "Function";
}

// Use the Clang statement class name for most statements. Clang uses
// `IfStmt` for a plain `if` and for `if constexpr`, `if consteval` and `if !consteval`.
// Give the three special forms different names so a query can distinguish
// each form. See `docs/cpp/stmt-kinds.md`.
inline const char *stmt_kind(const Stmt *s) {
  if (const auto *is = dyn_cast<IfStmt>(s)) {
    if (is->isConstexpr())
      return "ConstexprIfStmt";
    if (is->isConsteval())
      return is->isNegatedConsteval() ? "NegatedConstevalIfStmt" : "ConstevalIfStmt";
  }
  return s->getStmtClassName();
}

// Use the operator code to select the kind in `exprs`. For example,
// Clang uses `BinaryOperator` for `a + b` and `a - b`. The operator code
// distinguishes addition from subtraction. The mapping also includes
// assignment and compound assignment.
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

// Check the operand types before classifying pointer arithmetic.
// For pointers `p` and `q` and an integer `i`, `p + i` and `i + p` give
// `"PointerAdd"`. The expression `p - i` gives `"PointerSub"`. The difference
// `p - q` gives `"PointerDiff"`. Use the operator code for other cases.
// For example, `p += i` gives `"AddAssign"`.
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

// Use the unary operator code to select the kind in `exprs`. For example,
// Clang uses `UnaryOperator` for both `*p` and `&x`. A query needs different
// kinds for a pointer dereference (`"Deref"`) and the address of an
// object (`"AddrOf"`).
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
    return "Not"; // The `~` operator inverts the bits.
  case UO_LNot:
    return "LNot"; // The `!` operator tests for a false value.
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

// Classify an expression for `expr_types`. For example, after `int x = 1;`
// in C++, `x` is an lvalue. An lvalue identifies an object or function.
// The xvalue `static_cast<int &&>(x)` identifies an object whose resources
// another object can reuse. The prvalue `x + 1` computes a value. A prvalue
// can also initialize an object.
inline const char *value_cat(const Expr *e) {
  if (e->isLValue())
    return "lvalue";
  if (e->isXValue())
    return "xvalue";
  return "prvalue";
}

// Classify the outer form of `qt` for `derived_types`. For example,
// the link from `int *` to `int` has kind `"Pointer"`.
inline const char *type_kind(QualType qt) {
  // Check the original type node before asking about the underlying type.
  // For example, `typedef int *Ptr;` defines a name for a pointer. A test
  // for a pointer also succeeds for `Ptr`. Check for `Typedef` first to keep
  // the name in the type information.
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

  // Classify the underlying type after the checks for the original form.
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

  // Use the Clang type class name if no Relic category applies.
  return qt->getTypeClassName();
}

// Classify integer types for `builtin_types`. Use `"None"` when neither
// integer category applies, as for `float`.
inline const char *type_sign(QualType qt) {
  if (qt->isSignedIntegerType())
    return "Signed";
  if (qt->isUnsignedIntegerType())
    return "Unsigned";
  return "None";
}

// Use the Clang built-in type kind to distinguish types with the same
// size and sign. For example, `int` and `long` can have the same size.
// All unlisted types share `"Other"`, including some OpenCL and SVE types.
// Use the type name when a query must distinguish those types.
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

// Classify a tag declaration for `user_types`. For example, convert
// `struct` to `Struct`. The other names include `Union`, `Class` and `Enum`.
// Return an empty string for a type without a tag declaration.
inline std::string decl_kind(QualType qt) {
  const TagDecl *td = qt->getAsTagDecl();
  if (!td)
    return "";
  std::string kind = td->getKindName().str(); // `"struct"` | `"union"` | `"class"` | `"enum"`
  if (!kind.empty())
    kind[0] = std::toupper(static_cast<unsigned char>(kind[0]));
  return kind;
}

// Check whether a source location belongs to `ProjectRoot`. An empty
// `ProjectRoot` accepts all paths. Use the filename that Clang reports
// after `#line`. Compare complete path components so `/src` excludes `/src2`.
// Allow nodes without a valid presumed location, such as the translation
// unit. The visitor must reach project declarations below those nodes.
// The preprocessor checks built-in files separately.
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
