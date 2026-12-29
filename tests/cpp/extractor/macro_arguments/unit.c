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
