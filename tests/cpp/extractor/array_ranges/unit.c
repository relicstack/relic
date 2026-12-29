// Test: Each index in [1 ... 3] shares one initializer and the next is 4.
// Regression: Expanding the range creates three calls to next().
static int calls;
static int next(void) { return ++calls; }

int check(void) {
    int simple[5] = { [1 ... 3] = 7, 8 };
    int once[5] = { [1 ... 3] = next(), 9 };
    return simple[0] == 0 && simple[1] == 7 && simple[2] == 7 && simple[3] == 7 &&
           simple[4] == 8 && calls == 1 && once[1] == 1 && once[2] == 1 &&
           once[3] == 1 && once[4] == 9;
}
