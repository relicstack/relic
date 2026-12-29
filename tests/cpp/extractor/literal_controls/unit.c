// Test: Keep string values intact from extraction through query output.
// Regression: Tabs and line breaks turn into spaces or split a result row.
const char *values[] = {"a\tb\r\n", "a\\tb\\r\\n", "\"quote\"", "a\0b", "", "\n\n"};
