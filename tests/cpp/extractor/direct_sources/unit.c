// Test: Fail after a declaration, then continue with other.c.
// Regression: The failed file leaks partial facts into a normal extraction.
int partial;
#include "missing.h"
