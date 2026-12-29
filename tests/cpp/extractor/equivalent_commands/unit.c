// Test: Share this call site across builds with and without PIC.
// Regression: Deduplication drops the call from one compilation's membership.
int g(void); int f(void) { return g(); }
