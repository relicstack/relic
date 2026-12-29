// Test: Keep the outer branch selected after an invalid inner #ifdef.
// Regression: Error recovery assigns the inner #else to the outer block.
#if 1
#ifdef 3
#else
int selected;
#endif
#else
int skipped;
#endif
