// Test: Record a separate range for each call in the argument of `CHECK`.
// Regression: Both calls to `check` have only the range of `CHECK`.
#define CHECK(x) sink(x)
#define PASS(x) x
#define FORWARD(x) CHECK(x)
#define TWICE(x) ((x) + (x))
#define JOIN(a, b) a + b
#define BODY(x) CHECK(check(x))
int check(int);
void sink(int);
void test(int n) {
    CHECK(check(n) ||
          check(n));
    FORWARD(check(n));
    CHECK(PASS(check(n)));
    sink(TWICE(check(n)));
    sink(JOIN(check(n), check(n)));
    BODY(n);
    sink(check(n));
}
