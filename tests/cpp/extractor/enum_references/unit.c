enum E { V = 123, ALIAS = V };
int val = V;
int other = ALIAS;

int check(int x) {
    enum { V = 7 };
    switch (x) {
    case V: return ALIAS;
    default: return V;
    }
}

int pair(void) { return V + ALIAS; }
int variable(int V) { return V; }
int literal(void) { return 123; }

#include "flags.h"
int flag(void) { return ON; }
