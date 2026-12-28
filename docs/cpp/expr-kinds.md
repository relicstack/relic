# Expression kinds

For `p = next()`, the assignment is an expression with kind `Assign`.
Its left child names `p`. The right child is a `CallExpr`. The surrounding
block is a [statement](stmt-kinds.md).

Use `exprs(expr_id, kind, enc_func_id)` to select an expression by kind.
These conditions find assignments and select the right side.

```souffle
exprs(assignment, "Assign", fn),
expr_child(assignment, rhs, 1, fn)
```

If you only need the two operands, use `assigns(lhs, rhs, fn)`.
For more detail, see the [schema](../../model/schema/cpp.dl).

Relic gives built-in operators specific names such as `Add` and `PointerAdd`.
Most other expressions use Clang's class names. The tables cover common
kinds and extensions. Run `cut -f2 exprs.facts | sort -u` inside a database
to see the exact spellings in that build.

## Binary operators

| kind | operator | example |
|---|---|---|
| `Mul` | `*` | `a * b` |
| `Div` | `/` | `a / b` |
| `Rem` | `%` | `a % b` |
| `Add` | `+` | `a + b` |
| `Sub` | `-` | `a - b` |
| `PointerAdd` | `+` (pointer + int) | `p + 1`, `1 + p` |
| `PointerSub` | `-` (pointer - int) | `p - 1` |
| `PointerDiff` | `-` (pointer - pointer) | `p - q` |
| `Shl` | `<<` | `a << b` |
| `Shr` | `>>` | `a >> b` |
| `LT` | `<` | `a < b` |
| `GT` | `>` | `a > b` |
| `LE` | `<=` | `a <= b` |
| `GE` | `>=` | `a >= b` |
| `EQ` | `==` | `a == b` |
| `NE` | `!=` | `a != b` |
| `BitAnd` | `&` | `a & b` |
| `BitXor` | `^` | `a ^ b` |
| `BitOr` | `\|` | `a \| b` |
| `LAnd` | `&&` | `a && b` |
| `LOr` | `\|\|` | `a \|\| b` |
| `Assign` | `=` | `a = b` |
| `MulAssign` | `*=` | `a *= b` |
| `DivAssign` | `/=` | `a /= b` |
| `RemAssign` | `%=` | `a %= b` |
| `AddAssign` | `+=` | `a += b` |
| `SubAssign` | `-=` | `a -= b` |
| `ShlAssign` | `<<=` | `a <<= b` |
| `ShrAssign` | `>>=` | `a >>= b` |
| `AndAssign` | `&=` | `a &= b` |
| `XorAssign` | `^=` | `a ^= b` |
| `OrAssign` | `\|=` | `a \|= b` |
| `Comma` | `,` | `(a, b)` |
| `PtrMemD` | `.*` | `obj.*pm` (C++) |
| `PtrMemI` | `->*` | `ptr->*pm` (C++) |
| `Cmp` | `<=>` | `a <=> b` (C++20) |

Compound assignments such as `x += 2` also produce a
`modifies(target, source, kind, fn)` row with kind `+=`.

## Unary operators

| kind | operator | example |
|---|---|---|
| `PostInc` | `x++` | `i++` |
| `PostDec` | `x--` | `i--` |
| `PreInc` | `++x` | `++i` |
| `PreDec` | `--x` | `--i` |
| `AddrOf` | `&x` | `&count` |
| `Deref` | `*p` | `*ptr` |
| `Plus` | `+x` | `+n` |
| `Minus` | `-x` | `-n` |
| `Not` | `~x` | `~mask` (bitwise complement) |
| `LNot` | `!x` | `!done` (logical not) |
| `Real` | `__real__ z` | GNU complex |
| `Imag` | `__imag__ z` | GNU complex |
| `Extension` | `__extension__ x` | GNU |
| `Coawait` | `co_await x` | C++20 |

`PostInc`/`PreInc`/`PostDec`/`PreDec` operands are also in `modifies`.

## Node-class kinds: C and Clang/GNU extensions

