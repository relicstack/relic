// Test: Load common.h as a PCH before declaring first.
// Regression: A failed load must not count as a use of the requested path.
Count first;
