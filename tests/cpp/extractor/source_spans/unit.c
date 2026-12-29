// Test: Include the last character of literals, comments and continued tokens.
// Regression: A span ends at the start of its final token or runs into the next one.
#define NUMBER 456
#define ID(x) (x)
#define EMPTY
int x = 123; /*x*/
int y = NUMBER; // one
int z = ID(789);
int joined = 12\
34;
char *s = "word";
/* two
   lines */int last;
