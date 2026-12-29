// Test: Keep this shared definition when either build fails.
// Regression: Rollback deletes nodes that the successful command still uses.
#define INIT 42
static inline int shared(void) { return INIT; }
