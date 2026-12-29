// Test: Bind the first initializer to a or b according to the active layout.
// Regression: Reusing the first layout sends the initializer to the wrong field.
struct S {
#if FLAG
    int a, b;
    int x;
#else
    int b, a;
    int x;
#endif
};
struct S s = {1};
