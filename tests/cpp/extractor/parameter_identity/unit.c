// Test: Match parameters by position across independent translation units.
// Regression: The first visible prototype changes the ID used by the definition.
int combine(int left, int right) { return left - right; }
static int local(int n) { int copy = n; return copy; }
