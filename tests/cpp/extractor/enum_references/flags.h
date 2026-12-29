// Test: Give ON and OFF a declaration site in a separate header.
// Regression: An enum use in the source file loses its link to the header.
enum Flag { OFF, ON };
