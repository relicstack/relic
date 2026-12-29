// Test: Record lane count, element type and total size for vector types.
// Regression: Vectors of equal byte size lose the distinction between int and float.
int lanes __attribute__((vector_size(16)));
float samples __attribute__((vector_size(16)));
unsigned char bytes __attribute__((vector_size(8)));
typedef int Four __attribute__((vector_size(16)));
Four plain;
const Four qualified;
