// Test: Link the test and true arm of next() ?: 7 to one value.
// Regression: The omitted arm introduces a second call or loses a promotion.
int next(void);
int first(void) { return next() ?: 7; }
int nested(void) { return next() ?: next() ?: 1; }
int ordinary(void) { return next() ? next() : 1; }
long converted(int v) { return v ?: 1L; }
int *pointer(int *p, int *q) { return p ?: q; }
char byte(void);
int promoted(void) { return byte() ?: 7; }
int parens(void) { return (next()) ?: 1; }
int sum(void) { return (next() + 1) ?: 4; }
