// relic control-flow tests: exercises the statement-layer (cat 4) queries
// get_loops, get_calls_in_loops, get_switch_no_default, and
// get_unbounded_traversals. Companion to scanners.c / taint.c.

// A direct callee so calls inside loops resolve to a real target.
void sink(int x);

// get_loops: for / while / do-while (3 loops here, + the while in walk = 4).
// get_calls_in_loops: sink() runs inside each loop body (3 calls).
// None of these conditions is unbounded - each has an ordering comparison.
void loop_ops(int n) {
    for (int i = 0; i < n; i++)   // bounded: i < n
        sink(i);
    int j = 0;
    while (j < n) {               // bounded: j < n
        sink(j);
        j++;
    }
    do {
        sink(n);
    } while (n-- > 0);            // bounded: n > 0
}

// get_unbounded_traversals: the condition `*p` has no ordering comparison, the
// classic unterminated-buffer walk. This is the one loop that should be flagged.
int walk(const char *p) {
    int c = 0;
    while (*p) {
        c++;
        p++;
    }
    return c;
}

// get_switch_no_default: no_default has no `default:` (flagged); with_default is
// the control (has one, so it is not flagged).
int no_default(int x) {
    switch (x) {
        case 1: return 10;
        case 2: return 20;
    }
    return 0;
}

int with_default(int x) {
    switch (x) {
        case 1: return 10;
        default: return 0;
    }
}

// Corner cases.

// find_function helper2: the second static helper2 (the other is in callgraph.c).
static int helper2(void) { return 2; }

// get_returns multi_return: two returns, both reported.
int multi_return(int x) {
    if (x) return x + 1;
    return 0;
}

// get_returns void_return: a bare `return;` has no expression, so no row.
void void_return(int x) {
    if (x) return;
    sink(x);
}

// get_returns macro_return: the return statement comes from a macro; the
// returned expression is `(x) * 2`.
#define RETURN_TWICE(v) return (v) * 2
int macro_return(int x) {
    RETURN_TWICE(x);
}

// get_loops nested_loops: two loops, one inside the other.
// get_calls_in_loops: the sink() call sits in both loop bodies.
void nested_loops(int n) {
    for (int i = 0; i < n; i++)
        for (int j = 0; j < n; j++)
            sink(i + j);
}

// get_loops forever: `for (;;)` is a loop.
// get_unbounded_traversals: it has no condition at all, so it is flagged.
void forever(int n) {
    for (;;) {
        if (n-- <= 0) break;
    }
}

// get_loops goto_loop: a backward goto is not a loop statement, so no row.
void goto_loop(int n) {
again:
    if (n-- > 0) goto again;
}

// get_calls_in_loops cond_calls: next() has role cond, step() has role inc,
// and both body_call() sites have role body.
int next(void);
int step(int i);
void body_call(void);
void cond_calls(void) {
    while (next())
        body_call();
    for (int i = 0; i < 10; i = step(i))
        body_call();
}

// get_unbounded_traversals range_walk: `p != end` bounds the walk by the end
// pointer, so it is not flagged.
int range_walk(const char *p, const char *end) {
    int c = 0;
    while (p != end) { c++; p++; }
    return c;
}

// get_unbounded_traversals countdown: `while (n--)` stops at zero, so it is not
// flagged.
int countdown(int n) {
    int c = 0;
    while (n--) c++;
    return c;
}

// get_unbounded_traversals guarded_walk: `i < n && buf[i]` has an ordering
// check, so it is not flagged.
int guarded_walk(const char *buf, int n) {
    int i = 0;
    while (i < n && buf[i]) i++;
    return i;
}

// get_switch_no_default nested_switch: the outer switch has a default, the inner
// one does not, so only the inner switch is flagged.
int nested_switch(int x, int y) {
    switch (x) {
    case 1:
        switch (y) {
        case 1: return 1;
        }
        return 2;
    default:
        return 0;
    }
}

// get_switch_no_default inner_default_only: the only default belongs to the
// inner switch, so the outer switch is flagged and the inner one is not.
int inner_default_only(int x, int y) {
    switch (x) {
    case 1:
        switch (y) {
        default: return 1;
        }
    }
    return 0;
}

// get_switch_no_default empty_switch: no cases at all, flagged.
void empty_switch(int x) {
    switch (x) {}
}

// get_switch_no_default enum_switch: every enumerator is handled, so a missing
// default cannot fall through. Not flagged (enum-exempt).
enum Color { RED, GREEN, BLUE };
int enum_switch(enum Color c) {
    switch (c) {
    case RED: return 1;
    case GREEN: return 2;
    case BLUE: return 3;
    }
    return 0;
}

// get_switch_no_default braced_default: the default sits inside a nested block
// of the switch body; it still belongs to this switch, so not flagged.
int braced_default(int x) {
    switch (x) {
    case 1: return 1;
    { default: return 0; }
    }
}
