#!/bin/sh
# PostToolUse hook of the Acta plugin, for Bash calls.
#
# After Claude runs `git commit`, remind it to log the new commit in its
# Acta work log (acta_session action=log kind=commit). The link between a
# task and its code lives only in Acta: commit messages and branch names
# never carry task keys.
#
# Reads the hook's JSON on stdin; needs only sh, grep, sed and git. Any
# other command, or any error, prints nothing and exits 0.

input=$(cat) || exit 0
printf '%s' "$input" | grep -q 'git[^"]*commit' || exit 0
cwd=$(printf '%s' "$input" | sed -n 's/.*"cwd" *: *"\([^"]*\)".*/\1/p')
[ -z "$cwd" ] || cd "$cwd" 2>/dev/null || exit 0

commit=$(git log -1 --format='%h %s' 2>/dev/null) || exit 0
[ -n "$commit" ] || exit 0
hash=$(git log -1 --format='%H' 2>/dev/null)

url=""
remote=$(git remote get-url origin 2>/dev/null)
repo=$(printf '%s' "$remote" | sed -nE 's#^(git@github\.com:|https://github\.com/)([^/]+/[^/]+)$#\2#p' | sed 's/\.git$//')
if [ -n "$repo" ] && [ -n "$hash" ]; then
  url="https://github.com/$repo/commit/$hash"
fi

text="You just made commit $commit."
if [ -n "$url" ]; then
  text="$text If you are keeping an Acta work log for a task in this session, log it: acta_session action=log kind=commit text=<short hash and subject> url=$url"
else
  text="$text If you are keeping an Acta work log for a task in this session, log it: acta_session action=log kind=commit text=<short hash and subject>"
fi
text="$text. Do not add task keys to commit messages."

escaped=$(printf '%s' "$text" | tr -d '\000-\037' | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g')
printf '{"hookSpecificOutput":{"hookEventName":"PostToolUse","additionalContext":"%s"}}\n' "$escaped"
