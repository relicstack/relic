// Test: Keep common in both builds and give each build its own return value.
// Regression: Merging the file as a whole loses a variant of f.
#include "api.h"
int f(void) { return FLAG; }
int common;
