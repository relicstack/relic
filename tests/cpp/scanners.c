// relic scanner tests: exercises the whole-codebase bug-pattern queries
// (alloc/free/memcpy/unsafe-string/weak-crypto/string-compare/strlen-alloc).
// Companion to taint.c, which covers the taint and navigation queries.
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <stdio.h>

// Weak crypto primitives have no standard header here; declare prototypes so the
// calls resolve to a real callee (the extractor needs a direct callee).
void MD5(const unsigned char *d, unsigned long n, unsigned char *md);
void SHA1(const unsigned char *d, unsigned long n, unsigned char *md);

// get_memcpy_like_calls
void mem_ops(char *dst, const char *src, int n) {
    memcpy(dst, src, n);
    memset(dst, 0, n);
}

// get_alloc_sites + get_free_sites
void alloc_ops(int n) {
    char *a = malloc(64);
    char *b = calloc(n, 8);
    free(a);
    free(b);
}

// get_freed_not_nulled: p is flagged (the statement after free(p) is free(q),
// not `p = NULL`); q is the safe control (nulled on the very next statement).
void freed_not_nulled_ops(int n) {
    char *p = malloc(n);
    char *q = malloc(n);
    free(p);
    free(q);
    q = 0;
}

// get_unsafe_string_ops
void unsafe_ops(char *dst, const char *src) {
    strcpy(dst, src);
    strcat(dst, src);
    sprintf(dst, "%s", src);
}

// get_string_comparisons
int cmp_ops(const char *a, const char *b) {
    return strcmp(a, b) == 0 && strncmp(a, b, 4) == 0;
}

// get_weak_crypto_calls
void crypto_ops(const unsigned char *d, unsigned long n, unsigned char *md) {
    int r = rand();
    (void)r;
    MD5(d, n, md);
    SHA1(d, n, md);
}

// get_strlen_allocs (the classic missing +1)
char *dup_missing_nul(const char *s) {
    char *p = malloc(strlen(s));
    return p;
}

// get_uninit_locals: `n` is declared without an initializer and later read.
int uninit_use(int flag) {
    int n;              // no initializer
    if (flag) n = 1;    // assigned on one path only
    return n;           // read (possibly uninitialized)
}

// get_global_reads: the mention in read_counter is a read; the three in
// bump_counter are writes and must not show up.
int g_counter;

void bump_counter(int n) {
    g_counter = 0;      // write (assignment lhs)
    g_counter += n;     // write (compound assign)
    g_counter++;        // write (increment)
}

int read_counter(int bias) {
    int a = g_counter;  // read
    return a + bias;
}

// Corner cases.

// get_alloc_sites alloc_corners: realloc (two args), a call through a function
// pointer, a cast-wrapped call, and a call through a macro are all allocation
// sites. Storing malloc's address in `unused` without calling it is not.
#define ALLOC(n) malloc(n)
void *(*alloc_fp)(size_t) = malloc;
void alloc_corners(char *old, int n) {
    char *r = realloc(old, n);
    char *f = alloc_fp(16);
    char *c = (char *)malloc(n * 2);
    char *m = ALLOC(32);
    void *(*unused)(size_t) = malloc;
    (void)r; (void)f; (void)c; (void)m; (void)unused;
}

// get_free_sites free_corners: free(NULL), freeing a struct member, and a free
// through a macro are all free sites.
#define RELEASE(p) free(p)
struct Buf { char *data; };
void free_corners(struct Buf *b, char *p) {
    free(NULL);
    free(b->data);
    RELEASE(p);
}

// get_freed_not_nulled nulled_with_null: `p = NULL` (not a literal 0) right after
// the free. Not flagged.
void nulled_with_null(char *p) {
    free(p);
    p = NULL;
}

// get_freed_not_nulled nulled_later: p is nulled two statements after the free.
// Not flagged.
void nulled_later(char *p, char *q) {
    free(p);
    q = NULL;
    p = NULL;
}

// get_freed_not_nulled nulled_on_one_path: only one branch nulls p, so the other
// path keeps a dangling pointer. Flagged.
void nulled_on_one_path(char *p, int c) {
    free(p);
    if (c) p = NULL;
}

// get_freed_not_nulled nulled_on_one_path_zero: the same shape, nulling with a
// literal 0. Still only one path nulls p, so flagged.
void nulled_on_one_path_zero(char *p, int c) {
    free(p);
    if (c) p = 0;
}

// get_freed_not_nulled member_not_nulled: the freed pointer is a struct field and
// is never nulled. Flagged.
void member_not_nulled(struct Buf *b) {
    free(b->data);
}

