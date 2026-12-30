// Test: Locate each field name in a chain and in a macro argument.
// Regression: The name starts at the base object or at the enclosing macro.
struct Item { union { int value; }; unsigned flag : 1; };
struct Box { struct Item item; };
#define READ(p, f) ((p)->f)
#define FORWARD(p, f) READ(p, f)
#define GET(p) ((p)->value)
#define NAME value
#define ID(x) x
#define TWICE(x) ((x) + (x))
#define CAT(a, b) a##b
int use(struct Box *b, struct Item *p) {
    b->item.value = p->value;
    p->
        flag = 1;
    return FORWARD(p, value) + GET(p) + p->NAME
        + p->ID(value) + TWICE(p->value)
        + p->CAT(val, ue) + READ(p, NAME);
}
