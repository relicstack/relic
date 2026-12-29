// Test: Follow each value to its full field and array path.
// Regression: A nested designator skips a level or shifts the next positional value.
struct Pair { int a, b; };
struct Outer { struct Pair obj, items[4]; int tail; };

struct Outer outer = { .obj.a = 1, 2, .items[2].b = 3, 4, 5, 6 };
struct Pair table[4] = { [1].a = 7, 8, [3] = { .b = 9 } };
int grid[2][3] = { [1][0] = 10, 11 };
struct Outer nested = { .obj = { .b = 12 }, .tail = 13 };
struct Outer repeated = { .obj.a = 14, .obj.b = 15, .obj.a = 16 };
struct Outer mixed = { .items[1] = { 17, 18 } };
union Choice { int other; struct Pair pair; };
union Choice choice = { .pair.b = 19 };
struct Pair flat[2] = { 20, 21, 22, 23 };
