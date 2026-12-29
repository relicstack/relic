// Test: Only the declarations with explicit storage or inline have site rows.
// Regression: A prototype's specifiers leak into the later definition.
extern int x;
int x = 1;
static inline int f(void);
int f(void) { return x; }
int y;
extern int y;
extern int g(void);
int g(void) { extern int x; return x; }
