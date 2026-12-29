// Test: Keep function return types and calling attributes through nested pointers.
// Regression: In C17, void first() and unsigned second() shared a return type ID.
extern void first();
void call_first(void) { first(); }
void (*plain)();
void (*prototype)(void);
void (*fatal)(void) __attribute__((noreturn));
void (*outer)(void (*)());
void (*table[2])();
void (*normal)(int);
void (*alternate)(int) __attribute__((ms_abi));
void (*one_reg)(int) __attribute__((regparm(1)));
void (*two_regs)(int) __attribute__((regparm(2)));
