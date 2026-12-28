// Transitive call-graph tests: a call chain for get_callees_transitive and
// get_callers_transitive. One edge (mid -> leaf) is indirect, through a function
// pointer, to prove the transitive relations follow resolved indirect calls, not
// just direct ones.
//
//   top --direct--> mid --indirect(fp)--> leaf

void leaf(int x);

void mid(int x) {
    void (*fp)(int) = leaf;
    fp(x);                    // indirect call: resolves to leaf via call_get_target
}

void top(int x) {
    mid(x);                   // direct call
}

void leaf(int x) { (void)x; }

// Corner cases.

// find_function: declared_only is a prototype with no body, so no row.
// variadic has one named parameter (param_count 1); no_params(void) and the
// old-style kr() have 0. multi_line's span runs from the first line of its
// signature to its closing brace. helper2 is a static function defined in both
// this file and controlflow.c, so it has two rows.
void declared_only(int x);
int variadic(int fmt, ...) { return fmt; }
int no_params(void) { return 0; }
int kr() { return 0; }
static int
multi_line(int a,
           int b)
{
    return a + b;
}
static int helper2(void) { return 1; }

// get_callees / get_callers recursive: it calls itself, so it is its own caller
// and callee.
int recursive(int n) { return n ? recursive(n - 1) : 0; }

// get_callees twice_same_line: three calls to leaf, two of them on one line.
void twice_same_line(void) {
    leaf(1); leaf(2);
    leaf(3);
}

// get_callees nested_args: leaf's argument is itself a call, so both leaf and
// ret1 are callees.
int ret1(void) { return 1; }
void nested_args(void) { leaf(ret1()); }

// get_callees apply: the function pointer arrives as a parameter; apply_caller
// passes handler2, so apply's call through f resolves to handler2.
void handler2(int x) { (void)x; }
void apply(void (*f)(int)) { f(1); }
void apply_caller(void) { apply(handler2); }

// get_callees returned_fp: the pointer comes back from pick() and is called
// without being stored in a variable, so the callees are pick and handler2.
typedef void (*cb_t)(int);
cb_t pick(void) { return handler2; }
void returned_fp(void) { pick()(4); }

// get_callees returned_fp2: pick2 returns a function pointer stored in a
// variable, so the callees are pick2 and handler2.
cb_t cb_t_ptr;
cb_t pick2(void) { cb_t_ptr = handler2; return cb_t_ptr; }
void returned_fp2(void) { pick2()(4); }

// Transitive / call path: cycle_a and cycle_b call each other, so the walks must
// terminate and each function reaches both.
void cycle_b(int n);
void cycle_a(int n) { if (n) cycle_b(n - 1); }
void cycle_b(int n) { if (n) cycle_a(n - 1); }

// A diamond d0 -> d1 -> d3 and d0 -> d2 -> d3, plus a dead end d1 -> dx that
// does not lead to d3.
void d3(void) {}
void dx(void) {}
void d1(void) { d3(); dx(); }
void d2(void) { d3(); }
void d0(void) { d1(); d2(); }

// island calls nothing and is called by nothing.
void island(void) {}
