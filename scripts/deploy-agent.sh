#!/usr/bin/env bash
#
# scripts/deploy-agent.sh — pick up deploy requests from GitHub, on the VM.
#
# The prod VM is reachable only through the admin's VPN, so GitHub cannot
# connect to it. Instead the Deploy workflow files a GitHub *deployment*
# (environment ``production``, task ``deploy:vm``), and this script, run
# by cron every minute, asks GitHub over outbound HTTPS whether one is
# waiting. If so it marks it in_progress, runs ci-deploy.sh with the
# request's branch / wait / skip-backup, and reports success or failure
# back on the deployment, where the workflow is waiting for it.
#
# Only the newest request counts, and only if nobody has answered it
# yet, it is younger than $ACTA_DEPLOY_MAX_AGE seconds and was filed by
# GitHub Actions. A request older than that is marked ``error`` instead
# of being deployed long after anyone pressed the button.
#
# Needs: curl, jq, flock, and a fine-grained GitHub token limited to this
# repository with "Deployments: read and write" (metadata read comes
# with it), in $ACTA_DEPLOY_TOKEN_FILE, mode 600. Logs of every run land
# in $ACTA_DEPLOY_LOG_DIR/<deployment id>.log.
#
# Install outside the repository (see docs/deployment.md "CI/CD"):
#   install -D -m 755 scripts/deploy-agent.sh ~/bin/acta-deploy-agent.sh
#   * * * * *  /home/muser/bin/acta-deploy-agent.sh >> /home/muser/acta-deploy-agent.log 2>&1

set -euo pipefail

REPO="${ACTA_DEPLOY_REPO:-voxquietam/acta}"
API="${ACTA_DEPLOY_API:-https://api.github.com}"
TOKEN_FILE="${ACTA_DEPLOY_TOKEN_FILE:-$HOME/.config/acta-deploy/token}"
LOG_DIR="${ACTA_DEPLOY_LOG_DIR:-$HOME/acta-deploy-logs}"
RUN_DEPLOY="${ACTA_CI_DEPLOY:-$HOME/bin/acta-ci-deploy.sh}"
MAX_AGE="${ACTA_DEPLOY_MAX_AGE:-900}"
LOCK="${ACTA_DEPLOY_LOCK:-$HOME/.acta-deploy-agent.lock}"

exec 9>"$LOCK"
flock -n 9 || exit 0

api() {
    local method="$1" path="$2"
    shift 2
    # The token reaches curl as a config file on a pipe, never in argv, so
    # it does not show up in ``ps``. stdin stays free for request bodies.
    curl -fsS --max-time 30 -X "$method" \
        -K <(printf 'header = "Authorization: Bearer %s"\n' "$(tr -d '[:space:]' <"$TOKEN_FILE")") \
        -H "Accept: application/vnd.github+json" \
        -H "X-GitHub-Api-Version: 2022-11-28" \
        "$API/repos/$REPO/$path" "$@"
}

report() {
    local id="$1" state="$2" description="$3"
    jq -n --arg s "$state" --arg d "${description:0:140}" \
        '{state: $s, description: $d, environment_url: "https://actaspace.com"}' |
        api POST "deployments/$id/statuses" -H "Content-Type: application/json" --data-binary @- >/dev/null
}

dep="$(api GET "deployments?environment=production&task=deploy:vm&per_page=1" | jq -c '.[0] // empty')"
[ -n "$dep" ] || exit 0

id="$(jq -r .id <<<"$dep")"
answered="$(api GET "deployments/$id/statuses?per_page=1" | jq 'length')"
[ "$answered" = "0" ] || exit 0

ts() { date -u '+%Y-%m-%dT%H:%M:%SZ'; }
creator="$(jq -r .creator.login <<<"$dep")"
if [ "$creator" != "github-actions[bot]" ]; then
    echo "$(ts) deployment $id: filed by '$creator', not GitHub Actions; refused"
    report "$id" error "Refused: not filed by the Deploy workflow"
    exit 0
fi

age=$(($(date -u +%s) - $(date -u -d "$(jq -r .created_at <<<"$dep")" +%s)))
if [ "$age" -gt "$MAX_AGE" ]; then
    echo "$(ts) deployment $id: ${age}s old, expired"
    report "$id" error "Expired: the VM picked it up ${age}s after it was requested"
    exit 0
fi

branch="$(jq -r '.payload.branch // ""' <<<"$dep")"
wait_min="$(jq -r '.payload.wait // ""' <<<"$dep")"
skip_backup="$(jq -r '.payload.skip_backup // ""' <<<"$dep")"

mkdir -p "$LOG_DIR"
find "$LOG_DIR" -name '*.log' -mtime +60 -delete 2>/dev/null || true
log="$LOG_DIR/$id.log"

echo "$(ts) deployment $id: $branch, wait $wait_min, skip backup $skip_backup"
report "$id" in_progress "make deploy $branch on the VM"
if "$RUN_DEPLOY" deploy "$branch" "$wait_min" "$skip_backup" >"$log" 2>&1; then
    sha="$(git -C "${ACTA_DIR:-/opt/acta}" rev-parse --short HEAD 2>/dev/null || echo '?')"
    echo "$(ts) deployment $id: success ($sha)"
    report "$id" success "Deployed $branch @ $sha"
else
    last="$(grep -v '^\s*$' "$log" | tail -1)"
    echo "$(ts) deployment $id: failed: $last"
    report "$id" failure "Failed: $last (log: $log)"
fi
