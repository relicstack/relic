# Statement kinds

```c
if (ready) { send(); }
```

The `if` is an `IfStmt`. Its `then` child is a `CompoundStmt`, the block
between braces. The call inside the block is a [`CallExpr`](expr-kinds.md).
Remove the braces and the call itself becomes the `then` child.

Use `stmts(stmt_id, kind, enc_func_id)` to find statements. Use `stmt_role`
for a named part of a control statement and `stmt_child` for a position.
These conditions find the first child of a braced `then` branch.

```souffle
stmts(branch, "IfStmt", fn),
stmt_role(branch, block, "then", fn),
stmts(block, "CompoundStmt", fn),
stmt_child(block, first, 0, fn)
```

To handle either spelling, start at the `then` child and use the query
library's `descendant_or_self` helper. A child can be a statement or an
expression. Look up its ID in `stmts` or `exprs` respectively.

The tables list common kinds. Run `cut -f2 stmts.facts | sort -u` inside
a database to see the names that occur in that build.

## Core C statements

| kind | example / meaning |
|---|---|
| `CompoundStmt` | `{ ... }` a brace-enclosed block |
| `DeclStmt` | `int x, y;` one or more declarations used as a statement |
| `NullStmt` | `;` the empty statement |
| `IfStmt` | `if (c) a; else b;` |
| `SwitchStmt` | `switch (x) { ... }` |
| `CaseStmt` | `case 1:` |
| `DefaultStmt` | `default:` |
| `WhileStmt` | `while (c) ...` |
| `DoStmt` | `do ... while (c);` |
| `ForStmt` | `for (i = 0; i < n; i++) ...` |
| `ReturnStmt` | `return;` or `return e;` |
| `BreakStmt` | `break;` |
| `ContinueStmt` | `continue;` |
| `GotoStmt` | `goto label;` |
| `IndirectGotoStmt` | `goto *p;` (GNU computed goto) |
| `LabelStmt` | `label: ...` a labeled statement |
| `AttributedStmt` | `[[likely]] stmt;`, `__attribute__((fallthrough));` |
| `GCCAsmStmt` | `asm("nop")` GNU inline assembly |

## C++ statements

| kind | example / meaning |
|---|---|
| `ConstexprIfStmt` | `if constexpr (cond) ...` (Relic refines Clang’s `IfStmt`) |
| `ConstevalIfStmt` | `if consteval { ... }` (Relic refines Clang’s `IfStmt`) |
| `NegatedConstevalIfStmt` | `if !consteval { ... }` (Relic refines Clang’s `IfStmt`) |
| `CXXForRangeStmt` | `for (auto x : range) ...` |
| `CXXTryStmt` | `try { ... }` |
| `CXXCatchStmt` | `catch (E &e) { ... }` |
| `CoreturnStmt` | `co_return e;` |
| `CoroutineBodyStmt` | *(internal)* the synthesized body of a coroutine |
| `CapturedStmt` | *(internal)* a captured region (OpenMP / Clang blocks) |

## Microsoft / structured exception handling

Appear only in MS-compatibility mode (`-fms-extensions`).

| kind | example / meaning |
|---|---|
| `SEHTryStmt` | `__try { ... }` |
| `SEHExceptStmt` | `__except (filter) { ... }` |
| `SEHFinallyStmt` | `__finally { ... }` |
| `SEHLeaveStmt` | `__leave;` |
| `MSAsmStmt` | `__asm { ... }` MS inline assembly |
| `MSDependentExistsStmt` | `__if_exists(x) { ... }` / `__if_not_exists` |

## Other front ends

These kinds depend on the input language or enabled extensions.

- **Objective-C (7):** `ObjCForCollectionStmt`, `ObjCAtTryStmt`,
  `ObjCAtCatchStmt`, `ObjCAtFinallyStmt`, `ObjCAtThrowStmt`,
  `ObjCAtSynchronizedStmt`, `ObjCAutoreleasePoolStmt`.

- **OpenMP (73):** each `#pragma omp <construct>` is one `OMP*Directive` node
  (plus the internal `OMPCanonicalLoop` loop wrapper). Only appear with
  `-fopenmp`. The full set:
  `OMPAtomicDirective`, `OMPBarrierDirective`, `OMPCancelDirective`,
  `OMPCancellationPointDirective`, `OMPCanonicalLoop`, `OMPCriticalDirective`,
  `OMPDepobjDirective`, `OMPDispatchDirective`, `OMPDistributeDirective`,
  `OMPDistributeParallelForDirective`, `OMPDistributeParallelForSimdDirective`,
  `OMPDistributeSimdDirective`, `OMPErrorDirective`, `OMPFlushDirective`,
  `OMPForDirective`, `OMPForSimdDirective`, `OMPGenericLoopDirective`,
  `OMPInteropDirective`, `OMPMaskedDirective`, `OMPMaskedTaskLoopDirective`,
  `OMPMaskedTaskLoopSimdDirective`, `OMPMasterDirective`,
  `OMPMasterTaskLoopDirective`, `OMPMasterTaskLoopSimdDirective`,
  `OMPMetaDirective`, `OMPOrderedDirective`, `OMPParallelDirective`,
  `OMPParallelForDirective`, `OMPParallelForSimdDirective`,
  `OMPParallelGenericLoopDirective`, `OMPParallelMaskedDirective`,
  `OMPParallelMaskedTaskLoopDirective`, `OMPParallelMaskedTaskLoopSimdDirective`,
  `OMPParallelMasterDirective`, `OMPParallelMasterTaskLoopDirective`,
  `OMPParallelMasterTaskLoopSimdDirective`, `OMPParallelSectionsDirective`,
  `OMPScanDirective`, `OMPScopeDirective`, `OMPSectionDirective`,
  `OMPSectionsDirective`, `OMPSimdDirective`, `OMPSingleDirective`,
  `OMPTargetDataDirective`, `OMPTargetDirective`, `OMPTargetEnterDataDirective`,
  `OMPTargetExitDataDirective`, `OMPTargetParallelDirective`,
  `OMPTargetParallelForDirective`, `OMPTargetParallelForSimdDirective`,
  `OMPTargetParallelGenericLoopDirective`, `OMPTargetSimdDirective`,
  `OMPTargetTeamsDirective`, `OMPTargetTeamsDistributeDirective`,
  `OMPTargetTeamsDistributeParallelForDirective`,
  `OMPTargetTeamsDistributeParallelForSimdDirective`,
  `OMPTargetTeamsDistributeSimdDirective`, `OMPTargetTeamsGenericLoopDirective`,
  `OMPTargetUpdateDirective`, `OMPTaskDirective`, `OMPTaskLoopDirective`,
  `OMPTaskLoopSimdDirective`, `OMPTaskgroupDirective`, `OMPTaskwaitDirective`,
  `OMPTaskyieldDirective`, `OMPTeamsDirective`, `OMPTeamsDistributeDirective`,
  `OMPTeamsDistributeParallelForDirective`,
  `OMPTeamsDistributeParallelForSimdDirective`, `OMPTeamsDistributeSimdDirective`,
  `OMPTeamsGenericLoopDirective`, `OMPTileDirective`, `OMPUnrollDirective`.
