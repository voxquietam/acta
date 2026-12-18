# ADR 0045: Agent sessions — a work log, undo, questions for people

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
- *Which code is this?* A task did not know its commits, and the team
  does not want task keys in git to find them.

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

### 5. Commits are linked from the work log, never from git

Task keys stay out of git: no keys in commit messages, branch names or
code, because the tracker may change one day and the history must not
depend on it. The link lives only in Acta. After a commit the agent logs
it (`acta_session log`, `kind: commit`, the hash and subject as text, the
GitHub URL when there is one); the plugin's PostToolUse hook reminds it
after every `git commit`. The task's *Agent work* panel lists the
commits and pull requests logged in its sessions, and `acta_get` returns
them as `code`, so the next agent sees which code belongs to the task.
Status is never moved by code events; the agent changes it only when
the person says so.

### 6. A Claude Code plugin in this repository

`.claude-plugin/marketplace.json` and `plugins/acta/` make the repository
a plugin marketplace: the Acta MCP server (address and token asked at
install, the token kept in the keychain), the task loop as a skill, a
SessionStart hook that tells Claude when agents' questions wait on the
user, and a PostToolUse hook that has it log each commit (§5). It is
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
- **A GitHub webhook that reads task keys in commits** (`fixes KEY`
  closes the task, any mention moves it to In progress). Built first and
  removed before release at the owner's call: it needs keys in commit
  messages, which ties the git history to this tracker, and it turned
  Acta into a ticket workflow that moves on its own.

## Consequences

- Migrations `agents.0001` and `activity.0008` (nullable foreign key).
- `setup_scheduled_jobs` adds *close idle agent sessions*.
- Commits made by hand, outside an agent session, are not linked to any
  task.
- Activity rows written before this have no session and cannot be undone
  as a group.
