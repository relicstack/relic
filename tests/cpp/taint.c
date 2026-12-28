// relic taint tests: one function per supported flow.
// Each function reaches system() with tainted data, so each should produce a
// find_taint finding.
#include <stdlib.h>
#include <stdio.h>

// 1. Initializer flow:  value enters through `char *p = getenv(...)`.
void init_flow(void) {
    char *p = getenv("X");
    system(p);
}

// 2. Assignment flow:  value enters through a standalone `q = getenv(...)`.
void assign_flow(void) {
    char *q;
    q = getenv("X");
    system(q);
}

// 3. Chained flow:  taint hops variable-to-variable (a -> b).
void chained_flow(void) {
    char *a = getenv("X");
    char *b = a;
    system(b);
}

// 4. Argument -> parameter:  taint flows INTO a called function.
void run(char *cmd) {
    system(cmd);            // cmd is tainted when called with tainted data
}

void arg_flow(void) {
    char *p = getenv("X");
    run(p);
}

// 5. Return -> caller:  taint flows OUT of a called function.
char *get_input(void) {
    char *p = getenv("X");
    return p;
}

void return_flow(void) {
    char *cmd = get_input();
    system(cmd);
}

// 6. Expression flow:  taint survives through an expression.  The cast's begin
//    location differs from the tainted operand `p`, so only the child->parent
//    step catches it (plain variable flow would miss it).
void expr_flow(void) {
    char *p = getenv("X");
    system((char *)p);
}

// 7. Sanitizer:  a cleaning function stops taint.  `p` is tainted, but sanitize()
//    is a barrier, so `safe` is clean and this must NOT be reported.
char *__test_sanitize_taint(char *s) { return s; }
void sanitized_flow(void) {
    char *p = getenv("X");
    char *safe = __test_sanitize_taint(p);
    system(safe);
}

// Corner cases.

// 8. Kill on reassignment: p is tainted, then overwritten with a constant before
//    it reaches system(). Must NOT be reported.
void reassign_kill(void) {
    char *p = getenv("X");
    p = "ls";
    system(p);
}

// 9. The source goes straight into the sink with no variable in between. Must be
//    reported.
void direct_source(void) {
    system(getenv("X"));
}

// 10. Ternary: one branch is tainted. Must be reported.
void ternary_flow(int flag) {
    char *p = getenv("X");
    system(flag ? p : "ls");
}

// 11. Struct field: the taint is stored into r.cmd and read back. Must be
//     reported.
struct Req { char *cmd; };
void field_flow(void) {
    struct Req r;
    r.cmd = getenv("X");
    system(r.cmd);
}

// 12. Out-parameter source: fgets fills buf rather than returning the taint. Must
//     be reported.
void outparam_flow(void) {
    char buf[64];
    fgets(buf, sizeof buf, stdin);
    system(buf);
}

// 13. Context sensitivity: pass_through() returns its argument and is called once
//     with tainted data and once with a constant. Only the constant reaches
//     system(), so this must NOT be reported.
char *pass_through(char *s) { return s; }
void context_flow(void) {
    char *bad = pass_through(getenv("X"));
    char *good = pass_through("ls");
    (void)bad;
    system(good);
}

// 14. The sanitized variable is later overwritten with the tainted value again.
//     Must be reported.
void resanitize_flow(void) {
    char *p = getenv("X");
    char *safe = __test_sanitize_taint(p);
    safe = p;
    system(safe);
}

// 15. A second sink: only popen's tainted command is a finding, not the "r" mode.
void popen_flow(void) {
    char *p = getenv("X");
    popen(p, "r");
}

// find_system: a call with a string literal has no variable argument.
void literal_system(void) {
    system("ls");
}

// 16. The whole sink call, source included, comes from a macro body. Must be
//     reported.
#define RUN_ENV() system(getenv("X"))
void macro_body_sink(void) {
    RUN_ENV();
}

// 17. Only popen's command argument is dangerous; a tainted mode string is not a
//     command injection. Must NOT be reported.
void tainted_mode(void) {
    char *m = getenv("X");
    popen("ls", m);
}

// 18. sizeof does not read its operand, so `buf + sizeof(p)` carries no taint.
//     Must NOT be reported.
void sizeof_operand(void) {
    char *p = getenv("X");
    char buf[16] = "ls";
    system(buf + sizeof(p));
}
