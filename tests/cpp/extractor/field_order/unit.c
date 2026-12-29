struct S {
#if FLAG
    int a, b;
    int x;
#else
    int b, a;
    int x;
#endif
};
struct S s = {1};
