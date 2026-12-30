// Test: Clang loads Count before it reports a missing initializer.
// Regression: Discarding a failed command's AST also removed its PCH load.
Count before_error;
Count broken = ;
