// Test: Keep `Count` and `values[4]` on the prototype of `read_count`.
// Regression: A join on the function ID loses the type at each declaration.
typedef int Count;
Count
read_count(int values[4]);
int read_count(int *p) { return p[0]; }

typedef int Buffer[8];
void inspect(Buffer, int cb(int), int a[static 4], int b[const 4], int plain[4]);
typedef int Handler(int);
Handler process;
