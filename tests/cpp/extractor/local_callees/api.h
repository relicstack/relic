// Test: Resolve cb to the static function in each including file.
// Regression: Sharing the header body sends both calls to one file's cb.
static inline int f(void) { return cb(); }
