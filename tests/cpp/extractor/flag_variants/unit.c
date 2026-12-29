// Test: Each command sees the declaration selected by its own FLAG value.
// Regression: Compiling one path twice loses the second branch.
#if FLAG
int first;
#else
int second;
#endif
