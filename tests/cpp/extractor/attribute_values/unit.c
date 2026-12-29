// Test: Keep argument order, types and values for C attributes.
// Regression: Splitting on every comma breaks the single section name "a,b".
int logit(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
void check(int *a, int b, int *c) __attribute__((nonnull(3, 1)));
int value __attribute__((aligned(sizeof(long))));
_Alignas(double) int other;
extern int item __attribute__((section("a,b")));
void *reserve(unsigned n, unsigned m) __attribute__((alloc_size(1, 2)));
void drop(int *p);
void use(void) { int owned __attribute__((cleanup(drop))) = 0; }
