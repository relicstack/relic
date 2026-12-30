// Test: Keep `shared` and `INIT` from the successful build in either build order.
// Regression: A failed command removes facts from the successful command.
#define INIT 42
static inline int shared(void) { return INIT; }
