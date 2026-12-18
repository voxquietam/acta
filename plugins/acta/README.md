# Acta plugin for Claude Code

Connects Claude Code to Acta and teaches it the team's task loop.

| Part | What it does |
|---|---|
| MCP server `acta` | The Acta tools (`acta_context`, `acta_search`, `acta_get`, `acta_task_save`, `acta_session`, ...) over HTTP with your API token |
| Skill `task-flow` | Find or create the task, read it, keep a work log, ask a person instead of guessing, test, log commits on the task (never task keys in git) |
| SessionStart hook | Tells Claude when agents are waiting on your answer, and which task the session is about if the git branch happens to name one |
| PostToolUse hook | After each `git commit`, has Claude log the commit on its task in Acta (task keys never go into git) |

## Install

In Claude Code:

```
/plugin marketplace add voxquietam/acta
/plugin install acta@acta
```

Claude Code asks for two values:

- **Acta address**: your instance without a trailing slash, e.g. `https://actaspace.com`.
- **Acta API token**: create one in Acta under Account settings, API tokens. Name it after the
  machine (`Claude Code laptop`): the name shows on every change the agent makes and on the
  Agents page. The token is kept in the system keychain, not in settings files.

Restart Claude Code (or run `/reload-plugins`) and check `/mcp`: the `acta` server is listed as
connected.

If you had added Acta by hand before (`claude mcp add ... /mcp/`), remove that entry so the tools
are not listed twice. A second Acta instance (another team's server) stays a manual
`claude mcp add` entry under its own name; the skill picks the server whose projects match the
repository.

## Turn it on for everyone working in a repository

Commit this to the repository's `.claude/settings.json`; Claude Code then offers the plugin to
everyone who trusts the folder:

```json
{
  "extraKnownMarketplaces": {
    "acta": {
      "source": {
        "source": "github",
        "repo": "voxquietam/acta"
      }
    }
  },
  "enabledPlugins": {
    "acta@acta": true
  }
}
```

## Update

`/plugin marketplace update acta`, then restart Claude Code. The version is in
`.claude-plugin/plugin.json`; bump it when anything in `plugins/acta/` changes.

## Claude Desktop and Cursor

Plugins are a Claude Code feature. In Claude Desktop add Acta as a custom connector
(`https://<your-acta>/mcp/`, OAuth sign-in); in Cursor add it as an HTTP MCP server with the
`Authorization: Token <token>` header. The server instructions and prompts carry the same loop
as the skill, so the work log and questions work there too.
