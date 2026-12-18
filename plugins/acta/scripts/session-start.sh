#!/bin/sh
# SessionStart hook of the Acta plugin.
#
# 1. When agents' questions or proposals are waiting on this user, tell
#    Claude to show them (people answer agents through their AI client, not in Acta).
# 2. When the current git branch names a task key (feature/acta-128-login)
#    that Acta knows, tell Claude which task this session is about and how
#    to log the work.
# Whatever this prints is added to Claude's context; printing nothing
# changes nothing.
#
# Needs only sh, git, grep and curl. Never fails the session: every error
# path exits 0 silently.

url="${CLAUDE_PLUGIN_OPTION_ACTA_URL:-}"
token="${CLAUDE_PLUGIN_OPTION_API_TOKEN:-}"
online=0
if [ -n "$url" ] && [ -n "$token" ] && command -v curl >/dev/null 2>&1; then
  online=1
fi

call() {
  curl -s -m 5 -X POST "$url/mcp/" \
    -H "Authorization: Token $token" \
    -H "Content-Type: application/json" \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"$1\",\"arguments\":$2}}" \
    2>/dev/null
}

if [ "$online" = 1 ] && call acta_context '{}' | grep -qE 'questions_for_you|proposals_for_you'; then
  cat <<TEXT
Agents are waiting on this user in Acta. Early in this session call acta_context. Show the user each
entry of questions_for_you (who asks, the task, the options) and record each answer with
acta_session action=answer (decision, answer), or action=withdraw if it no longer matters. Show each
entry of proposals_for_you with acta_proposal action=get and apply or reject what the user decides.
TEXT
fi

branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null) || exit 0
key=$(printf '%s' "$branch" | grep -oE '[A-Za-z][A-Za-z0-9]{1,5}-[0-9]+' | head -n 1 | tr '[:lower:]' '[:upper:]')
[ -n "$key" ] || exit 0

if [ "$online" = 1 ]; then
  # A branch like release-2 is not a task: only speak when Acta knows the key.
  call acta_get "{\"ref\":\"$key\",\"activity_limit\":0}" | grep -q '"isError": *false' || exit 0
fi

cat <<TEXT
This git branch ($branch) is for Acta task $key.
Before changing code, read the task with acta_get ref=$key, then open your work log with
acta_session action=start task=$key and a short plan. Log test runs and commits there as you go
(acta_session action=log; commits by hash, never put the task key in git), ask with action=ask when
someone else must decide, and close with acta_session action=finish and a summary.
TEXT
