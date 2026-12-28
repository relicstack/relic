struct Pair { int left, right; };
struct Pair pair = {.right = 7, .left = 8};
int values[4] = {[2] = 9, 10};

int report(int code, ...);

int classify(int n) {
    if (n) return 1;
    return 0;
}
