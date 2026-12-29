// Test: Compile both values of BROKEN in either order and keep the valid build.
// Regression: One failed variant removes good facts or leaves a partial declaration.
#include "shared.h"
#if BROKEN
#include "broken.h"
#include "missing.h"
#else
int valid = INIT;
#endif
