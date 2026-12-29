// Test: Resolve writes through parentheses and keep the full multiline SUM macro.
// Regression: A parenthesized counter loses its assignment or update target.
#include <stddef.h>

#define SUM(a, b) \
    ((a) + \
     (b))
#define RETURN_TWICE(v) return (v) * 2
#define PASS(v) consume((v))

int counter;
void consume(int value);

void update(int increment) {
    ((counter)) = increment;
    (counter)++;
    ((counter)) += 2;
    PASS(increment);
}

int twice(int x) {
    RETURN_TWICE(x);
}

void clear(char *ptr, char *other) {
    ptr = NULL;
    ptr = other;
}
