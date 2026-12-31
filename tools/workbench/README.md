# Relic Workbench

Use the Workbench to trace a query from a line of C to the facts that
produce each result. The local server stores extraction data in
temporary directories. The browser saves edits to **Source**, **Query**
and **Debug** in local storage.

## Start the server

The Workbench runs Relic and Soufflé on your computer. Check out the
query library and [build the native engine](../../docs/build.md#build-the-native-engine).
Then start the server with Python 3 from the engine root.

```sh
python3 tools/workbench/server.py
```

Open [127.0.0.1:7311](http://127.0.0.1:7311).

## Inspect a free and a later clear

The function `release` frees the memory that `p` points to. It updates
the count before it sets `p` to `NULL`. Use the query to check whether
the update affects the result.

Select **C** and paste the example into **Source**. Include the header
so Clang can resolve `free` and `NULL`. With **auto-run** enabled,
extraction starts after you stop typing. Otherwise, click **Extract**.

```c
#include <stdlib.h>

void release(char *p, int *count) {
    free(p);
    ++*count;
    p = NULL;
}
```

1. Open **AST** to see the abstract syntax tree. Expand the function
   body. The block has three children. Select the call at `[0]` and
   then the assignment at `[2]` to highlight each in the source.
2. In **Facts**, select `stmt_child`. Look for the same parent ID and
   different indexes. Choose **All facts** to see every nonempty relation.
3. In **Query**, search for `get_freed_not_nulled`. Select the query
   and click **Run**. The update to `*count` does not refer to `p`.
   The query finds the assignment to `p` and reports no rows.
4. Delete `p = NULL;`. Extract the source again and rerun the query.
   The result now includes `p` in `release`.

## Trace a rule

1. Open **Debug** and select the `result` rule as the starting point.
   Click a line number to set a breakpoint. Click it again to remove it.
2. Press **▶** to run to the next breakpoint or the end of the rule.
   With **Stop on empty** enabled, the debugger also stops when a
   condition removes all rows. Hover over a control to see its action.
3. Follow the highlighted condition. Each table shows the rows that
   match that step. Hover over a cell to follow the same value between
   tables. The arrows and `from previous` column show which rows contributed.
   Click a row to highlight its source nodes.

The debugger computes the steps when you start. The buttons navigate
those results. Debug follows Query edits until you edit the Debug copy.
Reloading restores both editors. Loading a library query replaces the
Debug copy.

## Inspect string literals

For a query that returns literal values, use `.output result(IO=jsonfile)`.
The Workbench reads each value as one cell, even when it contains a tab or
newline. Debug steps use this format automatically. See the [example
query](../../docs/writing-a-query.md#return-string-literals).

## Inspect relationships

- Ctrl+click a source token to select its facts and graph node. Expand
  **Graph** on the right to see connections. A dashed ring marks an
  indirect call. Toggle relations in the legend to reduce clutter.
- Drag a pane divider to change the width. The handle under the query
  editor changes its height. The Workbench remembers pane widths and
  whether the graph was collapsed.
- Leave **stdlib** enabled to load `queries/lib/stdlib.dl` automatically.
  To work with the [raw schema](../../model/schema/cpp.dl) while fixing a
  helper, turn off **stdlib**. Remove any `#include "lib/stdlib.dl"`
  from the editor too. Query runs also load policy files from
  `queries/data/cpp/`.

For a complete rule with expected output, see
[Writing a query](../../docs/writing-a-query.md).
