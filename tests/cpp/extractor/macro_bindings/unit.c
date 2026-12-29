// Test: Bind each addition to the INC invocation that produced it.
// Regression: Two identical INC calls inside TWICE collapse into one use.
#define INC(x) ((x) + 1)
#define PAIR INC(1) + INC(2)
#define TWICE INC(1) + INC(1)
int x = PAIR;
int y = TWICE;
int z = INC(1) + INC(2);
