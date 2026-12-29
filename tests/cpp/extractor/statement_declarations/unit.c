// Test: Keep each block declaration in order, including repeated externs.
// Regression: Joining by variable ID merges separate declarations of shared.
extern int shared;
void test(void) {
    extern int shared;
    extern int shared;
    int a, b;
    { extern int shared; }
    typedef int Count;
    void flush(void);
}
