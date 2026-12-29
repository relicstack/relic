// Test: Link each bound, width, assertion and initializer to its owner.
// Regression: The same name N occurs in several roots without ordinary parent edges.
enum E { N = 3 + 1 };
struct Flags { unsigned f : N; int t[N]; };
typedef int Row[N];
Row r;
int b[N];
_Static_assert(N == 4, "test");
double value = 42;
void test(int n, int a[static n]) {
    int (*p)[n];
    (void)sizeof(int[n+1]);
}
