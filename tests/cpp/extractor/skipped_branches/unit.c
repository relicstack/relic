// Test: Keep skipped directives with their condition and enclosing block.
// Regression: A skipped nested block makes a later #elif appear selected.
#if 1
int first;
#elif 1
int next;
#else
int last;
#endif

#if 0
#if 0
#else
#endif
#elif 0
#elif 1
int enabled;
#elif 0
#elif 3
#if 1
#else
#endif
#else
#endif

#if 1
#elifdef FOO
#elifndef BAR
#else
#endif

#if 0
#if 1
#else
#endif
#else
#endif

#if 1
#else
#if 0
#else
#endif
#endif
