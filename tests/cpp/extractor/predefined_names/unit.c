// Test: Two uses of `__func__` in one function refer to the same array.
// Regression: A string literal alone cannot identify the array or distinguish it from a written string.
#define HERE __func__
const char *run(int n) { return n ? HERE : __func__; }
const char *next(void) { return __func__; }
int length(void) { return sizeof __FUNCTION__ + sizeof __PRETTY_FUNCTION__; }
const char *text(void) { return "run"; }
