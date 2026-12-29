// Test: Keep names and unnamed slots for each declaration of sum.
// Regression: The definition's parameter names overwrite earlier prototype names.
int sum(int, int right);
int sum(int left, int);
int sum(int x, int y) { return x + y; }
void reset(void);
