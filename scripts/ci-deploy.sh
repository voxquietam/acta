#!/usr/bin/env bash
#
# scripts/ci-deploy.sh — run one production deploy, with fixed arguments.
#
#   ci-deploy.sh deploy <master|dev> <wait 0-9> <skip-backup 0|1>
#
# Called by scripts/deploy-agent.sh when GitHub Actions asks for a
# deploy. Anything but those exact arguments is refused, so whatever
# reaches it from GitHub can redeploy master or dev and nothing more.
# Runs ``make deploy`` in $ACTA_DIR, then checks the login page answers.
#
# Both scripts are copied OUT of the repository on the VM (~/bin), so a
# push cannot change what they do, and ``git reset --hard`` never
# rewrites them mid-run. In case it is ever run from inside the
# repository, it first re-runs itself from a private temp copy, because
# bash reads a script as it runs.

set -euo pipefail

if [ -z "${ACTA_CI_DEPLOY_COPY:-}" ]; then
    copy="$(mktemp)"
    cp "$0" "$copy"
    ACTA_CI_DEPLOY_COPY="$copy" exec bash "$copy" "$@"
fi
trap 'rm -f "$ACTA_CI_DEPLOY_COPY"' EXIT

ACTA_DIR="${ACTA_DIR:-/opt/acta}"

req=("$@")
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
