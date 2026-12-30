// Test: A second command loads the same PCH and declares second.
// Regression: Deduplicating by header path alone loses this command's load.
Count second;
