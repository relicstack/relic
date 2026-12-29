// Test: Join renamed and unnamed parameters to their definition in unit.c.
// Regression: Parameters with the same position in unrelated functions share an ID.
int combine(int, int second);
static int local(int n) { return n + 1; }
