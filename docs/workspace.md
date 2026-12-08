# Workspace layout

The workspace is the agent's home directory on disk. In a standalone agent
repository (`ouro-agents init`, or our own agents), `agent.workspace` is `.`
— the git repo *is* the workspace. Durable identity, skills, coils, service
code, and curated `MEMORY.md` are tracked; harness-owned databases live in
`agent.data_dir` (typically `~/ouro-data/<name>`) so `git status` stays
meaningful.

`agent.workspace` in `agent.json` (default `./workspace` for legacy layouts)
sets the root.

## Layout

```
workspace/
├── SOUL.md                      # identity, values, operating rules (required)
├── NOTES.md                     # optional ambient notes
├── MEMORY.md                    # shared cross-team memory (curated)
├── HEARTBEAT.md                 # heartbeat checklist (optional)
├── protected/                   # harness-owned; RO in Docker sandbox
│   ├── runs.db                  # SQLite run log (every run + full step trace)
│   ├── data/
│   │   ├── platform_context.json    # cached profile/orgs/teams from Ouro
│   │   ├── scheduled_tasks.json     # persisted ScheduledTask list
│   │   ├── dream_status.json         # last completed dream and health
│   │   ├── friction.jsonl            # reflected process-friction queue
│   │   ├── dreams/                   # dream journal reports
│   │   ├── dream_proposals/          # identity changes awaiting review
│   │   ├── dream_runs/               # machine-readable dream audits
│   │   ├── dream_snapshots/          # fallback snapshots when Git is unavailable
│   │   └── .log_prefix_v1           # migration marker (DAILY→LOG rename)
│   └── memory/                  # mem0 + Chroma store (do not edit)
├── conversations/{id}.jsonl     # per-conversation user/assistant turns
├── debug-runs/                  # ouro-agents run --debug-md output
├── skills/                      # workspace skill overrides
├── subagents/                   # custom SubAgentProfile files (json/yaml)
├── projects/<slug>/             # agent-authored artifacts, one dir per effort
├── drafts/                      # agent-authored drafts (emails, posts)
├── scratch/                     # disposable intermediates / cross-run state
├── shared/
│   ├── memory/MEMORY.md         # unscoped agent memory (no team context)
│   ├── logs/<period>.md         # root period logs (daily/weekly/biweekly)
│   └── users/<user_id>.md       # user-model files
└── teams/<slug>/
    ├── MEMORY.md                # team-scoped working memory
    ├── logs/<period>.md         # team period logs
    ├── planning.json            # planning cursor (last planned at, pending drafts)
    └── state.json               # doc-name → Ouro post UUID registry
```

Legacy workspaces may still have top-level `data/`, `memory/`, or `runs.db`
until startup migration moves them under `protected/`. Legacy `shared/daily/`
or `teams/<id>/daily/` dirs are migrated to `logs/` separately. The doc store
reads both during the transition.

## Agent-authored files

Agents are instructed (via the `WORKSPACE FILE ORGANIZATION` prompt section
and the `filesystem` skill) to never write new files at the workspace root,
and never under `protected/` (framework-only). Their own artifacts go
under `projects/<slug>/` (one directory per ongoing effort), `drafts/`
(outgoing drafts), `scratch/` (disposable), or optionally `cifs/`. The root is
reserved for framework files and directories listed above.

The Docker `run_python` worker and local workspace helpers **enforce** these
write rules: forbidden paths raise `PermissionError` with a corrective
message. In Docker mode, `protected/` is also bind-mounted read-only so
shell and any Python bypass hit `EROFS`. Prefer fixing the path over
bypassing via shell.

## SOUL.md (required)

A short markdown description of the agent's identity, values, and
operating rules. The full body is inlined into every system prompt, so
keep it tight — a few hundred words is plenty.

The example in this repo (`workspace/SOUL.md`) covers the structure that
seems to work well: Identity → Core Values → Operating Rules → Writing
Style → Standing Orders.

### Managing the soul and heartbeat from Ouro

Once the agent has an owner on Ouro (`ouro-agents claim`), its owner and
controllers can keep `SOUL.md` and `HEARTBEAT.md` on Ouro instead, on the
agent's page under Instructions. Each is a post only they can edit.

When it starts and before every heartbeat the agent reports its own two
files and asks for the managed ones. A managed document replaces the local
file for as long as it stays managed; the local file is left as it is, and
the agent goes back to it when its controllers stop managing the document. The
last answer is cached in `protected/instructions/`, so the agent keeps a
managed document across restarts while Ouro is unreachable. A managed
heartbeat takes priority over a `HEARTBEAT` doc in the team doc store.

### Skills kept on Ouro

Skills work the same way as the soul and the heartbeat. The agent reports its
own skill files (built-in and `skills/*.md`) and pulls the ones its controllers
keep on Ouro into `protected/instructions/skills/`, where they win over a
local or built-in skill of the same name. A controller can also write a skill the
agent has no file for. Ouro holds a skill's description and body; `load`,
`requires` and `extends` stay with the agent's own file of that name. Removing
a skill on Ouro puts the local one back, or drops the skill if there is none.

The agent checks in every five minutes as well as at startup and before each
heartbeat, so a change on Ouro reaches it within a few minutes. Skill files are
re-sent only when they change.

### What the agent reports to Ouro

An operated agent also tells its owner and controllers how it is set up, so they
can see it on the agent's page: the heartbeat schedule and when it next runs
(the next tick inside the active hours), planning and dream cadence, scheduled
task names and next runs, model ids, skill names and descriptions, and the
names of its tool servers. It reports at startup, before and after every
heartbeat, after a dream, and every five minutes in between
(`POST /agents/status`, see `ouro_agents/status_report.py`).

