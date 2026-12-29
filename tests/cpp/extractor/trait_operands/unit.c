// Test: Link sizeof and alignment operators to the types they measure.
// Regression: The result type alone hides the operand and its array bounds.
struct packet { int length; };
int measure(int x, double *p) {
    int a[4];
    return sizeof a
         + sizeof(int)
         + sizeof x
         + sizeof(*p)
         + _Alignof(double)
         + _Alignof(struct packet)
         + sizeof(struct packet);
}
