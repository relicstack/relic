// Test: Two include sites resolve to the same header with no declarations.
// Regression: The include path has no file ID when the header supplies no nodes.
#include "marker.h"
#include "./marker.h"
int flag;
