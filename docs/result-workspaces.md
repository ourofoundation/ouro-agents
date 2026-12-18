# Workspaces for agent tool results

A regular agent can turn a JSON tool result into an interactive view in a
private, two-person Ouro chat. Put a template in `workspaces/*.json` under
the agent's configured workspace and restart the worker. The server loads up
to 16 valid files in filename order and uses the first matching template for
each tool call. Invalid templates are skipped. The loader treats these files
as data, with no code imports or environment variable interpolation.

## Author a template

Use JSON directly or serialize a typed SDK definition. This example produces
a chart and a table tied to the same rows.

```python
from pathlib import Path
from ouro_agents import Actions, Ask, Column, LineChart, ResultWorkspace, Table

layout = ResultWorkspace(
    title="Run review",
    tools=["read_run"],
    match={"/status": "success"},
    rows="/samples",
    fields={"trial": "/id", "yield_pct": "/value"},
    blocks=[
        LineChart(label="Yield", x="trial", y="yield_pct"),
        Table(
            label="Samples",
            selectable=True,
            columns=[
                Column(field="trial", label="Trial"),
                Column(field="yield_pct", label="Yield (%)", digits=1),
            ],
        ),
        Actions(items=[Ask(label="Compare", prompt="Compare these trials.", min_selected=2)]),
    ],
)

path = Path("workspaces/run.json")
path.parent.mkdir(exist_ok=True)
path.write_text(layout.model_dump_json(indent=2, exclude_none=True))
```

A path traverses literal object keys and list indices separated by slashes.
`-1` selects the last list element. Match paths, optional `subtitle` and
`reference`, metric paths, and `rows` start at the tool result. Field paths
start at each row. A list of paths takes the first non-null value. Only the
projected fields and bound block values appear in the workspace. The original
tool receipt retains its normal visibility.

## Supported blocks

- `Metrics(items=[Metric(label="Total", path="/total")])` presents up to four values.
- `LineChart` draws a numeric series. Use `band=("lower", "upper")` and
  `band_label` for an interval.
- `Table` shows named columns. Set `selectable=True` to highlight up to 12 rows
  across blocks. Numeric columns and metrics accept optional `digits`.
- `Actions` opens an editable chat follow-up. A positive `min_selected`
  requires a selection and attaches the selected rows in source order.
  Other actions refer to the full result. The user reviews and sends the
  message through the conversation's existing spending and permission checks.

## Preview and restore

Test `layout.bind("read_run", result)` with a dictionary or JSON string. It
returns a versioned snapshot or `None`. With the frontend in development, open
`/workspace-lab#` followed by a URL-encoded JSON snapshot. Use synthetic data
only. Preview links enter browser history, and sends are simulated.

The server records each valid snapshot in `metadata.result_workspace` on its
tool message. The web client reads the saved version directly. Template
edits apply to future results. Workspace history follows the loaded messages.
A malformed or truncated response leaves the chat usable and the previous
revision intact. Limits are 64 KiB per template, 128 KiB per snapshot, eight
blocks, 1,024 rows, and 12 fields per row. Cells are finite numbers or short
strings. Delegated assistants use their own [host views](delegated-assistants.md).
