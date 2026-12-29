// Test: Track header definitions that depend on FLAG or WORD through aliases.
// Regression: A change to an enum or typedef leaves an old value in a function body.
#define ID(x) (x)
#define BASE 7
enum { K = FLAG };
typedef WORD word;
static const int c = FLAG;
static inline int value(void) { return K; }
static inline int size(void) { return sizeof(word); }
static inline int constant(void) { return c; }
static inline int expanded(void) { return ID(FLAG) + BASE; }
