// Test: Keep each type declaration in its written scope.
// Regression: A local tag or a tag inside a record appears at file scope.
struct Packet;
struct Packet { struct Member { int n; } item; };
typedef struct Box { int value; } BoxAlias;
typedef int Count;
enum Color { RED };
void f(void) {
    struct Packet { int local; };
    typedef int Count;
    union U { int n; };
}
