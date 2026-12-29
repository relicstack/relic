// Test: Keep labels at their written positions, including arguments after a flag.
// Regression: Splitting text at = confuses labels, strings, flags and identifier values.
void api(void) __attribute__((availability(macos, introduced=10.15, deprecated=11.0, strict, message="x=y")));
void ext(void) __attribute__((external_source_symbol(language="Swift", defined_in="Test", generated_declaration)));
int logit(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
