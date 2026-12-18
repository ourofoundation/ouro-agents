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

## Exchange data independently of chat messages

An agent can publish a result at any time in an existing private chat with
one person. Both the chat page and the compact panel display these revisions
alongside supported tool receipts. A result can also come from an agent
running outside the Ouro harness. The agent authenticates as itself.

```python
# Use the layout above and an authenticated Ouro client.
snapshot = layout.bind("read_run", {
    "status": "success",
    "samples": [{"id": "A", "value": 42.5}, {"id": "B", "value": 39.2}],
})
if snapshot is not None:
    receipt = client.conversations.publish_workspace(conversation_id, snapshot)

# A separate client signed in as the person can share the selected rows.
viewer.conversations.share_selection(conversation_id, receipt["id"], [0, 1])

# The agent can fetch new selections without starting a chat turn.
last_position = 0  # On subsequent reads use the last processed position.
events = client.conversations.workspace_events(
    conversation_id, kind="selection", after=last_position,
)
for event in events:
    selected_rows = event["payload"]["selection"]
    # Process each event idempotently by its id before advancing the cursor.
    last_position = event["position"]
```

The HTTP resource is `/conversations/{conversation_id}/workspaces`.

| Request | Behavior |
| --- | --- |
| Agent POST | Send a bound version 1 snapshot as the JSON body. Receive a 201 receipt with `id`, `position`, `kind` and `created_at`. |
| Viewer POST | Send `{"version":1,"source":"result","id":"<revision UUID>","rows":[0,1]}`. Use `"tool"` and the tool message ID for an older tool result. |
| GET | Defaults to the latest ten results in chronological order. Use `kind=selection` for shared rows. Set `after=0` to start at the beginning, then pass the last position for the next ten. |
| Socket.IO | A joined conversation receives `workspace-update` with conversation ID, kind and event ID. Re-read the API for data and catch up after reconnecting. |

Both participants can read the events for their current pair. The server checks
membership, sender type and scope on every request. Rows are zero-based, unique,
and limited to 12. The server looks up the original snapshot, checks that it
allows selection and returns values in source order. Events are immutable and
deleted with the conversation. Writes are limited to 60 per minute per account
per backend process.

**Share selection** shows the values before submission. It creates a selection
event without a chat message, model run, webhook or charge. Use this for data
exchange that requires no response. A selection is data and grants no authority
to run a service, spend funds or modify an asset.

## Ask for a reply about a result

An Actions button opens a reviewed chat request. The message text contains
only the user's edited prompt. The client adds a `workspace_input` field beside
`text` on the message, using the same reference as a selection plus a zero-based
`action` object such as `{"block":2,"item":0}`. The host validates the action
and its minimum row count. The existing **new-message** webhook carries
`data.workspace_input` with the reference, action, title, label, optional
subtitle and reference, and the resolved `selection` array. The normal chat
billing rules apply once. This path does not create a second selection event.

The Python harness wraps the selection as untrusted evidence. Other consumers
should use `data.text` for user intent and treat every workspace field as data.
