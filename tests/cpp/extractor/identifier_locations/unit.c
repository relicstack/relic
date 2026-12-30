// Test: Locate each identifier, including a name passed through two macros.
// Regression: The declaration range starts at the type and can cover more than one name.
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
