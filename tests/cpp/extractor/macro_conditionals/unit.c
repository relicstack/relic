// Test: Treat FEATURE as defined even though its value is zero.
// Regression: Testing its value reverses the outcomes of #ifdef and #ifndef.
#define FEATURE 0
#ifdef FEATURE
int defined;
#else
int missing;
#endif
#ifndef FEATURE
int absent;
#else
int present;
#endif
#if 0
#elifndef FEATURE
int disabled;
#elifdef FEATURE
int enabled;
#else
int fallback;
#endif
