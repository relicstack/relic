// Test: Keep each runtime bound in dimension order, even in a[n][n].
// Regression: A fixed middle dimension shifts later bounds to the wrong index.
void resize(int n, int m) {
    int a[n][m];
    int b[3][m];
    int c[n][2][m];
    int d[n][n];
}
