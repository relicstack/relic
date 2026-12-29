// Test: Bind the header call to the including file's private cb.
// Regression: Identical source files cause their static callees to merge.
static int cb(void) { return 1; }
#include "api.h"
