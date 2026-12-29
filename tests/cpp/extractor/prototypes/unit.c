// Test: Distinguish f() from f(void) at each declaration in pre-C23 C.
// Regression: A later prototype makes an earlier empty parameter list look explicit.
int unspecified();
int empty(void);
int fixed(int);
int variadic(int, ...);
int mixed();
int mixed(void);
int mixed();
int old(n) int n; { return n; }
int defined(void) { return 1; }
typedef int Callback(int);
Callback callback;
