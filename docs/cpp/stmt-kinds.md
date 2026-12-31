# Statement kinds

The braces around a branch change the parent of the call inside it.
Consider a function that sends a message only when `ready` is true.

```c
void send(void);
void notify(int ready) {
    if (ready) { send(); }
}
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

In `notify`, `first` is the ID of `send()`. Without braces, there is no
`CompoundStmt` for the branch. To find the call in both forms, use
these conditions with the query library.

```souffle
stmts(branch, "IfStmt", fn),
stmt_role(branch, part, "then", fn),
descendant_or_self(part, call),
exprs(call, "CallExpr", fn)
```

With braces, `descendant_or_self` finds the call inside the block.
Without braces, `part` and `call` have the same ID. A child can be a
statement in `stmts` or an expression in `exprs`.

Child indexes start at 0. Empty positions count. For example, in
`for (;;) break;`, the body has index 4. Use `stmt_role` with the role
`body` to find the body without counting empty positions.

The tables list common kinds. Run `cut -f2 stmts.facts | sort -u` inside
a database to see the names that occur in that build.

## Core C statements

These kinds can occur in C and C++. Some require compiler extensions.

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
| `GCCAsmStmt` | `asm("nop");` GNU inline assembly |
| `CapturedStmt` | a region that Clang captures for a directive such as `#pragma omp parallel` |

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

## Microsoft / structured exception handling

These statements require Microsoft extensions. Use `-fms-extensions`
on a target that supports the statement.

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

- **Objective-C** `ObjCForCollectionStmt`, `ObjCAtTryStmt`,
  `ObjCAtCatchStmt`, `ObjCAtFinallyStmt`, `ObjCAtThrowStmt`,
  `ObjCAtSynchronizedStmt`, `ObjCAutoreleasePoolStmt`.

- **OpenMP** With `-fopenmp`, Clang represents OpenMP constructs with
  directive nodes and can add an internal loop wrapper. Examples include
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
