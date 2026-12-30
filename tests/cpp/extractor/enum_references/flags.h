// Test: Record the declarations of `OFF` and `ON` in `flags.h`.
// Regression: A reference in the source file loses the link to the `enum` constant.
enum Flag { OFF, ON };
