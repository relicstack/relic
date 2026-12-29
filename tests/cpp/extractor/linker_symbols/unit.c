// Test: Keep target names for C declarations, including a label on a later prototype.
// Regression: Using the first declaration loses the label. Reusing its name loses target prefixes.
int count = 3;
int plain(void) { return count; }
int renamed(void);
int renamed(void) __asm__("entry");
int renamed(void) { return 0; }
int data __asm__("data_slot") = 1;
