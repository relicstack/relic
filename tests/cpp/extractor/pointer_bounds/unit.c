// Test: Keep runtime bounds inside pointer declarations and statement expressions.
// Regression: Walking only the initializer misses count in the declared type.
int count = 3;
int cols = 4;

int width(void *q) {
    return sizeof(({ int (*p)[count] = q; 0; }));
}

int value(void *q) {
    return ({ int (*p)[count] = q; 0; });
}

void declarations(void *q) {
    int (*a)[count][cols + 1] = q, (**b)[cols] = q;
    int (*c)[cols];
    int matrix[count][cols];
    int (*rows[count])[cols];
    typedef int Row[count];
    Row *alias = q;
    int (*fixed)[12] = q;
}

int outer(void *q) {
    return sizeof(sizeof(*({ int (*p)[count] = q; p; })));
}

int inner(void *q) {
    return sizeof(*({ int (*p)[count] = q; p; }));
}

int type_value(void *q) {
    typeof(int (*)[count]) p = q;
    return 0;
}

int type_width(void *q) {
    return sizeof(({ typeof(int (*)[count]) p = q; 0; }));
}

int expression_width(void *q) {
    return sizeof(({
        typeof(({
            int (*p)[count] = q;
            p;
        })) r = q;
        0;
    }));
}

int fixed_type(void) {
    typeof(count) x = cols;
    return x;
}
