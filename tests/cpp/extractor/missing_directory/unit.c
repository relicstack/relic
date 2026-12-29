// Test: Keep both valid builds when the middle working directory is missing.
// Regression: A failed directory change reuses the previous build's directory.
int shared;
int x = VALUE;
