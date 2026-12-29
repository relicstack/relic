// Test: Link each GNU statement expression to its block, even inside sizeof.
// Regression: A missing block edge hides the initializer that refers to count.
int count;

int value(void) {
    return ({ int x = count; x; });
}

int width(void) {
    return sizeof(({ int x = count; x; }));
}

int nested(void) {
    return ({ int x = ({ 7; }); x; });
}

void empty(void) {
    ({ });
}