| kind | example / meaning |
|---|---|
| `IntegerLiteral` | `42` |
| `FloatingLiteral` | `3.14` |
| `FixedPointLiteral` | `1.5k` (Embedded-C fixed point) |
| `ImaginaryLiteral` | `2.0i` |
| `CharacterLiteral` | `'a'` |
| `StringLiteral` | `"hi"` |
| `PredefinedExpr` | `__func__` |
| `DeclRefExpr` | `x` (a variable or function reference) |
| `MemberExpr` | `s.field`, `p->field` |
| `ArraySubscriptExpr` | `arr[i]` |
| `MatrixSubscriptExpr` | `m[i][j]` (Clang matrix extension) |
| `CallExpr` | `f(x)` |
| `ParenExpr` | `(x)` |
| `ParenListExpr` | `(a, b, c)` (unresolved parenthesized list) |
| `ConditionalOperator` | `c ? a : b` |
| `BinaryConditionalOperator` | `a ?: b` (GNU) |
| `CStyleCastExpr` | `(int)x` |
| `ImplicitCastExpr` | compiler-inserted conversion (lvalue->rvalue, array->pointer decay) |
| `UnaryExprOrTypeTraitExpr` | `sizeof(int)`, `_Alignof(T)` |
| `OffsetOfExpr` | `offsetof(struct S, m)` |
| `InitListExpr` | `{ 1, 2, 3 }` |
| `DesignatedInitExpr` | `{ .x = 1 }` |
| `ImplicitValueInitExpr` | implicit zero-init of an unmentioned field |
| `CompoundLiteralExpr` | `(struct S){ 1, 2 }` |
| `VAArgExpr` | `va_arg(ap, int)` |
| `StmtExpr` | `({ int t = a; t; })` (GNU statement expression) |
| `ChooseExpr` | `__builtin_choose_expr(c, a, b)` |
| `GenericSelectionExpr` | `_Generic(x, int: 1, default: 0)` |
| `GNUNullExpr` | `__null` |
| `AddrLabelExpr` | `&&label` (GNU computed-goto label address) |
| `SourceLocExpr` | `__builtin_LINE()`, `__builtin_FILE()` |
| `AtomicExpr` | `__atomic_load_n(p, o)` |
| `ShuffleVectorExpr` | `__builtin_shufflevector(v1, v2, ...)` |
| `ConvertVectorExpr` | `__builtin_convertvector(v, T)` |
| `AsTypeExpr` | `__builtin_astype(x, T)` |
| `ExtVectorElementExpr` | `v.xyz` (vector swizzle) |
| `ConstantExpr` | wrapper around a required constant expression (enum value, case label) |
| `OpaqueValueExpr` | internal placeholder for a shared sub-expression (e.g. in `a ?: b`) |
| `PseudoObjectExpr` | wrapper for property-like accesses (ObjC / MS properties) |

## Node-class kinds: C++

Appear when analyzing C++. Types marked *(dependent)* occur inside uninstantiated
templates. Clang adds the wrappers marked *(internal)*.

