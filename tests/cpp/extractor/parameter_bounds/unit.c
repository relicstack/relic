// Test: Keep bounds from prototypes and definitions before array adjustment.
// Regression: Converting an array parameter to a pointer loses its written bound.
void copy(int len, int dst[static len], const int src[len]);
void copy(int n, int out[static n], const int in[n]) { out[0] = in[0]; }
void fixed(int a[8], int b[], int c[*], int *p);
void nested(int n, int (*p)[8], int (v)[n+1]);
