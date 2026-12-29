// Test: Only the implicit return conversion to double is generated.
// Regression: The explicit cast and the macro operand can share a location with a conversion.
#define READ(x) (x)
double widen(int x) { return READ(x); }
double written(int x) { return (double)x; }
double same(double x) { return x; }
int fallback(int x) { return x ?: 2; }
int absolute(int x) { return __builtin_abs(x); }
struct Wrap { union { int n; }; } wrap = { .n = 1 };
