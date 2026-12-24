# Delegated assistants

Search, Mentor and Creator each have an agent repository. Run each one with
`ouro-agents --config agent.json serve`. Setting `server.delegated_role`
selects a private, stateless HTTP server. It loads the repository's `SOUL.md`
at startup and constructs a fresh Ouro tool loop for each turn. Autonomous
workspaces, shared memory, heartbeats and controller reports stay off.

## Local development

Keep sibling checkouts of `backend`, `ouro-agents`, `ouro-mcp`, `ouro-py`,
`search`, `mentor` and `creator`. Use the normal development setup for the
backend, frontend and local Supabase. Install the two Python projects in
their respective `.venv` directories. Configure the existing role profile
IDs and model provider on the backend.

From the backend checkout run these commands in order.

```sh
python3 scripts/local-assistants.py start
python3 scripts/local-assistants.py status
npm run dev
```

Start the frontend as usual. The development backend reads
`.env.assistants.local` on startup. Restart an already-running backend after
the first setup. The helper creates ignored service credentials with owner-only
permissions. It leaves existing secrets alone and rejects a mismatched pair.
It uses the local backend on 8003, a dedicated MCP on 8096 and these workers.

| Repository | Port | Allowed actions | History / rounds |
| --- | --- | --- | --- |
| Search | 8111 | Ten read-only MCP tools with the asker's permissions | 20 / 8 |
| Mentor | 8112 | Read a supplied skill and propose a document for manual review | 30 / 6 |
| Creator | 8113 | Scoped reads, selected source checks, workspace drafts and private file saves | 24 / 9 |

Use `python3 scripts/local-assistants.py restart` after editing a role or
the runtime. The helper checks recorded PIDs, process modules and listening
ports before stopping a process. Logs are under `scripts/out/assistants`.
Use `python3 scripts/local-assistants.py stop` to stop all four managed services.
All three roles require a running worker. Failed turns are never replayed.

Search's SOUL supports `{who}`, `{today}`, `{scope}` and `{origin}`.
Mentor and Creator append authorized session context to their SOUL. The
current Creator workspace goes in a separate user message. Restarting a
worker does not delete conversations, which belong to the backend.

## Home chat introductions

Home uses the selected role’s preferred worker for each organization. Set
`server.chat_intro` in that worker’s `agent.json` and restart the worker.
The title (80 characters) and description (240) are required together. Add up
to four optional starter messages (120 characters each). For example,

```json
{
  "title": "What would you like to make?",
  "description": "Bring an idea or a dataset and draft something you can edit.",
  "starters": ["Turn my results into a post"]
}
```

These strings are public plain text. The worker’s `GET /chat-intro` exposes
only the role and introduction. The backend caches it per worker for a minute.
Home falls back to the role’s directory entry if the introduction is missing.
Picking a starter fills the composer for editing before sending.

## Conversation workspaces

A delegated agent can choose the native view that opens when a host tool
succeeds. Set `server.conversation_workspace` in the agent's `agent.json`.
The same configuration is available from Python when creating the server.

```python
from ouro_agents import AssetDraft, FileDraft, Workspace
from ouro_agents.delegated.server import create_app

workspace = Workspace(tools={
    "create_quest": AssetDraft(),
    "create_file": FileDraft(view="edit"),
})
app = create_app("creator", soul, workspace=workspace)
```

`workspace.model_dump(mode="json")` produces the value for
`server.conversation_workspace`. The checked-in Creator configuration opens
both views in preview mode. Mentor uses this configuration.

```json
{
  "version": 1,
  "tools": {
    "propose_document": { "component": "document", "view": "preview" }
  }
}
```

| Role and tool | Python view | Opening modes | User action |
| --- | --- | --- | --- |
| Creator `create_post`, `create_quest` and their update and item tools | `AssetDraft` | `preview`, `edit` | Review a post or quest before publishing |
| Creator `create_file`, `update_file` | `FileDraft` | `preview`, `edit` | Edit, download, or save a private file |
| Mentor `propose_document` | `DocumentDraft` | `preview`, `compact` | Put a version in the agent editor, then review and save |

