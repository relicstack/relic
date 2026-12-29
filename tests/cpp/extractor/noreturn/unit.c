#if FLAG
_Noreturn
#endif
void die(void);
int f(int x) { if (x) die(); return 1; }
