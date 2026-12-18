# Acta MCP server

Acta ships a [Model Context Protocol](https://modelcontextprotocol.io/)
server so AI clients (Claude Desktop, Cursor, Cline, any MCP-aware
tool) can read **and** write everything the authenticated Acta user
can do in the web UI — find, create and change tasks, post comments,
manage milestones, projects and labels — and ask what Acta concludes
from it: what to do next, how a project is doing, what changed this
week. It also hands the client its working rules and a few ready-made
workflows (stand-up, start a task, plan from a spec).

There are two transports — pick the one that matches your situation.

| Transport | When to use | Setup |
|-----------|-------------|-------|
| **HTTP** (recommended, multi-user) | Anyone with a deployed Acta. Point the client at the URL — no SSH, no Docker on the client side. | [Claude Code](#quick-setup--claude-code-http) · [Claude Desktop](#quick-setup--claude-desktop-custom-connector) |
| **stdio** (local-admin only) | Hacking on Acta from the same laptop the dev server runs on. Client launches `manage.py mcp_serve` as a subprocess. | [Quick setup — stdio](#quick-setup--stdio-local-dev) |

**The two Claude clients authenticate differently, and mixing them up is
the single most common setup failure.** Claude Code takes a URL and an
`Authorization: Token <secret>` header you paste yourself. Claude Desktop
takes only a URL, as a **Custom Connector**, and works the rest out over
OAuth — you approve a consent screen in the browser and never see a
token. Same server, same tools, two ways in.

There is also a third, older path for Desktop: the `mcp-remote` bridge,
which needs Node.js installed. It still works and is documented below,
but the Custom Connector supersedes it — reach for the bridge only if
your Desktop build predates connector support.

Every tool call **re-authenticates** the token, so revoking a token in
`/accounts/settings/` takes effect on the very next call — no caching,
no session state to flush.


## Quick setup — Claude Code (plugin)

The shortest path. The repository is also a Claude Code plugin
marketplace (`plugins/acta/`, ADR 0045): the plugin adds the MCP server,
the task loop as a skill, and a hook that recognises a task key in the
branch name.

```
/plugin marketplace add voxquietam/acta
/plugin install acta@acta
```

Claude Code asks for the Acta address and an API token (step 1 below)
and keeps the token in the system keychain. See
[`plugins/acta/README.md`](../plugins/acta/README.md) for turning it on
for a whole repository. The manual setup below is for a second Acta
instance, or when you do not want the plugin.


## Quick setup — Claude Code (HTTP)

The manual path: no Node.js, no bridge, no hand-edited JSON.

1. **Generate an API token.**
   Open `/accounts/settings/` in the web UI, scroll to **API tokens**,
   give it a name (e.g. `Claude Code`), click **Generate**. Copy the
   secret *now* — it's shown exactly once.

2. **Register the server.**

   ```bash
   claude mcp add --transport http --scope user acta https://actaspace.com/mcp/ --header "Authorization: Token <paste-from-settings>"
   ```

   `--scope user` makes it available in every project; the default
   (`local`) binds it to the current directory only. The header takes a
   normal space after the colon here — the CLI passes the argument
   through whole.

   Replace `https://actaspace.com` with whatever public hostname your
   Acta instance is reachable at. The trailing slash on `/mcp/` is
   important — Django will 301 without it, and some clients drop POST
   bodies across a redirect.

3. **Check it registered.**

   ```bash
   claude mcp list
   ```

   Inside a session, `/mcp` shows the live connection state.

4. **Try it.**
   In any chat: *"what acta workspaces do I have?"*, *"summarise what
   changed in AUDIT last week"*, *"create a task in ACTA called 'wire
   up sentry' assigned to me"*.

To edit it by hand instead, the entry lives in `~/.claude.json`
(`%USERPROFILE%\.claude.json` on Windows):

```json
"acta": {
  "type": "http",
  "url": "https://actaspace.com/mcp/",
  "headers": { "Authorization": "Token <paste-from-settings>" }
}
```

The key is **`type`**, not `transport` — the CLI *flag* is
`--transport`, the config *key* is `type`, and writing `transport` in
the file leaves the server silently unusable.


## Quick setup — Claude Desktop (Custom Connector)

The short path for Desktop: one URL, no Node.js, no config file, no
token to copy.

1. In Claude Desktop open **Settings → Connectors → Add custom
   connector**.
2. Paste the MCP endpoint URL — `https://actaspace.com/mcp/` — and
   confirm.
3. A browser window opens on Acta. Sign in if you are not already, then
   read the consent screen: it names the app asking and what it will be
   able to do. Press **Approve**.
4. Desktop closes the window by itself. The Acta tools are available in
   the next conversation.

**What just happened.** Desktop asked the endpoint who guards it, found
the OAuth metadata, registered itself, and sent you to approve the
grant. It then received an access token that lives an hour and renews
itself in the background. You never handle a secret, which is the point:
nothing to paste, nothing to leak, nothing to lose.

**To disconnect**, go to `/accounts/settings/` → **API tokens** and
revoke the entry marked *connected app*. Revocation is immediate — every
tool call re-authenticates — and it also stops the renewal, so the
connector cannot quietly mint itself a replacement.

The grant shows one line per connected app, not one per hour: the secret
rotates in place. Its short prefix therefore changes over time, which is
expected and not a sign that anything broke.

### Connecting more than one Acta account

One Desktop can hold a connector for each of your Acta accounts — useful
when a personal and a work identity live on different addresses. Two
things get in the way, and the second one fails silently.

**Desktop treats the URL as the connector's identity** and refuses a
second one that repeats it. Give the extra connector a URL that differs
as a string: `https://actaspace.com/mcp/?acc=work`. The label is yours to
choose; the server ignores the query and routes on the path alone.

**The consent screen binds the grant to whoever is signed in to your
default browser**, which is where Desktop opens it — not necessarily the
account you have in mind. The screen names the account it is about to
grant for; if that is the wrong one, press **Not you?** to sign out and
come straight back to the same consent screen, where you can sign in as
the other account and approve.

Afterwards, `acta_context` on the new connector reports the user (`you`) it
authenticated as — worth a glance the first time.

### Troubleshooting

**"Could not connect" straight after pasting the URL.** The URL must end
in `/mcp/` and be reachable over HTTPS from your machine. Open it in a
browser: you should get a JSON error saying the endpoint speaks POST
only — that means it is alive.

**The browser window opens but shows the login page every time.** Your
Acta session cookie is blocked or expired. Sign in to Acta normally in
the same browser first, then retry.

**"redirect_uri does not match this client's registration."** Desktop
re-registered against a different origin than the one you pasted — most
often `http://` versus `https://`, or a trailing-slash difference.
Remove the connector and add it again with the exact URL.


## Quick setup — Claude Desktop (legacy, HTTP via mcp-remote)

**Superseded by the Custom Connector above.** Use this only if your
Desktop build has no connector support.

Claude Desktop's config file only knows how to spawn a local process, so
an HTTP server has to be reached through the `mcp-remote` bridge.
**This requires Node.js on the machine** — that is the whole reason
Node enters the picture.

1. **Install Node.js (LTS)** from [nodejs.org](https://nodejs.org/), or
   `choco install nodejs-lts -y` in an elevated PowerShell. Verify in a
   *new* terminal:

   ```bash
   node -v && npx -v
   ```

2. **Generate an API token** — same as above.

3. **Edit the config.** Settings → Developer → Edit Config, or directly:

   - macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
   - Windows: `%APPDATA%\Claude\claude_desktop_config.json`

   ```json
   {
     "mcpServers": {
       "acta": {
         "command": "npx",
         "args": [
           "-y",
           "mcp-remote@latest",
           "https://actaspace.com/mcp/",
           "--transport",
           "http-only",
           "--header",
           "Authorization:${ACTA_TOKEN}"
         ],
         "env": {
           "ACTA_TOKEN": "Token <paste-from-settings>"
         }
       }
     }
   }
   ```

   Three details that each break the connection on their own:

   - `--transport http-only` keeps the bridge from probing for an SSE
     stream. Acta's endpoint answers **POST only**, so a `GET /mcp/`
     probe gets a 405 and some bridge versions stall on it.
   - The header argument has **no space** after the colon
     (`Authorization:${ACTA_TOKEN}`). Desktop splits `args` on spaces,
     so `"Authorization: ${ACTA_TOKEN}"` arrives torn in half. The space
     between `Token` and the secret comes from inside the env var.
   - If you already have other servers, add `"acta"` *inside* the
     existing `mcpServers` object — a second `mcpServers` block is
     invalid JSON and the whole file is ignored.

4. **Quit Claude Desktop completely** — Cmd-Q on macOS, right-click the
   tray icon → Quit on Windows. Closing the window is not enough: the
   config *and* the `PATH` are read only at process start, which is why
   a fresh Node install appears missing until a full restart.

5. **Try it** — same prompts as above.

**Windows: `spawn npx ENOENT`.** Desktop didn't inherit a `PATH`
containing Node. Find the real path with `where npx` and spell it out,
including the `.cmd` extension:

```json
"command": "C:\\Program Files\\nodejs\\npx.cmd"
```

**First run times out.** `npx -y mcp-remote@latest` downloads the
package on first use, which can outrun the 60-second handshake timeout.
Run it once by hand in a terminal to warm the cache, or install it
globally and call it directly:

```bash
npm i -g mcp-remote
```

Then `"command"` becomes the path from `where mcp-remote` (typically
`C:\Users\<you>\AppData\Roaming\npm\mcp-remote.cmd`) with the `-y` and
package-name arguments dropped.

**Bridge tries to open a browser for login.** That's `mcp-remote`
falling back to OAuth because it didn't get a usable header. Acta does
not implement OAuth — it only accepts `Authorization: Token <secret>`.
Re-check the header argument, and delete the bridge's cached auth state
at `~/.mcp-auth` (`C:\Users\<you>\.mcp-auth`) before retrying.


## Quick setup — stdio (local dev)

This path runs the MCP server as a subprocess of your AI client, talking
JSON-RPC over stdin/stdout. There's no network exposure — it's the safest
way to test Acta MCP work-in-progress against your local dev DB.

1. **Generate an API token** (same as HTTP, but against your local
   `http://localhost:8001/accounts/settings/`).

2. **Add to Claude Desktop config:**

   ```json
   {
     "mcpServers": {
       "acta-local": {
         "command": "docker",
         "args": [
           "compose",
           "-f", "/path/to/acta/docker-compose.dev.yml",
           "exec", "-T",
           "-e", "ACTA_API_TOKEN",
           "web",
           "python", "manage.py", "mcp_serve"
         ],
         "env": {
           "ACTA_API_TOKEN": "<paste-from-settings>"
         }
       }
     }
   }
   ```

   For a non-Docker install swap the `command` / `args` for a direct
   `/path/to/venv/bin/python /path/to/manage.py mcp_serve` and keep the
   `env` block.

3. **Restart Claude Desktop** (Cmd-Q).


## Cursor / Cline / other MCP clients

The wire protocol is identical — both HTTP and stdio are MCP-standard.
Look up your client's MCP config location and use the same shape:

- HTTP: a URL plus an `Authorization: Token <secret>` header.
- stdio: a command + args + env that boot `manage.py mcp_serve`.

Cursor stores its MCP config in **Settings → Tools & MCP**.


## Tools

Fourteen tools, grouped by object and outcome rather than one per web
button (MCP 2.0, ADR 0044; `acta_session` from ADR 0045; `acta_proposal`
from ADR 0046). The whole catalogue is about 4 thousand tokens; the
first one was 43 tools and about 11 thousand, paid in every chat for
every Acta server connected. Read tools carry `readOnlyHint: true`, so
clients can run them without asking each time.

| Tool | What it does |
|------|--------------|
| **read** | |
| `acta_context` | Who am I, the server version, every workspace with its projects (prefix, name, first line of the description, lead). With `workspace`: also members (`is_you`), labels, label groups, open milestones. Also what waits on you: `questions_for_you`, `proposals_for_you`, and `milestone_warnings` for milestones whose forecast passes their date. |
| `acta_get` | One object in full by `ref`: a task key (`ACTA-128`), a project prefix (`ACTA`), `milestone:12`, or an Acta URL of any of them. A task brings description, subtasks, links, comments, epic progress, the last `activity_limit` events (default 20), its `spec` (plan, done criteria, the project's definition of done, readiness) and, for a subtask, `epic_context`. `view=brief` / `view=release_notes` on a milestone and `view=review` on an epic return the briefs below. |
| `acta_search` | `entity` = `tasks` (default), `comments` or `milestones`, with filters (`project`, `workspace`, `status`, `assignee`, `epic`, `milestone`, `label`, `q`, `since`, ...). `similar_to=<text or key>` runs the duplicate check instead. |
| `acta_activity` | The audit log with filters, including `via=mcp` for changes made by agents. `summary=true` returns a digest: counts by type, person and surface, plus the tasks created, completed, moved and discussed in the window (default the last 7 days). `pulse=true` (`period` = `day` or `week`) returns the team pulse: what moved, what is stuck, milestones at risk, what agents did, what waits on people. |
| `acta_focus` | Someone's open work ranked the way My Work ranks it, with the reasons, plus what is free to pick up next, milestones at risk and housekeeping counts. |
| `acta_project_health` | Open work by status (overdue, unassigned, unsized), cycle and lead time, weekly throughput, time per status, WIP, reopen rate, the latest status post, and the Monte Carlo forecast of each open milestone. |
| **write** | |
| `acta_task_save` | Create a task (no `slug`) or change one (with `slug`; `null` clears). `plan` and `done_criteria` take checklists (strings or `{text, done}`). The same call can add and remove links (`link`, `unlink`), set the milestone, archive or restore, and post a `comment`, all in one transaction. `kind` converts between task and epic and is a dry run until `confirm=true`. |
| `acta_tasks_bulk` | `action` = `create` / `update` (items shaped like `acta_task_save`), `archive`, `delete`, `set_milestone` (by `slugs`). All or nothing. `delete` is a dry run until `confirm=true`. |
| `acta_comment` | `action` = `create` / `update` / `delete`. |
| `acta_milestone` | `action` = `create` / `update` / `close` / `reopen` / `delete`. |
| `acta_project` | `action` = `create` / `update` (including `definition_of_done`) / `post_update` (a status post with health). |
| `acta_label` | `action` = `create` / `update` / `delete` / `create_group`. |
| **agent work** | |
| `acta_session` | The agent's work log: `start` (task, title, plan), `log` (steps, tests, commits, errors), `finish` (status, summary), `ask` a person a question they see in their own AI client, `check` for answers, `answer` / `withdraw` a question from `questions_for_you`. See "Agent sessions" below. |
| `acta_proposal` | Suggest instead of act: `create` a batch of task changes (items shaped like `acta_task_save`, `$0` for a task an earlier item creates) for a person to review; `list`, `get` the diff, `apply` all or the picked `items` (as the reviewer), `reject`, `withdraw`. See "Proposals" below. |

A multi-action tool refuses a field the chosen action does not read
(`acta_comment action=delete body=...`) instead of ignoring it, for the
same reason every schema refuses unknown arguments: a caller cannot tell
a silently dropped field from one that took effect.

### The first catalogue

The tools of the first catalogue (`acta_ping`, `acta_tasks_list`,
`acta_task_create`, `acta_task_update`, `acta_tasks_find_similar`, and
the rest) were unlisted in MCP 2.0 and removed in phase 3: calling one
now answers "Unknown tool". Field names in the current catalogue are
shorter: `assignee` for `assignee_username`, `parent`/`epic` for
`parent_slug`/`epic_slug`, `labels` for `label_names`, `milestone` for
`milestone_id`.

### Server instructions

The `initialize` answer carries `instructions`: what Acta is, how keys
look, and the working rules (start with `acta_context`, check
`similar_to` before creating, fill size, owner and priority and ask
rather than guess, archive rather than delete, explain a change in a
comment). Claude Code, Claude Desktop and Cursor keep them in context
for the session. They replace the long per-tool descriptions of the
first catalogue and most of what the personal `acta-task-flow` skill had
to say.

### Prompts

Workflows the user can start by name. In Claude Code they are slash
commands (`/mcp__acta__standup`; with two servers connected, the server
name tells them apart), in Claude Desktop they are in the prompt picker.

| Prompt | Arguments | What it does |
|--------|-----------|--------------|
| `standup` | `workspace`? | Done / next / blocked from your own activity and `acta_focus`. Changes nothing. |
| `start-task` | `task` | Loads the task (embedded in the prompt), takes it into progress, finds the code, proposes a plan and posts it after you agree. |
| `finish-task` | `task` | Summarises the session's work and moves the task to review or done after you agree. |
| `plan-from-spec` | `project`, `spec`? | Breaks a spec into an epic and sized tasks with plans and done criteria, checks duplicates, and files it all as one proposal you approve in a batch. |
| `triage` | `project` | Finds work missing an owner, size or priority and files the missing values as one proposal. |
| `pulse` | `scope`, `period`? | The team digest for a project or workspace (`day` or `week`): what moved, what is stuck, milestones at risk, what agents did, what waits on people. |
| `milestone` | `milestone` | Briefing: what is left, blockers, the forecast from real throughput, the risk, and a scope trade-off (as a proposal) when it slips. |
| `release-notes` | `milestone` | Drafts release notes from the milestone's finished tasks and their agents' summaries. |
| `epic-review` | `epic` | Progress against the epic's goal and done criteria, and the gaps (tests, migrations, docs, deploy) no task covers yet. |
| `update` | `project` | Writes the project's status update from what changed since the previous one (the same facts Acta's own Friday update uses) and publishes it with the health Acta computed from the milestone forecasts. Says so and posts nothing when nothing changed. |

The prompts only hand instructions to the user's own model. Acta runs no
language model to answer them, so they cost the server nothing and work
the same with any client. (Acta's own server-side model, when one is
configured, writes the Friday project updates on its own; see
[ADR 0009](decisions/0009-project-updates.md).)

### Not filing the same task twice

`acta_search similar_to=<text>` ranks tasks by meaning rather than by
substring, which is the only way to notice that "аудит сегментации
сети" and *Network segmentation audit* are the same job — Acta's boards
mix Ukrainian, Russian and English freely — and also by the rare words
of the text, which catches a long title the embedding averages away.
The server instructions ask clients to run it before creating and to
update, link or nest the existing task instead of adding a second copy.

It is a suggestion, not a gate: creating never refuses on a near match.
The score is a ranking between 0 and 1, and a true match has been
measured anywhere from 0.55 to 0.88 — read the titles and decide.

The meaning half needs `ACTA_EMBEDDING_URL`, an Ollama host or any
OpenAI-compatible embeddings endpoint (see `docs/operations.md`). Where
it is not configured the answer carries a `note` saying so, rather than
letting a client conclude the board has no duplicates.

### Saying "me"

Anywhere a tool takes a username — `assignee`, `lead`, `members`,
`owner`, `actor`, `username` — the literal string `me` resolves to the
authenticated user. `acta_context workspace=...` also flags the
caller's own member row with `is_you: true`.

Both exist so a client never has to guess who "me" is. Before they did,
a client asked to file an issue "on me" had nothing to resolve against
and picked the first name on the roster — the workspace owner.

### What the log records

Every write emits the same activity-log events the web UI emits, with
`actor = the authenticated user`. The row also records `via = "mcp"`
and `client`, the name of the API token the call came with — for a
Claude Desktop connector, the name the connector registered with. The
activity feed shows those rows with a small robot badge and the client
name, and `acta_activity via=mcp` lists them. The web's SSE stream
picks MCP-driven changes up automatically — open the page in a browser
and ask Claude to add a comment; the comment appears live.


### Agent sessions

Every change an agent makes belongs to a session (ADR 0045). The first
write on an MCP connection opens one; later calls on the same
connection join it until it has been idle for
`ACTA_AGENT_SESSION_IDLE_MINUTES` (default 120). The HTTP transport
tells connections apart by the `Mcp-Session-Id` header it issues on
`initialize`, so two agents on one token get two sessions; stdio uses
one per process.

`acta_session start` gives the session a task, a title and a plan; `log`
adds steps, test runs, commits and errors; `finish` closes it with a
summary for the reviewer. People see it in the *Agent work* panel on the
task, on the session page (every change grouped by task, plus **Undo
session**) and on the **Agents** page. Undo restores each field the
session changed unless someone changed it since, archives tasks the
session created, and reverses its links, labels and comments; what it
cannot reverse is listed before you confirm.

People work in their AI client, not in Acta, so questions travel there
too. An agent asks the person it is talking to in the chat. When someone
else must decide (a colleague, or the owner while the agent runs
unattended), `acta_session ask` records a question with options for
that person (`to`). Nothing is sent to the inbox or Telegram: the next
time the person's own assistant calls `acta_context`, the answer carries
`questions_for_you`, the assistant shows them, and records the answer
with `acta_session answer` (or `withdraw`). The asking agent reads it
with `check`. The question and its answer stay on the session page and
the task, read-only. The server instructions tell agents to ask instead
of guessing, and the `start-task` / `finish-task` prompts open and close
the log.

### Tasks as specs

A task can carry a `plan` and `done_criteria`, both checklists, and a
project a `definition_of_done` that applies to all its tasks (ADR 0046).
`acta_get` returns them as `spec` with progress and `readiness`: what is
missing before an agent should start (description, done criteria, size,
a size small enough to finish, an open blocker). A subtask of an epic
also gets `epic_context`: the epic's goal and criteria, decisions people
answered on its tasks, and the siblings already done with their agents'
summaries. Agents tick the plan as they go and check every criterion
before they move a task to review. The task page shows both lists in the
*Agent work* panel.

### Proposals

For changes a person should see first (triage, re-planning, a spec
broken into an epic), an agent calls `acta_proposal action=create`
instead of writing. Nothing changes until someone applies it. The
proposal records each field's value before and after; `get` shows the
diff. `apply` runs the picked items in one transaction under the
reviewer's name, rejects the rest, and refuses with the list of
conflicts if a field changed since it was proposed (apply again with
`force=true`, or leave those items out). A proposal addressed `to`
someone else shows up in their `acta_context` as `proposals_for_you`.

### Milestone warnings and briefs

An open milestone whose Monte Carlo forecast passes its target date (or
that is overdue, has no throughput yet, or has under a 50% chance) is a
warning in `acta_context` and in the pulse. Nothing is pushed. `acta_get
ref=milestone:12 view=brief` gives what is left, the blockers, the
forecast and the open tasks by priority with their sizes; `view=release_notes`
gives the finished tasks grouped by epic with their agents' summaries.
`acta_get ref=<epic> view=review` gives progress against the epic's
criteria and the gap finder. All of it is computed without a language
model; the prompts above turn it into prose in your own client.

### Cards in Claude Desktop (MCP Apps)

`acta_get`, `acta_search`, `acta_focus` and `acta_proposal` link to an
MCP Apps view (`_meta.ui.resourceUri`), served by `resources/read` as
`text/html;profile=mcp-app`. A host that supports MCP Apps (Claude
Desktop, claude.ai) draws a card next to the answer: the task with its
plan, criteria, epic and a status picker; a results table; the focus
list; the proposal diff with a checkbox per change and *Apply selected*.
The card changes data only by calling Acta's tools through the host, so
it is logged like any other agent write. Other clients ignore the link
and read the JSON text as before.

### Commits on tasks

Task keys never go into git: not in commit messages, branch names or
code. The link between a task and its code lives in Acta. After each
commit the agent logs it with `acta_session log kind=commit` (hash and
subject, plus the GitHub URL); the Claude Code plugin's hook reminds it
after every `git commit`. The task's *Agent work* panel lists those
commits, and `acta_get` on a task returns them as `code` along with its
recent agent sessions.

## Security

- **Token = full account access.** The MCP token authenticates as the
  user who minted it. Anything that user can do in the web UI, the MCP
  client can do. Treat the token like a password.
- **Storage.** Only the SHA-256 hash + an 8-char prefix are stored
  server-side. The plain secret is shown once on creation. Lost a
  token? Revoke it in `/accounts/settings/` and mint a new one.
- **Rate limit.** Each token is capped at 60 requests per minute
  (cache-backed counter). Adjust via the
  `ACTA_MCP_RATE_LIMIT_PER_MINUTE` env var on the server. The cap is a
  sanity bound — it blocks runaway loops, not careful AI workflows.
- **Revocation.** Click **Revoke** on the token row in
  `/accounts/settings/`. Effect is immediate — the next MCP call fails
  with `Token has been revoked` and Claude/Cursor surfaces that to the
  user. Revoking a *connected app* also kills its renewal, so it cannot
  quietly mint itself a replacement.
- **Connected apps (OAuth).** A Custom Connector never receives a secret
  you could leak: it gets an access token that lives one hour and rotates
  in place, plus a refresh token that is retired the moment it is used
  (rotation — a stolen copy dies at the connector's next refresh). Client
  registration is open to anyone, which grants nothing on its own: a
  registration is a name and a redirect URI, and every token still
  requires a signed-in human to press **Approve**. Redirect URIs are
  matched exactly, never by prefix, and PKCE with `S256` is mandatory —
  a public client has no secret, so the verifier is the only proof that
  the party redeeming a code is the one that requested it.
- **The consent screen names the app, but the app names itself.** The
  string shown is whatever the client registered, so the page frames it
  as a claim. Approve a connection only if you started it.
- **HTTPS only.** The HTTP transport is meant to live behind TLS — the
  Acta prod stack is fronted by Traefik with Let's Encrypt. Never
  expose `/mcp/` over plain HTTP across an untrusted network; the
  token travels in the Authorization header on every request.


## Troubleshooting

### HTTP transport

- **`401 Missing or malformed Authorization header`** — the client
  didn't send `Authorization: Token <secret>`. Check the `headers`
  block in your MCP config.
- **`401 Invalid token`** — the secret in your headers doesn't match
  any stored hash. Most common cause: pasted with surrounding
  whitespace or quote marks. Re-generate and re-paste.
- **`401 Token has been revoked`** — exactly what it says. Mint a new
  one.
- **`429 Rate limit exceeded`** — over 60 calls in one minute. Wait,
  or bump `ACTA_MCP_RATE_LIMIT_PER_MINUTE` on the server.
- **MCP client reports an empty tool list** — in Claude Code run
  `claude mcp list`; in Claude Desktop check Help → Show developer
  tools → Console. The usual causes are the wrong config key
  (`transport` instead of `type` in `~/.claude.json`) or a URL that
  404s (missing trailing slash, wrong host).
- **`404 Not Found` on `/mcp`** — Django's `APPEND_SLASH` redirects
  `/mcp` → `/mcp/`. Some clients don't follow redirects on POST. Use
  the trailing-slash form everywhere.
- **`405` on a `GET`** — expected. The endpoint is POST-only; the
  response body says so in JSON. Browsers and SSE-probing bridges hit
  this. Pass `--transport http-only` to `mcp-remote`.

### stdio transport

- **`"ACTA_API_TOKEN env var is missing"`** — the `env` block in the
  MCP client config didn't get the variable. Re-check JSON formatting
  (no comments, no trailing commas), restart the client.
- **`docker compose exec` hangs** — the container isn't running.
  Bring it up with `docker compose up -d` (or whatever your dev
  workflow uses), then restart the MCP client.
- **Tool not appearing in the picker** — make sure Claude was fully
  quit (Cmd-Q) before the config edit. Tools are read on first server
  handshake; the handshake only fires on process start.

### Smoke test by hand

HTTP — handshake with `curl`:

```bash
TOKEN="<your token>"
curl -s -X POST https://actaspace.com/mcp/ \
  -H "Authorization: Token $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}'
```

A working server returns `{"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "acta", ...}}}`.

stdio — pipe a JSON-RPC request into `mcp_serve`:

```bash
echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"cli","version":"1"}}}' \
  | docker compose exec -T -e ACTA_API_TOKEN=$TOKEN web \
  python manage.py mcp_serve
```

You should get back a JSON response with `"serverInfo": {"name": "acta", ...}`.
If you don't, the server isn't booting cleanly — check the web
container logs.
