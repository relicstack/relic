// Test: Keep the names and types at each declaration of `read_count`.
// Regression: A join on the function ID gives both sites the same return name and loses the array bound.
typedef int Count;
Count
read_count(int values[4]);
int read_count(int *p) { return p[0]; }

typedef int Buffer[8];
void inspect(Buffer, int cb(int), int a[static 4], int b[const 4], int plain[4]);
typedef int Handler(int);
Handler process;
