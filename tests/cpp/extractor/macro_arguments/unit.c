// Test: Keep empty macro arguments in their original positions.
// Regression: An omitted argument shifts the following values to earlier slots.
#define ZERO() 0
#define IGNORE(a) 0
#define SECOND(a, b) (b)
#define THREE(a, b, c) ((a + 0) + (b + 0) + (c + 0))
#define OPTIONAL(a, ...) ((a + 0) + (__VA_ARGS__ + 0))
#define ONLY(...) 0
#define EMPTY

int zero = ZERO();
int one = IGNORE();
int first = SECOND(, 42);
int middle = THREE(1,,3);
int last = THREE(1,2,);
int all = THREE(,,);
int comment = IGNORE(/* no tokens */);
int expanded = IGNORE(EMPTY);
int omitted = OPTIONAL(1);
int explicit_empty = OPTIONAL(1,);
int variadic = ONLY();
int both = OPTIONAL(,);

#define B(a) (a)
#define A B(1)
#define OUTER A
#define NUM 7
#define REF B(NUM)
#define PASS(x) B(x)
#define ADD(x) B(x + 2)
#define PAIR B(1) + B(2)
#define DROP IGNORE()

int nested = A;
int deep = OUTER;
int reference = REF;
int forwarded = PASS(NUM);
int mixed = ADD(4);
int pair = PAIR;
int blank = DROP;
