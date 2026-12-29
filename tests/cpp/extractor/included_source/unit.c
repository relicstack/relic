// Test: Share the call to g between direct compilation and inclusion.
// Regression: The same written call gets a second ID when reached through wrapper.c.
int g(void); int f(void) { return g(); }
