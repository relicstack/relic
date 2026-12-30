// Test: Keep the resolved array type of each declaration of `values`.
// Regression: A join on the variable ID gives every declaration both array types.
extern int values[];
int values[10];
extern int values[];

int inferred[] = {1, 2};
extern int (*rows)[];
int (*rows)[4];

void copy(int data[3]) {
    int first = data[0];
}