| kind | example / meaning |
|---|---|
| `CXXBoolLiteralExpr` | `true`, `false` |
| `CXXNullPtrLiteralExpr` | `nullptr` |
| `CXXThisExpr` | `this` |
| `CXXThrowExpr` | `throw e` |
| `CXXNewExpr` | `new T` |
| `CXXDeleteExpr` | `delete p` |
| `CXXStaticCastExpr` | `static_cast<T>(x)` |
| `CXXConstCastExpr` | `const_cast<T>(x)` |
| `CXXReinterpretCastExpr` | `reinterpret_cast<T>(x)` |
| `CXXDynamicCastExpr` | `dynamic_cast<T>(x)` |
| `CXXFunctionalCastExpr` | `T(x)` |
| `CXXAddrspaceCastExpr` | `addrspace_cast<T>(x)` |
| `BuiltinBitCastExpr` | `__builtin_bit_cast(T, x)` |
| `CXXTypeidExpr` | `typeid(x)` |
| `CXXUuidofExpr` | `__uuidof(x)` (MS) |
| `CXXNoexceptExpr` | `noexcept(expr)` |
| `CXXScalarValueInitExpr` | `T()` value-init of a scalar |
| `CXXStdInitializerListExpr` | a `std::initializer_list` built from `{ ... }` |
| `CXXParenListInitExpr` | `T(a, b)` parenthesized aggregate init (C++20) |
| `CXXPseudoDestructorExpr` | `p->~T()` |
| `LambdaExpr` | `[](int x){ return x; }` |
| `CXXFoldExpr` | `(args + ...)` fold expression |
| `CoawaitExpr` | `co_await e` |
| `CoyieldExpr` | `co_yield e` |
| `RequiresExpr` | `requires { ... }` |
| `ConceptSpecializationExpr` | `Sortable<T>` concept check |
| `PackExpansionExpr` | `args...` |
| `SizeOfPackExpr` | `sizeof...(args)` |
| `TypeTraitExpr` | `__is_same(A, B)`, `__is_trivial(T)` |
| `ArrayTypeTraitExpr` | `__array_rank(T)` |
| `ExpressionTraitExpr` | `__is_lvalue_expr(e)` |
| `MSPropertyRefExpr` | MS `__declspec(property)` access |
| `MSPropertySubscriptExpr` | MS property subscript |
| `CXXBindTemporaryExpr` | *(internal)* a temporary that needs a destructor call |
| `MaterializeTemporaryExpr` | *(internal)* binds a temporary to a reference |
| `ExprWithCleanups` | *(internal)* marks temporaries to destroy at end of full-expr |
| `CXXDefaultArgExpr` | *(internal)* a defaulted call argument |
| `CXXDefaultInitExpr` | *(internal)* a defaulted member initializer |
| `CXXInheritedCtorInitExpr` | *(internal)* inherited-constructor initialization |
| `ArrayInitLoopExpr` | *(internal)* implicit element-wise array copy |
| `ArrayInitIndexExpr` | *(internal)* the index within an `ArrayInitLoopExpr` |
| `DesignatedInitUpdateExpr` | *(internal)* designated-init update of an aggregate |
| `NoInitExpr` | *(internal)* no-init placeholder in an init update |
| `FunctionParmPackExpr` | a use of a function parameter pack |
| `SubstNonTypeTemplateParmExpr` | a substituted non-type template parameter |
| `SubstNonTypeTemplateParmPackExpr` | a substituted non-type parameter pack |
| `CXXDependentScopeMemberExpr` | *(dependent)* `t.member` with dependent type |
| `DependentScopeDeclRefExpr` | *(dependent)* `T::member` |
| `CXXUnresolvedConstructExpr` | *(dependent)* `T(args)` |
| `UnresolvedLookupExpr` | *(dependent)* an unresolved overload set |
| `UnresolvedMemberExpr` | *(dependent)* an unresolved member |
| `DependentCoawaitExpr` | *(dependent)* `co_await e` |
| `CXXRewrittenBinaryOperator` | a comparison rewritten via `<=>` |
| `RecoveryExpr` | placeholder for an ill-formed expression (error recovery) |
| `TypoExpr` | *(internal)* placeholder during typo correction |

## Node-class kinds: other front ends

These kinds can occur when Clang processes other languages.

- **Objective-C (16):** `ObjCArrayLiteral`, `ObjCAvailabilityCheckExpr`,
  `ObjCBoolLiteralExpr`, `ObjCBoxedExpr`, `ObjCBridgedCastExpr`,
  `ObjCDictionaryLiteral`, `ObjCEncodeExpr`, `ObjCIndirectCopyRestoreExpr`,
  `ObjCIsaExpr`, `ObjCIvarRefExpr`, `ObjCMessageExpr`, `ObjCPropertyRefExpr`,
  `ObjCProtocolExpr`, `ObjCSelectorExpr`, `ObjCStringLiteral`,
  `ObjCSubscriptRefExpr`.
- **OpenMP (3):** `OMPArraySectionExpr`, `OMPArrayShapingExpr`, `OMPIteratorExpr`.
- **SYCL (1):** `SYCLUniqueStableNameExpr`.