// get_freed_not_nulled nested_block_nulled: the free and the nulling are both in
// the `{ }` of the if, so p is nulled right after the free. Not flagged.
void nested_block_nulled(char *p, int c) {
    if (c) { free(p); p = 0; }
}

// get_freed_not_nulled braceless_if: the free is the body of an `if` without
// braces and p is never nulled. Flagged.
void braceless_if(char *p, int c) {
    if (c) free(p);
}

// get_uninit_locals assigned_before_read: written before any read. Not flagged.
int assigned_before_read(void) {
    int x;
    x = 5;
    return x;
}

// get_uninit_locals init_by_pointer: initialized through its address. Not flagged.
void set_int(int *out);
int init_by_pointer(void) {
    int x;
    set_int(&x);
    return x;
}

// get_uninit_locals static_local: statics are zero-initialized. Not flagged.
int static_local(void) {
    static int s;
    return s;
}

// get_uninit_locals declared_unused: never read. Not flagged.
void declared_unused(void) {
    int unused;
}

// get_uninit_locals mixed_decl: `a` has no initializer and is read (flagged); `b`
// is initialized (not flagged).
int mixed_decl(void) {
    int a, b = 1;
    return a + b;
}

// get_memcpy_like_calls memcpy_corners: bzero (two args), memmove, and the
// compiler builtin __builtin_memcpy are all memcpy-like.
void memcpy_corners(char *d, const char *s, int n) {
    bzero(d, n);
    memmove(d, s, sizeof(int));
    __builtin_memcpy(d, s, 8);
}

// get_unsafe_string_ops unsafe_corners: strncpy and snprintf are on the banned
// list; a call to strcpy through a function pointer counts; my_strcpy is a user
// function with a similar name and does not.
char *my_strcpy(char *d, const char *s) { (void)s; return d; }
void unsafe_corners(char *d, const char *s) {
    char *(*cp)(char *, const char *) = strcpy;
    strncpy(d, s, 4);
    snprintf(d, 4, "%s", s);
    cp(d, s);
    my_strcpy(d, s);
}

// get_string_comparisons cmp_corners: memcmp and strcasecmp count, and so does a
// strcmp hidden inside a macro.
#define STREQ(a, b) (strcmp((a), (b)) == 0)
int cmp_corners(const char *a, const char *b) {
    int r = memcmp(a, b, 4) == 0;
    r |= strcasecmp(a, b) == 0;
    r |= STREQ(a, b);
    return r;
}

// get_weak_crypto_calls crypto_corners: MD5_Init and DES_ecb_encrypt match the
// weak-name prefixes; rand_r and mbedtls_md5 are weak too. DESTROY_buffer only
// starts with the letters DES and must not match.
void MD5_Init(void *c);
void DES_ecb_encrypt(void *c);
void mbedtls_md5(const unsigned char *d, unsigned long n, unsigned char *o);
void DESTROY_buffer(void *c);
void crypto_corners(void *c, unsigned *seed, const unsigned char *d, unsigned char *o) {
    MD5_Init(c);
    DES_ecb_encrypt(c);
    rand_r(seed);
    mbedtls_md5(d, 4, o);
    DESTROY_buffer(c);
}

// get_strlen_allocs dup_with_nul: the correct `strlen(s) + 1`. Not flagged.
char *dup_with_nul(const char *s) { return malloc(strlen(s) + 1); }

// get_strlen_allocs dup_via_var: the length goes through a variable first.
// Flagged.
char *dup_via_var(const char *s) {
    size_t n = strlen(s);
    return malloc(n);
}

// get_strlen_allocs dup_reassigned: n starts as strlen(s) but is overwritten with
// a constant before the allocation. Not flagged.
char *dup_reassigned(const char *s) {
    size_t n = strlen(s);
    n = 64;
    return malloc(n);
}

// get_strlen_allocs dup_calloc: calloc's count is strlen(s). Flagged.
char *dup_calloc(const char *s) { return calloc(strlen(s), 1); }

// get_global_reads / get_global_writes global_corners.
int g_other;
int g_arr[4];
struct Pt { int x; } g_pt;
static int g_static;
void set_global(int *out);
void global_corners(void) {
    g_other = g_other + 1;  // write (lhs) and read (rhs)
    g_arr[0] = 1;           // write through a subscript, not a read
    g_pt.x = 2;             // write through a member, not a read
    (g_static)++;           // write through parentheses, not a read
    ((g_static)) = (g_other); // write through nested parentheses; rhs is a read
    (g_static) += (g_other); // compound write through parentheses; rhs is a read
    set_global(&g_other);   // only the address is taken: not a read
}

// get_global_reads shadow_global: this g_counter is a local that shadows the
// global, so neither query reports it.
int shadow_global(void) {
    int g_counter = 5;
    return g_counter;
}
