// Test: Record the component type and size of each complex type.
// Regression: A qualified typedef loses the link to its double component.
_Complex float single;
_Complex double pair;
_Complex long double wide;
typedef _Complex double Number;
const Number qualified;
