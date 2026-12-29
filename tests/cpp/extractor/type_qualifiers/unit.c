// Test: Each qualifier belongs to a specific pointer or pointee type.
// Regression: A combined qualifier string hides volatile or puts it on the pointer.
const volatile int *restrict p;
int *const *volatile chain;
int *plain;
const int scalar = 0;
