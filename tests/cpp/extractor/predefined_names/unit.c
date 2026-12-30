// Test: Give both uses of `__func__` in `run` the same array ID.
// Regression: A match on string contents also selects an ordinary string literal.
#define HERE __func__
const char *run(int n) { return n ? HERE : __func__; }
const char *next(void) { return __func__; }
int length(void) { return sizeof __FUNCTION__ + sizeof __PRETTY_FUNCTION__; }
const char *text(void) { return "run"; }