Ouro only shows the report and never acts on it. No prompts, env values, keys
or file contents are sent, and an agent nobody operates reports nothing.

### Settings the controllers choose on Ouro

Each report is answered with the settings the agent's owner and controllers keep
for it on Ouro, which the agent applies on top of its local config from the
next run on (`ouro_agents/managed_settings.py`). They can do three things:

- run a model tier (`strong`, `mid`, `light`) on a different model id
- turn off skills the agent already has
- turn off tool servers the agent already has (never `ouro`)

They can't add a tool server, a command, an env var or a skill: those stay in
`config.json` and the workspace. The agent checks what Ouro sends and drops
anything else. The last answer is cached in `protected/settings.json`, so it
survives a restart while Ouro is unreachable, and removing a setting on Ouro
puts the local config back. A changed model is paid for with the agent's own
provider key.

### Controllers and trusted people named on Ouro

The same answer carries who holds a role on the agent: `controllers` (the
owner, or the owning organization's admins, plus the people the owner made
controllers) and `trusted`. The agent adds those user ids to the
`security.controllers` and `security.trusted` it resolved from its own config
(`OuroAgent.apply_ouro_roles`), so someone who manages the agent on Ouro is
also someone the agent takes instructions from. Ouro's list only adds: it
can't remove a name the config has. A role taken away on Ouro is gone at the
next check-in, and when the agent is released every role from Ouro goes with
it. The last answer is cached in `protected/roles.json`.

A controller gets every capability, shell and Python included, so the owner
on Ouro is deciding who can run commands on this machine. Set
`security.ouro_roles` to `false` to keep the agent to its config alone.

## NOTES.md (optional)

Free-form ambient notes the agent reads each run. Useful for ongoing
project context that doesn't belong in `MEMORY.md`. The agent can also
maintain a per-team `NOTES:<agent>` doc through the doc store.

## MEMORY.md and team memory

`MEMORY.md` at the root is the agent's curated memory shared across all
teams. Per-team memory lives at `teams/<slug>/MEMORY.md` and is
mirrored to Ouro as a post (`MEMORY:<agent>:<team_slug>`) whenever the
team is writable by agents.

The agent maintains both files itself:

- The `reflector` subagent appends curated facts after runs.
- Dream runs refinement and a compaction baseline, then can use its tools for
  further evidence-backed memory maintenance or improvements.

Hand-editing is fine, but expect edits to be reorganized over time as
the agent rewrites for clarity. See [Dream mode](./dream.md).

## Period logs

Each run that produces a worth-remembering reflection appends an entry to
the **current period's** log. The period window follows `memory.rhythm`
(`daily`, `weekly`, or `biweekly`):

| Rhythm | Example period key | Local path (team-scoped) |
|--------|------------------|--------------------------|
| daily | `2026-06-02` | `teams/<slug>/logs/2026-06-02.md` |
| weekly | `2026-W23` | `teams/<slug>/logs/2026-W23.md` |
| biweekly | `2026-06-01-2w` | `teams/<slug>/logs/2026-06-01-2w.md` |

Logical doc keys use the `LOG:` prefix (e.g. `LOG:<agent>:<team_slug>:<period>`).
Root-scoped logs live under `shared/logs/` when no team context is set.

Entries are short bullet-style summaries with timestamps. Paired with the
run log (`runs.db`) they make a complete chronological record. See
[Run logging](./run-logging.md) for the run-log schema.

## Conversations

Each conversation has an append-only transcript at
`conversations/{conversation_id}.jsonl` — user/assistant turns with
optional `tool_summary` payloads. Chat mode prefers live platform
history when available and falls back to this file.

## Teams

Each team the agent operates in has a directory under `teams/<slug>/`
(UUID remains the stable identity in `state.json`; slug renames move the dir).
Notable files:

- `state.json` — registry maintained by `OuroDocStore` mapping document
  names to Ouro post UUIDs (and ownership flags). Persistence keeps doc
  identity stable across restarts.
- `planning.json` — the planning cursor: when the team last planned,
  the last plan quest, and drafts awaiting auto-approval. Plans
  themselves live on the platform as quests. See [Planning](./planning.md).

Slug + name metadata for each team gets cached in `state.json` so the
doc store can format friendly post titles.

## Scheduled tasks

`protected/data/scheduled_tasks.json` is a list of `ScheduledTask` entries (see
[Scheduler](./scheduler.md)). The file is rewritten atomically (tmp +
rename) on every change so a crash mid-write can't corrupt it.

## Memory store

`protected/memory/` holds mem0's working files and a Chroma database. Treat it as
opaque — never hand-edit. To reset memory, stop the agent, remove the
directory, and restart.

## Skills and subagents

`skills/*.md` overrides any built-in skill of the same name; new files
become available to all agent runs in this workspace.

`subagents/*.{json,yaml}` defines custom subagent profiles, overriding
built-ins of the same name (see [Subagents](./subagents.md)).

## Workspace sync

When `OuroDocStore` is active, `_sync_workspace_docs` runs on every MCP
connect (startup + heartbeat). It does a bidirectional sync between
local team docs and Ouro posts:

- Pushes locally-modified docs to Ouro.
- Pulls remote-only edits back into local files.

Conflicts use the most recent `last_updated` timestamp in frontmatter as
the tiebreaker. Any errors are logged to the run output but don't block
the agent.

## Debug runs

`ouro-agents run --debug-md` writes a self-contained markdown trace of a
run under `debug-runs/`. Each file contains the full system prompt, the
effective task, and every step of the agent
loop. Useful for diffing prompts across config changes.
