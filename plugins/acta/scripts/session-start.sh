#!/bin/sh
# SessionStart hook of the Acta plugin.
#
# When the current git branch names a task key (feature/acta-128-login),
# ask Acta whether that task exists and, if it does, tell Claude which
# task this session is about and how to log the work. Whatever this prints
# is added to Claude's context; printing nothing changes nothing.
#
# Needs only sh, git, grep and curl. Never fails the session: every error
# path exits 0 silently.

branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null) || exit 0
key=$(printf '%s' "$branch" | grep -oE '[A-Za-z][A-Za-z0-9]{1,5}-[0-9]+' | head -n 1 | tr '[:lower:]' '[:upper:]')
[ -n "$key" ] || exit 0

url="${CLAUDE_PLUGIN_OPTION_ACTA_URL:-}"
token="${CLAUDE_PLUGIN_OPTION_API_TOKEN:-}"
if [ -n "$url" ] && [ -n "$token" ] && command -v curl >/dev/null 2>&1; then
  body=$(printf '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"acta_get","arguments":{"ref":"%s","activity_limit":0}}}' "$key")
  answer=$(curl -s -m 5 -X POST "$url/mcp/" \
    -H "Authorization: Token $token" \
    -H "Content-Type: application/json" \
    -d "$body" 2>/dev/null) || exit 0
  # A branch like release-2 is not a task: only speak when Acta knows the key.
  printf '%s' "$answer" | grep -q '"isError": *false' || exit 0
fi

cat <<TEXT
This git branch ($branch) is for Acta task $key.
Before changing code, read the task with acta_get ref=$key, then open your work log with
acta_session action=start task=$key and a short plan. Log test runs and commits there as you go
(acta_session action=log), ask with action=ask when a decision belongs to a person, put "fixes $key"
in the commit that completes the task, and close with acta_session action=finish and a summary.
TEXT
