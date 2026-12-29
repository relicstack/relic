// Test: Keep written directives and their physical lines across a #line mapping.
// Regression: A skipped #error becomes an active diagnostic or changes the line map.
#warning check build
#if 0
#error inactive
#line 51 "hidden.c"
#endif
#define SOURCE_LINE 42
#line SOURCE_LINE "generated.c"
#warning after mapping
int value;
