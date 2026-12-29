// Test: Discard the declaration and macro before a missing include by default.
// Regression: A failed command leaves partial nodes in the database.
#define X 3
int partial = X;
#include "missing.h"
