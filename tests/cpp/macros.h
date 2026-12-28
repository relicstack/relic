// relic macro tests: a project header, so find_macro and get_macro_uses see a
// definition and a use that cross the header boundary. Included by macros.c.

// find_macro HDR_LIMIT: defined here, used in macros.c.
#define HDR_LIMIT 64

// find_macro MAX: a first definition in the header, before macros.c undefines it.
#define MAX 99
