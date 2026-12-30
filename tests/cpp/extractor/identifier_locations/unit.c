// Test: Locate each name, including the argument that `FORWARD` passes to `DECLARE`.
// Regression: A declaration range can highlight the type and several names together.
#define DECLARE(n) int n
#define FORWARD(n) DECLARE(n)
#define FIXED() int generated
#define JOIN(n) int n##_count
int x, y;
FORWARD(total);
FIXED();
JOIN(item);
typedef struct Row { int value; } Entry;
enum Color { RED };
void use(int, Entry row);
