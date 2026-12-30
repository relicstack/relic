// Test: Record `nullptr` as the value that `reset` assigns to `slot`.
// Regression: The assignment facts omit the C++ null pointer literal.
void reset(int *&slot) {
    slot = nullptr;
}
