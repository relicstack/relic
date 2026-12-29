// Test: Follow each typedef to its immediate alias in the correct scope.
// Regression: Flattening aliases skips Size or binds Local to the outer Count.
typedef int Count;
typedef Count Size;
typedef Size Length;
Size size;
Length length;
void local(void) {
    typedef long Count;
    typedef Count Local;
    Local item;
}
