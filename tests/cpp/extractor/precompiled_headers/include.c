// Test: Read Count through a textual include, a module or a clang-cl PCH.
// Regression: A cached module must not count as a precompiled header load.
#include "common.h"
Count included;
