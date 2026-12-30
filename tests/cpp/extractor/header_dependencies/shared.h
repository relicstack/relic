// Test: Update the header facts when a command changes `FLAG` or `WORD`.
// Regression: A function still uses the previous `enum` value or size of `word`.
#define ID(x) (x)
#define BASE 7
enum { K = FLAG };
typedef WORD word;
static const int c = FLAG;
static inline int value(void) { return K; }
static inline int size(void) { return sizeof(word); }
static inline int constant(void) { return c; }
static inline int expanded(void) { return ID(FLAG) + BASE; }
