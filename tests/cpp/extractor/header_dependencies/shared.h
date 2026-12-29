#define ID(x) (x)
#define BASE 7
enum { K = FLAG };
typedef WORD word;
static const int c = FLAG;
static inline int value(void) { return K; }
static inline int size(void) { return sizeof(word); }
static inline int constant(void) { return c; }
static inline int expanded(void) { return ID(FLAG) + BASE; }