The worker sends the view alongside the requested tool definition. The
gateway checks the component against the session's allowed tools and sends
only host-owned definitions to the model. On success it sends the view with
the tool result and records it in `json.workspace` on the same conversation
message. The message ID identifies the revision. Partial streams are previews
only. Old conversations and workers without view settings use the built-in
defaults. Changing a setting affects future revisions.

Version 1 supports the registered delegated tools above. A new native component
requires a host registration, a validated data shape and a client renderer.
Workspace settings cannot grant tools, execute callbacks, or bypass the
user's review. `agent.workspace` still names the directory on disk.

## Creator's draft tools

Creator drafts with ouro-mcp's own tools and parameter names: `create_post`,
`update_post`, `create_quest`, `update_quest`, `create_quest_items`,
`update_quest_item`, `delete_quest_item`, `create_file` and `update_file`. They
are session tools, so the backend intercepts every call and nothing is created
on Ouro. It leaves out what the author decides when publishing, such as
visibility, price and rewards. `edits` (part of a text), `independent` and
`save_to_ouro` are the only additions, and the delegated integration test fails
if any other name or parameter differs from ouro-mcp.

The backend applies a call to the draft open in the workspace, including the
author's unsent edits, and records the full revision it makes under
`propose_asset` or `write_file`. Those are storage names. The model never sees
them. An update needs no new read of the selected source.

## Access and request flow

Use independent random secrets per service pair. Substitute SEARCH, MENTOR
or CREATOR for ROLE in these names.

| Setting | Services | Purpose |
| --- | --- | --- |
| `OURO_ROLE_RUN_SECRET` | Backend and matching worker | Authenticates dispatch to `POST /run/delegated` in `X-Ouro-Run-Secret`. |
| `OURO_ROLE_AGENT_URL` | Backend | Trusted worker origin. |
| `OURO_MCP_DELEGATION_SECRET` | Backend and hosted MCP | Authenticates grant creation and revocation. Keep this off workers. |
| `OURO_DELEGATED_MCP_URL` | Backend | Same endpoint as the workers' `OURO_MCP_URL`, ending in `/mcp`. Defaults to the existing Search MCP URL. |
| `OURO_BASE_URL` | Workers | Backend origin for delegated model and tool requests. |

The backend authenticates the user, checks quota and loads conversation
history. For Search and Creator it registers permitted reads with hosted MCP.
The worker gets opaque, turn-specific model and optional read credentials.
User sessions and provider keys stay off the worker. MCP checks the grant
on each request and runs reads with the caller's permissions. Team and
organization are search defaults. Explicit wider queries are subject to
the same account access checks. Mentor receives no MCP grant.

The backend pins the model, approved tool schemas and usage context. It
streams text directly to the conversation while Python awaits each completion.
The backend pairs direct MCP observations with provider tool IDs on the next
request and marks them `reported_by_agent: true`. An interrupted batch can
lack these rows. Never treat such observations as evidence of a write.

All roles use the same backend stream for live drafts. Creator can
preview new posts, quests and files once its source read requirement is
met. Mentor can preview `propose_document`. The conversation receives
transient `assistant-draft` events keyed by turn and model round. An offset
of zero replaces the preview. Otherwise append only at the expected UTF-16
offset, waiting for the next snapshot on a mismatch. Clear on `done` or
disconnect. Only a successful tool receipt supplies a usable draft.
Partial HTML runs without scripts or interaction. Mentor drafts still
require explicit application to the editor.

A session tool uses `POST /delegated/v1/tools/call` to redeem a pending call
ID once. The backend executes the original provider arguments and records
the result itself. Mentor's proposal still requires manual Save. Creator
requires a successful read of the selected source in an earlier step before
writing. Existing workspace, private save and wallet rules apply. A grant
does not authorize publication, arbitrary code execution or payments.

The backend closes grants on exit. If MCP revocation fails, the grant
expires within three minutes or sooner if the original token expires.
Grants live in process memory. Use one backend process and one hosted MCP
process until they support shared state. Workers accept four turns at once,
wait up to five seconds for a slot and limit each run to three minutes.
Keep request bodies and headers out of proxy logs and traces.

## Verification

Run these from the backend checkout. The first test uses ephemeral servers,
synthetic data and a simulated provider. The second requires the running
services and the local test account in `.env.test`. It checks dispatch
authentication, performs one scoped read and revokes access. Neither test
uses a paid model or publishes anything.

