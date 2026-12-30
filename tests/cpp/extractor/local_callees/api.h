// Test: Link the call in `f` to the `static` function `cb` in each source file.
// Regression: Both calls refer to the same `cb` when two files include `api.h`.
static inline int f(void) { return cb(); }
