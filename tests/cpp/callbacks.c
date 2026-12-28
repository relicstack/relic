// relic function-pointer tests: indirect calls that resolve to their targets.
// Exercises decl_refs_func + indirect_calls + member_refs + subscript_refs +
// fn_ptr_value + resolve_indirect_call, so get_callees/get_callers (and
// find_system, via call_get_target) see through a function pointer: plain,
// struct-field, or array element.
#include <stdlib.h>

void handler(int x);
void other(int x);

// Indirect call to a sink: find_system follows it through call_target and flags
// the system() call even though it's dispatched via a pointer.
void indirect_system(char *cmd) {
    int (*sink)(const char *) = system;
    sink(cmd);
}

// Direct pointer assignment, then an indirect call. `fp` can hold handler or
// other, so dispatch() should resolve to BOTH.
void dispatch(int flag) {
    void (*fp)(int) = handler;
    if (flag) fp = other;
    fp(3);
}

// Copy propagation: gp is copied from fp, then called. gp inherits what fp can
// hold, so copy_dispatch() should resolve to handler.
void copy_dispatch(void) {
    void (*fp)(int) = handler;
    void (*gp)(int) = fp;
    gp(7);
}

// Struct-field pointer, arrow access: the cb field gets handler, then the call
// dispatches through it. field_dispatch() should resolve to handler.
struct S { void (*cb)(int); };

void field_dispatch(struct S *s) {
    s->cb = handler;
    s->cb(3);
}

// Same machinery through dot access on a local struct; resolves to other.
struct T { void (*fn)(int); };

void dot_dispatch(void) {
    struct T t;
    t.fn = other;
    t.fn(5);
}

// Field resolution is per field DECLARATION, not per object: a's and b's `go`
// share one bucket, so the call through a sees the value stored through b.
// shared_dispatch() should resolve to BOTH handler and other.
struct U { void (*go)(int); };

void shared_dispatch(struct U *a, struct U *b) {
    a->go = handler;
    b->go = other;
    a->go(9);
}

// Array of function pointers: a slot gets handler, another gets other, then the
// call dispatches through tbl[i]. Resolution is index-insensitive (all slots
// share the array-variable bucket), so array_dispatch() resolves to BOTH.
void (*tbl[4])(int);

void array_dispatch(int i) {
    tbl[0] = handler;
    tbl[1] = other;
    tbl[i](3);
}

void handler(int x) { (void)x; }
void other(int x) { (void)x; }

// Corner cases.

// get_callees call_global_fp: the global pointer is set in one function and
// called in another, so call_global_fp resolves to handler.
void (*g_fp)(int);
void set_global_fp(void) { g_fp = handler; }
void call_global_fp(void) { g_fp(1); }

// get_callees init_list_dispatch: the array is filled by an initializer list, so
// the call through tbl2[i] resolves to handler and other.
void init_list_dispatch(int i) {
    void (*tbl2[2])(int) = { handler, other };
    tbl2[i](2);
}

// get_callees designated_dispatch: the field is set by a designated initializer,
// so the call through s.cb resolves to other.
void designated_dispatch(void) {
    struct S s = { .cb = other };
    s.cb(4);
}
