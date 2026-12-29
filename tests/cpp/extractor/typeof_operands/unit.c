// Test: Distinguish type operands from expressions in GNU typeof.
// Regression: Keeping only the result type loses the reference to word or other.
int word, other;
__typeof__(word) typed;
__typeof__(other) second;
__typeof__(long) number;
void local(void) {
    __typeof__(word + 1) sum;
    __typeof__((int)other) cast;
}
