// Test: Keep adjacent comments separate and bind the doc comment to size.
// Regression: An inline comment absorbs the next token or binds to the wrong variable.
/* hello */int x;
/* first *//* second */int y;
/** Size in bytes. */int size;
int value = 1/* units */+ 2;
/* two
lines */ int z;
// trailing line
int last;
