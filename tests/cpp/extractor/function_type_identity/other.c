// Test: Equivalent callbacks in different files keep the same type through a typedef.
// Regression: Changing a nested callback return type also changes its enclosing type.
extern unsigned second();
unsigned call_second(void) { return second(); }
typedef void Action();
Action *another;
unsigned (*number)();
void (*other_outer)(unsigned (*)());
unsigned (*other_table[2])();
void (*outer_copy)(void (*)());
void (*table_copy[2])();
void (*fatal_copy)(void) __attribute__((noreturn));
void (*alternate_copy)(int) __attribute__((ms_abi));
void (*one_reg_copy)(int) __attribute__((regparm(1)));
