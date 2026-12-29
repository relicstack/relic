// Test: Expose these facts only when partial extraction is enabled.
// Regression: Rolling back a failed variant leaves its header declarations behind.
#define FAILED 1
int partial = FAILED;
