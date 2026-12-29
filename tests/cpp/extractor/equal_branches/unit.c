// Test: Keep the source line of each return when FLAG changes.
// Regression: Identical return values merge two distinct source locations.
int f(void) {
#if FLAG
    return 3;
#else
    return 3;
#endif
}
