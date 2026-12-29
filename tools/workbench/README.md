# Relic Workbench

Use the Workbench to trace a query from a line of C to the facts that
produce each result. It runs locally and stores extraction data in
temporary directories.

## Start the server

From the engine root, initialize the query library, build Relic and start
the server with Python 3.

```sh
git submodule update --init --recursive
make build
python3 tools/workbench/server.py
```

Open [127.0.0.1:7311](http://127.0.0.1:7311).

## Inspect a free and a later clear

Paste this into **Source**. Include the header so Clang can resolve `free`
and `NULL`. With auto-run enabled, extraction starts after you stop typing.

```c
#include <stdlib.h>

void release(char *p, int *count) {
    free(p);
    ++*count;
    p = NULL;
}
```

1. In **AST**, expand the function body. The block has three children.
   Select the call at `[0]` and the assignment at `[2]` to highlight them.
2. In **Facts**, select `stmt_child`. Look for the same parent ID and
   different indexes. Choose **All** to see every nonempty relation.
3. In **Query**, search for `get_freed_not_nulled` and run it. The clear
   follows a statement that leaves `p` alone, so the result should be empty.
4. Delete `p = NULL;`, extract again and rerun the query. The result should
   now include `p` in `release`.

## Trace a rule

1. Open **Debug** and select the `result` rule as the starting point.
   Click a line number to set a breakpoint. Click it again to remove it.
2. Press ▶ to run to the next breakpoint, a configured stop on an empty
   result, or the end. Hover over the controls for restart and step actions.
3. Follow the highlighted condition. Each table shows the rows that
   survived that step. Hover over a cell to follow the same value between
   tables. The arrows and `from previous` column show which rows contributed.
   Click a row to highlight its source nodes.

The debugger computes the steps when you start. The buttons navigate
those results. Debug follows Query edits until you edit the Debug copy.
Reloading restores both editors. Loading a library query replaces the
Debug copy.

## Inspect string literals

For a query that returns literal values, use `.output result(IO=jsonfile)`.
The workbench reads each value as one cell, even when it contains a tab or
newline. Debug steps use this format automatically. See the [example
query](../../docs/writing-a-query.md#return-string-literals).

## Inspect relationships

- Ctrl+click a source token to select its facts and graph node. Expand
  **Graph** on the right to see connections. A dashed ring marks an
  indirect call. Toggle relations in the legend to reduce clutter.
- Drag a pane divider to change the width. The handle under the query
  editor changes its height. The Workbench remembers pane widths and
  whether the graph was collapsed.
- Leave **stdlib** enabled to load `queries/lib/stdlib.dl`. Turn it off
  to work with the [raw schema](../../model/schema/cpp.dl) while fixing
  a helper that fails to compile. Query runs also load policy files from
  `queries/data/cpp/`.

For a complete rule with expected output, see
[Writing a query](../../docs/writing-a-query.md).
