// Test: Record the assignment of nullptr to the pointer reference slot.
// Regression: The C++ null pointer literal disappears from assignment facts.
void reset(int *&slot) {
    slot = nullptr;
}
