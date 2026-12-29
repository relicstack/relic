// Test: Only the build where die can return has an edge to the next statement.
// Regression: A shared call site carries one build's control flow into the other.
#if FLAG
_Noreturn
#endif
void die(void);
int f(int x) { if (x) die(); return 1; }
