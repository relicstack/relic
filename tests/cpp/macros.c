// relic macro tests: exercises find_macro and get_macro_uses. Companion to
// controlflow.c. macros.h holds the header-side cases.
#include "macros.h"

// find_macro MAX: defined in macros.h (99), then undefined and redefined twice
// here (10, then 20), so three rows come back. The #undef lines are not uses.
#undef MAX
#define MAX 10
#undef MAX
#define MAX 20

// find_macro SQ: a function-like macro (kind "function").
#define SQ(x) ((x) * (x))

// find_macro FLAG: an object-like macro with an empty body.
#define FLAG

// find_macro NOARGS / VARIADIC: function-like with zero params, and variadic.
#define NOARGS() 7
#define VARIADIC(fmt, ...) fmt, __VA_ARGS__

// find_macro MULTI: a definition continued over three lines with backslashes.
// Its body is the joined replacement text and its span covers all three lines.
#define MULTI(a, b) \
    ((a) + \
     (b))

// find_macro SAME: an identical redefinition is legal C, so two rows.
#define SAME 1
#define SAME 1

// find_macro max: names are case-sensitive, so this is not MAX.
#define max 5

// find_macro SELF: a macro that expands to its own name (expands once, then stops).
#define SELF SELF

// get_macro_uses SQ: TWICE's body uses SQ, so expanding TWICE also expands SQ.
#define TWICE(x) (SQ(x) + SQ(x))

// find_macro DEAD / get_macro_uses MAX: nothing in a skipped #if 0 block is
// seen, so DEAD is never defined and this MAX is not a use.
#if 0
#define DEAD 1
int dead_use = MAX;
#endif

// get_macro_uses FLAG: named by #ifdef without being expanded (kind "reference").
#ifdef FLAG
int flag_on = 1;
#endif

// get_macro_uses MAX / NOARGS: defined(X) and `defined X` are references too.
#if defined(MAX) && defined NOARGS
int both_defined = 1;
#endif

// get_macro_uses NEVER_DEFINED: a reference to a name with no definition still
// counts as a use of that name.
#ifndef NEVER_DEFINED
int never_defined = 1;
#endif

// get_macro_uses MAX: a use inside a preprocessor condition is an expansion.
#if MAX > 5
int max_is_big = 1;
#endif

// get_macro_uses SELF: expanded in this declaration and in use_macros.
int SELF = 3;

int use_macros(void) {
    // get_macro_uses SQ: the identifier SQ not followed by `(` is not expanded,
    // so this line is not a use.
    int SQ = 2;
    // get_macro_uses: MAX twice (plain, and as SQ's argument), SQ twice here plus
    // once inside TWICE, MULTI spanning two lines, HDR_LIMIT from the header.
    return MAX + SQ(3) + SQ(MAX) + TWICE(2) + NOARGS() + SELF + MULTI(1,
        2) + HDR_LIMIT + max;
}
