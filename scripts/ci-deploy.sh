#!/usr/bin/env bash
#
# scripts/ci-deploy.sh — the only thing the CI deploy key may run.
#
# Copied OUT of the repository (so a push cannot widen what the key may
# do, and ``git reset --hard`` never rewrites it mid-run) and installed as
# a forced command in the deploy user's authorized_keys:
#
#   install -D -m 755 scripts/ci-deploy.sh ~/bin/acta-ci-deploy.sh
#   command="/home/muser/bin/acta-ci-deploy.sh",restrict ssh-ed25519 AAAA... acta-ci-deploy
#
# sshd then ignores whatever command the client asked for and runs this
# script instead, with the request in $SSH_ORIGINAL_COMMAND. The request
# must be exactly ``deploy <master|dev> <wait 0-9> <skip-backup 0|1>``;
# anything else is refused. So a leaked key can redeploy master or dev
# and nothing more: no shell, no port forwarding, no other command.
#
# Bash reads a script as it runs, so in case it is ever pointed at the
# copy inside the repository (which ``make deploy`` resets), it first
# re-runs itself from a private temp copy.

set -euo pipefail

if [ -z "${ACTA_CI_DEPLOY_COPY:-}" ]; then
    copy="$(mktemp)"
    cp "$0" "$copy"
    ACTA_CI_DEPLOY_COPY="$copy" exec bash "$copy" "$@"
fi
trap 'rm -f "$ACTA_CI_DEPLOY_COPY"' EXIT

ACTA_DIR="${ACTA_DIR:-/opt/acta}"

read -r -a req <<<"${SSH_ORIGINAL_COMMAND:-}"
if [ "${#req[@]}" -ne 4 ] || [ "${req[0]}" != "deploy" ]; then
    echo "ci-deploy: refused; expected 'deploy <master|dev> <wait 0-9> <skip-backup 0|1>'" >&2
    exit 2
fi
branch="${req[1]}"
wait_min="${req[2]}"
skip_backup="${req[3]}"
case "$branch" in master | dev) ;; *) echo "ci-deploy: branch '$branch' refused" >&2; exit 2 ;; esac
case "$wait_min" in [0-9]) ;; *) echo "ci-deploy: wait '$wait_min' refused" >&2; exit 2 ;; esac
case "$skip_backup" in 0) unset SKIP_BACKUP ;; 1) export SKIP_BACKUP=1 ;; *) echo "ci-deploy: skip-backup '$skip_backup' refused" >&2; exit 2 ;; esac

cd "$ACTA_DIR"
echo "ci-deploy: $branch, heads-up ${wait_min}m, skip backup: $skip_backup"
make deploy BRANCH="$branch" WAIT="$wait_min"

echo "ci-deploy: running $(git rev-parse HEAD)"
code=""
for _ in $(seq 1 30); do
    code="$(curl -s -o /dev/null -w '%{http_code}' http://localhost/accounts/login/ || true)"
    if [ "$code" = "200" ] || [ "$code" = "302" ]; then
        break
    fi
    sleep 5
done
if [ "$code" != "200" ] && [ "$code" != "302" ]; then
    echo "ci-deploy: login page answered '$code'" >&2
    docker compose logs --tail 80 web >&2
    exit 1
fi
echo "ci-deploy: login page $code"
docker compose exec -T web python manage.py check
docker compose exec -T web python manage.py showmigrations --plan | tail -5
docker compose ps
