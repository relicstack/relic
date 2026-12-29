// Test: Share stable and its documentation while keeping both bodies of variant.
// Regression: A change to FLAG duplicates stable or reuses the wrong return value.
/// A shared definition.
static inline int stable(void) { return 7; }
static inline int variant(void) { return FLAG; }
