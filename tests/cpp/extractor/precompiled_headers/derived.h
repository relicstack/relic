// Test: Build a second PCH on top of common.h.
// Regression: A reader that visits only the latest header misses the first load.
typedef Count Derived;
