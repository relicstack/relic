// Test: Track macros in operands, operators and type names to the initializer.
// Regression: A macro inside a cast or sizeof disappears from its enclosing sum.
#define LIMIT 8
#define COUNT LIMIT
#define PLUS +
#define WORD int
int add = 1 + LIMIT;
int both = LIMIT + LIMIT;
int nested = 1 + COUNT;
int op = 1 PLUS 2;
int size = sizeof(WORD);
int cast = (WORD)3;
int plain = 1 + 2;
int inside = 1 + (LIMIT * 2) + 3;
int cast_sum = 1 + (WORD)3;
int size_sum = 1 + sizeof(WORD);
