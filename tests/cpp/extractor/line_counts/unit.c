// Test: Count blank, code and comment lines in a file and its declarations.
// Regression: A trailing comment hides code or a multiline comment counts once.
int total = 0;
enum Mode { OFF, ON };

int next(void) {
    /* Keep this
       value. */
    return ++total; // advance
}
