// Test: Keep all _Generic arms in source order and mark the selected one.
// Regression: A default written first wins even when a later type matches.
int choose(const int x, double y, char z) {
    int a[2];
    return _Generic(x, default: 1, int: 2)
         + _Generic(y, int: 3, double: 4, default: 5)
         + _Generic(z, int: 6, default: 7)
         + _Generic(a, int *: 8, default: 9);
}
