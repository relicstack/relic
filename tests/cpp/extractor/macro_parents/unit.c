// Test: Keep each expansion linked to its immediate caller.
// Regression: Nested or repeated uses of INNER attach to the wrong parent.
#define NUM 7
#define INNER(x) (x)
#define OUTER(x) INNER(x)
#define WRAP(x) OUTER(x)
#define PAIR INNER(1) + INNER(1)
#define FORWARD(f, x) f(x)
#define REF INNER(NUM)
int a = OUTER(NUM);
int b = WRAP(2);
int c = PAIR;
int d = FORWARD(INNER, 4);
int e = REF;
int f = OUTER(INNER(NUM));
