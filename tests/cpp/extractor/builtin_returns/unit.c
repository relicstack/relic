// Test: Record the return types of builtins, including void and float.
// Regression: A builtin with no source declaration has no return type to join.
int absolute(int n) { return __builtin_abs(n); }
long wide(long n) { return __builtin_labs(n); }
float root(float n) { return __builtin_sqrtf(n); }
void stop(void) { __builtin_trap(); }
int again(int n) { return __builtin_abs(n) + __builtin_abs(n + 1); }
int abs(int);
int library(int n) { return abs(n); }
