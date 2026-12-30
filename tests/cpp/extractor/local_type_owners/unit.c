// Test: Link local tags and aliases to the function that declares them.
// Regression: An inner tag can belong to a record and have no declaration statement of its own.
struct Global { int x; };
void first(void) {
    struct Outer { struct Item { int x; } item; };
    typedef struct { int value; } Value;
    enum Mode { OFF, ON };
    struct Global local;
}
void second(void) {
    struct Item { int y; };
    typedef int Value;
}
