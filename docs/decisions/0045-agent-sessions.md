# ADR 0045: Agent sessions — a work log, undo, questions for people, commits on tasks

**Status:** accepted
**Date:** 2026-12-18
**Builds on:** ADR 0044 (MCP 2.0), ADR 0011 (activity log)

## Context

After MCP 2.0 most changes in Acta are made by the team's AI clients,
and the log can tell them apart (`ActivityLog.via = mcp`). What it
cannot do is answer the questions a person has after an agent worked:

- *What was it trying to do?* The log has forty field changes and no
  intent. Comments were used as a work log, which buried the
  conversation between people under agent chatter.
- *How do I take it back?* A wrong bulk move or a misread spec meant
  undoing each change by hand.
- *Where do I answer it?* An agent that needed a decision either guessed
  or stopped in a chat only its owner could see.
- *Which code is this?* The team rebases straight onto `dev` and rarely
  opens pull requests, so a task did not know its commits and its status
  lagged behind the code.

Constraints: Acta stays internal; clients are Claude Code, Claude
Desktop and sometimes Cursor, so everything must work through MCP with
no client-side code; a server-side model is optional (ADR 0044 §9).

## Decision

### 1. Every agent change belongs to a session

`agents.AgentSession` groups the activity rows one agent wrote for one
piece of work. `ActivityLog.agent_session` is filled the same way as
`via` and `client`: a field default that reads the request context, so
every writer is covered without a new argument.

Sessions are **implicit first**. The first activity row an MCP call
writes opens one, keyed by user, token and *connection*; the next calls
on the same connection join it until it has been idle for
`ACTA_AGENT_SESSION_IDLE_MINUTES` (default 120), when a scheduled job
(every 15 minutes) closes it. The connection is the HTTP
`Mcp-Session-Id` header, which the server now issues on `initialize`
and clients echo; stdio uses one id per process. Two agents on the same
token therefore get two sessions. The transport stays stateless: an
unknown id is never refused, it just starts a new group.

### 2. The agent says what the work is: `acta_session`

A thirteenth tool, one call per moment of the work:

| action | does |
|---|---|
| `start` | names the session, ties it to a task, sets a plan (adopts the implicit session if one is running) |
| `log` | adds an entry: `step`, `note`, `test` (with `ok`), `commit` / `pr` (with `url`), `result`, `error`; may resend the plan with ticks |
| `finish` | `done` / `failed` / `cancelled` with a summary for the reviewer |
| `ask` | a question with options for a person (see §4) |
| `check` | the session's log, plan, questions and answers |
| `answer` | records an answer the person gave in chat |

The log lives in `AgentSessionEntry`, not in comments. The task page
shows a compact *Agent work* panel (sessions, plan, last entries, linked
commits); the full log, every change grouped by task, and the undo
button are on the session page; all sessions are on the new **Agents**
page. `acta_get` on a task returns its recent sessions and code links,
so the next agent sees what was tried. Server instructions and the
`start-task` / `finish-task` prompts open and close the log.

### 3. Undo a whole session

The session page previews and applies the inverse of every change the
session made, in one transaction:

- tasks it created are archived (not deleted);
- a changed field is restored only if its current value is still the
  one the session left — if a person changed it since, the field is
  skipped and listed as a conflict;
- labels are netted out; links are removed or re-added; archived state
  is flipped back;
- comments it posted are deleted, comments it edited get their previous
  body back, comments it deleted are re-posted (the MCP write paths now
  store `old_body`, and the deleted body, in the event payload);
- description changes made through MCP store the old text so they can be
  restored; anything else (moves between projects, epics converted,
  milestones and projects themselves) is listed as "not undone".

The revert is an ordinary write by the person who pressed the button,
so it appears in the log with them as the actor (ADR 0011). Allowed for
the session's owner and workspace admins; a session is reverted once.

### 4. Questions for people travel through their AI client

People on these teams work in their AI client, not in Acta, so a
question is not pushed to the inbox or Telegram, and Acta's pages have
no answer buttons. An agent asks the person it is talking to in the
chat. When someone else must decide (a colleague, or the owner while the
agent runs unattended), `acta_session ask` records an `AgentDecision`
for that person (`to`, default the agent's owner) and a question entry
in the log. The next time the person's own assistant calls
`acta_context` (the first call of every chat), the answer carries
`questions_for_you`; the server instructions tell it to show them and
to record the answer with `acta_session answer` (or `withdraw`). The
answer goes on the decision and in the asking session's log, where the
agent reads it with `check`. The session page and the task show the
question and its answer read-only. The asking agent is told to go on
with other work or end its turn rather than wait.

### 5. Commits and pull requests move tasks (`apps/github`)

A signed webhook (`/integrations/github/webhook/`, HMAC with
`ACTA_GITHUB_WEBHOOK_SECRET`; 404 while unset) takes `push` and
`pull_request` events. Commits come first because that is how the team
works:

- a task key in a commit message or branch name links the commit to the
  task (`CodeLink`, event `task.code_linked`) and moves a task that has
  not started to In progress;
- `fixes` / `closes` / `resolves KEY` moves it to Done once the commit
  reaches an integration branch (`ACTA_GITHUB_DONE_BRANCHES`, default
  `main,master,dev`, plus the repository's default branch);
- a rebased commit is recognised by its subject, so it updates the link
  instead of adding a second one;
- pull requests: draft → In progress, open → In review, merged → Done.

Status only moves forward and respects the project's transition rules;
the rows are written with `via = github` and no actor. Keys are resolved
per workspace; `?workspace=<slug>` on the URL pins one when two
workspaces share a prefix. Agents link code from the work log with
`kind: commit|pr` and a GitHub URL.

### 6. A Claude Code plugin in this repository

`.claude-plugin/marketplace.json` and `plugins/acta/` make the repository
a plugin marketplace: the Acta MCP server (address and token asked at
install, the token kept in the keychain), the task loop as a skill, and
a SessionStart hook that recognises a task key in the branch name. It is
installed with `/plugin marketplace add voxquietam/acta`. Claude Desktop
and Cursor get the same loop from the server instructions and prompts.

### 7. The server model stays unused

Nothing in this phase calls a chat model. The agent writes its own plan
and summary, which is better than any summary the server could make from
the log. A later, optional use is a one-line summary for implicit
sessions that ended without one, behind a setting.

## Alternatives considered

- **Explicit sessions only.** Rejected: an agent that forgets
  `start` would leave changes nobody can undo as a group. Implicit
  sessions make undo work for every client, and `start` only adds intent.
- **Work log as comments.** Rejected: it mixed agent chatter into the
  discussion between people and could not be filtered or undone.
- **Undo by replaying stored snapshots of whole tasks.** Rejected: it
  would overwrite what people changed after the agent. Inverting the
  session's own events with a conflict check keeps their work.
- **Questions in the inbox and Telegram, answered with buttons in
  Acta.** Built first and dropped before release at the owner's call:
  people work in their AI client, so a push to Telegram or a card in Acta
  is noise in a place they do not look.
- **A GitHub App.** Not needed for an internal tool: a repository
  webhook with a shared secret is enough and needs no OAuth.

## Consequences

- Migrations `agents.0001`, `github.0001` and `activity.0008` (nullable
  foreign key).
- `setup_scheduled_jobs` adds *close idle agent sessions*.
- Operators set `ACTA_GITHUB_WEBHOOK_SECRET` and add the webhook in
  GitHub to turn on §5; without it the endpoint answers 404.
- Activity rows written before this have no session and cannot be undone
  as a group.
