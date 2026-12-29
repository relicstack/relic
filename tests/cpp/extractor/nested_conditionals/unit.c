// Test: Record the selected arm separately at each nesting level.
// Regression: An inner #else changes which outer branch appears active.
#if 1
#if 0
#elif 0
#else
int inner;
#endif
#else
int skipped;
#endif
#if 0
#elif 0
#elif 1
int middle;
#else
int fallback;
#endif
#if 1
#elif 1
#endif
