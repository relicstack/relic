// Test: Link functions declared through Handler and Callback to their typedefs.
// Regression: A pointer or a return-type alias looks like a function typedef declaration.
typedef int Count;
typedef int Handler(int);
typedef Handler Callback;
Handler run;
int run(int x) { return x; }
Callback first, second;
Handler (wrapped);
Count plain(Count);
Handler *pointer;
void local(void) { Callback flush; }
typedef void Task(int);
Task stop __attribute__((noreturn));
typedef void Task(int);
Task (finish) __attribute__((noreturn));
