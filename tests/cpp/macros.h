// The file `macros.c` includes `macros.h`. Use `find_macro` and `get_macro_uses`
// to check the definition in the header and the use in the source file.

// For `HDR_LIMIT`, `find_macro` must report the definition in `macros.h`.
#define HDR_LIMIT 64

// Keep the first definition of `MAX` even after `macros.c` uses `#undef MAX`.
#define MAX 99
