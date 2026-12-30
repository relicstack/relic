// Test: Link each local `struct Item` and alias `Value` to its function.
// Regression: A search for declaration statements misses the tag inside `struct Outer`.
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
