// Test: Share `stable` and its documentation but keep both definitions of `variant`.
// Regression: A change to `FLAG` duplicates `stable` or loses a return value of `variant`.
/// A shared definition.
static inline int stable(void) { return 7; }
static inline int variant(void) { return FLAG; }
