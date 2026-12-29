// Test: ADD supplies the plus sign and its caller supplies each argument.
// Regression: All tokens point to the call site and lose their written positions.
#define ADD(x) ((x)+1)
#define DUP(x) ((x)+(x))
int f(int n) { return ADD(n); }
int g(int m) { return DUP(m); }
int h(int n) { return DUP(ADD(n)); }
