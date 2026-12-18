# ADR 0046: MCP phase 3 — specs, proposals, pulse, briefs, MCP Apps

**Status:** accepted
**Date:** 2026-12-18
**Builds on:** ADR 0044 (MCP 2.0), ADR 0045 (agent sessions)

## Context

After phases 1 and 2 the team's AI clients do most of the writing in
Acta, and each change is logged, grouped in a session and can be undone.
Four gaps were left:

- *What should the next agent do?* A task's description is prose. An
  agent that picks a task up has no list of steps it can tick and no
  test for "done", so it guesses where to stop.
- *Can an agent suggest rather than act?* Every write went through at
  once. Triage, re-planning and decomposing a spec are changes a person
  wants to see as one batch and approve, partly or fully, before they
  land.
- *What happened, and what is about to go wrong?* The digest counted
  events; nobody was told that a milestone's forecast had slipped past
  its date until someone opened the milestone page.
- *Can the AI client show it?* Claude Desktop renders MCP Apps views, but
  every Acta answer was JSON text.

Constraints are those of ADR 0045: people work in their AI client, not
in Acta's UI or Telegram; no task keys in git; ACTA is internal; a
server-side model is optional, so all language work is done by the
user's own model through prompts. Calls → tasks was deferred by the
owner and is not part of this phase.

## Decision

### 1. The old tool names are gone

The 43 names of the first catalogue (`acta_ping`, `acta_task_create`,
`acta_tasks_list`, ...) were unlisted in phase 1 and are removed now:
`tools/call` answers "Unknown tool". The handlers stay in
`apps/mcp/tools/read.py` and `write.py` as the functions the catalogue
delegates to.

### 2. A task carries its spec

`Task.plan` and `Task.done_criteria` are checklists (`[{text, done}]`,
at most 50 items of 300 characters; plain strings are accepted and
normalised). `Project.definition_of_done` is Markdown that applies to
every task of the project. `acta_task_save` sets them like any field;
the change is logged as a `task.updated` diff and undone like one.

`acta_get` on a task returns `spec`: the two checklists with progress,
the project's definition of done, and `readiness` — what an agent would
need before it starts (a description, done criteria, a size, a size
small enough to finish, no open blocker). A subtask of an epic also
gets `epic_context`: the epic's goal and criteria, the decisions people
answered on its tasks, the siblings already done with their agents'
summaries. The server instructions and the `start-task` / `finish-task`
prompts tell agents to follow the plan, tick it as they go, and check
every criterion before they finish.

### 3. Proposals: agents suggest, people apply

`agents.AgentProposal` holds a batch of task changes, each item shaped
like an `acta_task_save` call (no `slug` creates a task, a `slug`
changes one), with the before/after of every field at the time it was
proposed. An item may refer to a task an earlier item creates as
`$0`, `$1`, ... (that is how a whole epic with its subtasks is one
proposal). `acta_proposal` creates, lists, shows, applies, rejects or
withdraws one.

Applying runs all picked items in one transaction under the reviewer's
own name, through the same code as `acta_task_save`, so the log, SSE and
undo see ordinary changes. Items not picked are rejected. Before
applying, every field is compared with what the proposal saw; if
someone changed it since, nothing is applied and the conflicts come
back, and the reviewer applies again with `force` or leaves those items
out.

Proposals addressed to someone else reach them the same way questions
do: `acta_context` returns `proposals_for_you`, and their assistant shows
the diff. The task's *Agent work* panel lists open proposals read-only.
Nothing is sent and nothing in Acta's UI applies them.

### 4. Pulse, early warnings and briefs, all without a model

- `acta_activity pulse=true period=day|week` is the team digest: what
  moved, what is stuck (stalled, blocked, overdue), milestones at risk,
  what each agent session did, and what waits on people. Monday's daily
  pulse covers the weekend.
- `apps.milestones.services.forecast_warning` flags an open milestone
  whose Monte Carlo forecast passes its target date (or that is
  overdue, has no throughput, or has less than a 50% chance).
  `acta_context` and the pulse carry `milestone_warnings`; there is no
  push.
- `acta_get view=brief` on a milestone: what is left, blockers, the
  forecast from real throughput, the risk and the largest open tasks a
  trade-off could move. `view=release_notes`: its finished tasks grouped
  by epic with their agents' summaries. `view=review` on an epic: progress
  against its done criteria and a gap finder that looks for tests,
  migrations, docs and deploy work the goal names but no task covers.

The `pulse`, `milestone`, `release-notes` and `epic-review` prompts turn
those numbers into prose in the user's own client; `plan-from-spec`
and `triage` end in a proposal instead of direct writes. Every
computation is plain Python on the database. Server-side models stay
unused.

### 5. MCP Apps views

`acta_get`, `acta_search`, `acta_focus` and `acta_proposal` link to an
HTML view through `_meta.ui.resourceUri` (and the older
`ui/resourceUri`). The views (`apps/mcp/ui`: a task card, a result
table, the focus list, the proposal review with checkboxes and *Apply
selected*) are served by `resources/list` and `resources/read` with the
`text/html;profile=mcp-app` MIME type, on both transports. They are
plain HTML with the shared CSS and a hand-written postMessage bridge
inlined at read time: no SDK, no build step, nothing loaded from the
network, so the default CSP fits. A view changes data only by calling
Acta's tools through the host, so its writes are logged like the
model's.

Tool results stay JSON text with no `structuredContent`; the view parses
the text. Sending both would double the tokens of every call, and hosts
without MCP Apps keep working unchanged. The stateless HTTP transport
cannot see a client's capabilities on later calls, so the `_meta` link is
always sent; hosts that do not support it ignore it.

## Consequences

- Migrations `tasks.0019`, `projects.0009`, `agents.0002`. No new
  settings or scheduled jobs.
- The listed catalogue grew from about 12.7k to about 17k characters
  (one tool and the view links); the size test's budget moved to 17,500.
- A model that ignores the instructions can still write directly; the
  proposal path is a convention the prompts and instructions enforce,
  not a permission.
- The views are tested for shape and smoke-rendered in a browser here;
  how each host sizes and themes them is up to the host.
