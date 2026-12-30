// Test: Keep `partial` and `FAILED` from the failed build only with `--allow-partial`.
// Regression: The default extraction keeps declarations from `broken.h`.
#define FAILED 1
int partial = FAILED;