```sh
TEST_DELEGATED_ASSISTANTS=1 node_modules/.bin/vitest run tests/integration/delegated-assistants.test.ts
TEST_LOCAL_ASSISTANTS=1 node_modules/.bin/vitest run tests/integration/local-assistants.test.ts
```

## Optional real-model benchmark

Run from the backend checkout with an OpenRouter key in its local `.env`.
These commands spend real provider credits. They are skipped during normal
test runs. They never charge an Ouro wallet. Synthetic conversations, a
fixed two-post catalog and in-memory storage keep user data off the wire.

```sh
LIVE_ASSISTANT_BENCHMARK=1 node_modules/.bin/vitest run tests/integration/assistant-benchmark.test.ts
```

Each of the sixteen tasks runs twice. To run a subset, select names from
`BENCH_TASKS=verify,compare,skill,review,csv,post,html,soul,vague-quest,vague-post,vague-tool,named-quest,answered-quest,edit-item,edit-add,edit-html`.
The `vague-` tasks fail if Creator calls a tool instead of asking what the
author means. The `edit-` tasks fail if anything but the requested change differs. The benchmark stops starting
new requests once reported usage reaches $1.50 per invocation or a call
lacks cost data. An in-flight completion can exceed that threshold.

Read the resulting `scripts/out/assistants/benchmark-*.jsonl` in the backend.
Each record includes the exact prompt, observed model, per-call USD and token
usage, tool results and final text. Times are milliseconds from turn start.
`firstActivity` is the first emitted tool or text event after the thinking
indicator. `firstText` includes commentary. `firstAnswer` is the first text
in the final response. `firstPreview` records the first server emission of
draft content and `previewUpdates` counts content frames. `draft` is the
first successful draft tool receipt.
`total` includes turn cleanup. Timing excludes browser rendering, database
writes and live catalog latency. Inspect the answers and artifacts separately
from the turn completion flag.

## Calling Search directly in Python

```python
from ouro_agents.cancellation import RunCancellationToken
from ouro_agents.delegated import SearchContext, TurnHost, run_search

def search(host: TurnHost, token: RunCancellationToken, history, tools) -> str:
    context = SearchContext(history=history, tools=tools)
    return run_search(context, host, token)
```

Create a host and cancellation token for each authenticated turn. Take the
latest 20 message rows before filtering out notices and commentary. Pass the
remaining user and assistant messages in chronological order, ending with
the triggering question. Supply each approved tool's `name`, `description`
and JSON Schema `parameters`. Optional `username`, `org`, `team`, `origin`
and `mcp_instructions` guide the prompt. Keep credentials out of the context. The services behind the host enforce
access and search scope independently on every call.

## Implementing TurnHost

- `complete` selects the authorized model, resolves tool names against the
  host's own schemas, accounts for usage and calls `emit` for each text chunk.
  Return a `Completion` with any native calls and provider reasoning details.
  Keep the provider transcript private to this turn. The eighth model request
  allows only an answer.
- `delta` receives streamed text once. `commentary` closes a tool-using
  response before tool calls start, even when the text is empty. The host
  owns persistence and finalization.
- `call_tool` may run on up to four threads at once. Validate the name and
  arguments, apply the user's scope and enforce the 60-second MCP timeout.
  Results stay in memory and are capped at 50,000 characters plus a truncation
  marker. Return ordinary tool errors as safe text. Raise for transport failure.
- On cancellation, cancel the token and interrupt outstanding I/O. The runner
  raises `RunCancelled` on cancellation and `TurnFailed` on terminal failure.
  Avoid logging request bodies, validation inputs or underlying exceptions.

Run `python -m pytest tests/test_delegated_search.py` for examples with a
deterministic host, parallel tool calls, worker reuse and cancellation.

## Direct chats and organization workers

Creator, Mentor and Search also answer ordinary private DMs to their configured
profiles. These stay in Chats. Mentor provides guidance in chat with no agent
selected and no private document tools. Open Mentor from the controlled
agent's editor for a document review. Creator's workspace opens on the same
DM. See the [backend routing guide](../../backend/docs/assistant-routing.md)
for organization-specific workers and [result workspaces](result-workspaces.md)
for independent external agents.
