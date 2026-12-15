# Deploying Acta

Acta is self-hosted only. The production instance is one Docker Compose
stack on a single VM. GitHub Actions checks every push and, when the
operator presses the button, runs the same `make deploy` on the VM —
see [CI/CD](#cicd). Running `make deploy` over SSH still works and is
the fallback when GitHub is down.

## Prerequisites

- A Linux VM with Docker + Docker Compose plugin installed.
- A reverse proxy in front of it that terminates TLS and forwards HTTP
  to port `80` on the VM. The production setup uses Traefik on the
  admin's infrastructure; nginx / Caddy / Cloudflare Tunnel all work.
- The repo cloned to `/opt/acta` (or anywhere — the Makefile uses
  relative paths).
- A `.env` file alongside `docker-compose.yml` with the secrets
  `docker-compose.yml` references (`DJANGO_SECRET_KEY`,
  `POSTGRES_PASSWORD`, `DJANGO_ALLOWED_HOSTS`,
  `DJANGO_CSRF_TRUSTED_ORIGINS`). `.env.example` is the template.

For the full step-by-step of cutting a new release (version bump,
tag, prod-side commands, smoke, rollback) see
[`release-playbook.md`](release-playbook.md). This file documents the
underlying mechanics; the playbook is the linear runbook.

## Day-to-day deploy

After a push to `master`, on the prod VM:

```bash
cd /opt/acta
make deploy
```

That's it. Behind the target:

1. `git fetch --tags origin master`
2. `git reset --hard origin/master` — idempotent, survives force-push
3. `docker compose up -d --build` — rebuilds the image, recreates the
   container; the entrypoint runs migrations, `compilemessages`, and
   `collectstatic`
4. `docker compose ps` — prints the status so you can eyeball it

Downtime: ~10–30 seconds while the container restarts. For 20 users
that's fine.

### Deploying a non-master branch

To gate a feature on the prod VM before merging it to `master`, pass
the branch name via `BRANCH=`:

```bash
make deploy BRANCH=dev
```

Same flow, just resets to `origin/dev` instead. Run `make deploy` (no
override) once the branch is merged back to bring prod onto master.

## CI/CD

Two workflows live in `.github/workflows/`:

- **`ci.yml`** runs on every push to `master`, `dev` and `perf/**`:
  pre-commit, the pytest suite against a Postgres 16 service,
  `makemigrations --check`, `check --deploy` under prod settings,
  vitest plus both frontend bundles, and a build of the production
  image (no push). It is `make ci-check` plus the image build that
  would have caught v0.5.0's missing `COPY`.
- **`deploy.yml`** never runs on its own. Actions → **Deploy** → *Run
  workflow*, pick the branch (`master` / `dev`), the heads-up delay and
  whether to skip the backup. A first job refuses to go on unless CI
  is green for that branch's head commit (`skip_ci_gate` overrides).
  Then it files a deploy request and waits until the VM reports back.
  The VM runs `make deploy BRANCH=… WAIT=…` in `/opt/acta`, checks that
  the login page answers, and prints `manage.py check`, the last
  migrations and `docker compose ps` into its log. Everything
  `make deploy` does — Telegram heads-up, pre-deploy backup, reset,
  rebuild, scheduled jobs, webhook — is unchanged.

The *Run workflow* button only appears once `deploy.yml` is on the
default branch (`master`).

### How the request reaches the VM

The VM is reachable only through the admin's VPN, so GitHub cannot
connect to it, and the repository is **public**, so a self-hosted
runner on the VM is out: any pull request from a fork could add a
workflow that runs on it. **Never register a self-hosted runner for
this repository.**

Instead the VM asks. The workflow files a GitHub *deployment* (env
`production`, task `deploy:vm`, payload = branch / wait / skip-backup).
`scripts/deploy-agent.sh`, run by cron on the VM every minute, asks
GitHub over outbound HTTPS — the same way `git fetch` already reaches
it — whether one is waiting. It takes only the newest request, only if
nobody has answered it yet, only if GitHub Actions filed it, and only
within 15 minutes; it marks it *in progress*, runs
`scripts/ci-deploy.sh deploy <branch> <wait> <skip>`, and reports
*success* or *failure* with a one-line summary. The full output is in
`~/acta-deploy-logs/<id>.log` on the VM.

What can reach the VM this way is narrow: `ci-deploy.sh` accepts
exactly `deploy <master|dev> <0-9> <0|1>` and nothing else, so the
most anyone with write access to the repository could do through it is
redeploy `master` or `dev`. Both scripts live outside the repository
on the VM (`~/bin`), so a push cannot change what they do. Fork pull
requests cannot file deployments (their token is read-only), and no
workflow here runs on `pull_request`.

If the VM does not pick a request up within 3 minutes, the workflow
fails with a hint and closes the request, so it cannot run later
unseen.

### Setup (once)

**GitHub.** Profile → Settings → Developer settings → Personal access
tokens → **Fine-grained tokens** → Generate: *Only select
repositories* → `acta`; *Repository permissions* → **Deployments: Read
and write** (Metadata: read is added on its own). Nothing else. Pick
an expiry you will remember to renew; when it lapses the agent's log
shows `401` and the workflow says the VM did not pick the request up.

Also: repository → Settings → Actions → General → *Fork pull request
workflows* → **Require approval for all external contributors**.

**VM**, as `muser` (the user that owns `/opt/acta` and runs
`docker compose`):

```bash
# 1. The token, readable only by muser.
install -m 700 -d ~/.config/acta-deploy
( umask 077; cat > ~/.config/acta-deploy/token )   # paste the token, Enter, Ctrl-D

# 2. Both scripts, outside the repo.
cd /opt/acta && git fetch origin dev
mkdir -p ~/bin
git show origin/dev:scripts/ci-deploy.sh    > ~/bin/acta-ci-deploy.sh
git show origin/dev:scripts/deploy-agent.sh > ~/bin/acta-deploy-agent.sh
chmod 755 ~/bin/acta-ci-deploy.sh ~/bin/acta-deploy-agent.sh

# 3. Check it can talk to GitHub: no output and exit code 0.
~/bin/acta-deploy-agent.sh; echo "exit $?"

# 4. Poll every minute.
crontab -e
#   * * * * *  /home/muser/bin/acta-deploy-agent.sh >> /home/muser/acta-deploy-agent.log 2>&1
```

`curl`, `jq` and `flock` must be installed (`jq` already is, for
`restore.sh`; `flock` comes with util-linux).

When either script changes in the repository, repeat step 2. To pause
deploys from GitHub, comment out the cron line.

### Notes

- A public repository's Actions minutes on GitHub-hosted runners are
  free. One CI run takes about 7 minutes across its four jobs.
- Waiting for the VM costs nothing on the VM side: the agent's idle
  poll is two small API calls a minute, far under GitHub's rate limit.

## Pre-push gate (optional but recommended)

Before pushing to `master`, run the full check matrix locally:

```bash
make ci-check
```

This runs everything a CI pipeline would:

- `pre-commit run --all-files` — black / isort / flake8 / template
  comment lint
- `pytest --create-db` — full test suite against a fresh schema
- `npm ci && npm run build:css && npm run build:js` — frontend bundles
  compile cleanly
- `python manage.py check --deploy` under prod settings — catches
  `SECURE_*` misconfigs, debug-true leaks, weak `SECRET_KEY`

If `ci-check` is green and you trust the diff, push and `make deploy`
on the VM.

## First deploy after a `container_name` change

Acta pinned its container names to `acta.web` / `acta.db`. If you're
upgrading from an older deploy where Compose auto-named them
(`acta-web-1` / `acta-db-1`), do **one** clean stop on the VM before
the first `make deploy`:

```bash
docker compose down
# data volume ``acta-pgdata`` is preserved — DB is safe
make deploy
```

After that, Compose uses the new names and `make deploy` works
normally.

## Rolling back

Every `make deploy` writes a pre-deploy snapshot to
`/var/backups/acta/pre-deploy/<ts>-<sha>/` before touching anything,
so the rollback target is already on disk. The fastest path is to
restore that bundle:

```bash
# 1. Find the snapshot taken just before the bad deploy. Each bundle
#    directory's manifest.json records the git_sha the snapshot
#    matches plus the target_sha the deploy was rolling toward.
ls -lt /var/backups/acta/pre-deploy/ | head

# 2. Restore. Takes a safety snapshot of the current (broken) state
#    first, stops web + qcluster, runs pg_restore, optionally replaces
#    the media volume, restarts services.
make restore FROM=/var/backups/acta/pre-deploy/<ts>-<sha>

# 3. Point the code at the matching commit and rebuild so running
#    code, schema, and media all line up again. The manifest in the
#    bundle tells you which SHA to reset to.
git reset --hard <previous-sha>
docker compose up -d --build
```

If the regression is small enough that the schema didn't change (no
new migrations between the broken deploy and the previous good one),
you can skip the DB restore and just reset the code. Check with
`make show-pending-migrations` before deciding.

## Backups

Local backups are automatic:

- **Pre-deploy** — `make deploy` runs `make backup-prerelease` before
  every fetch/reset. `BRANCH=master` snapshots DB + media (retention
  14); any other branch snapshots DB only (retention 7). A failed
  backup aborts the deploy.
- **Daily** — install the cron line in `docs/operations.md` "Backups"
  to schedule `make backup-daily` (DB only, retention 7) at 04:00 UTC.

Bundles land under `$ACTA_BACKUP_DIR` (default `/var/backups/acta`).
See `docs/operations.md` "Backups" for layout, manifest contents,
restore drill procedure, and the still-open off-site sync task.

## Troubleshooting

- **`make deploy` says "Your local branch has diverged"** — someone
  committed on the VM. Save those changes elsewhere, then re-run.
- **502 from Traefik after deploy** — check the container is up:
  `docker compose ps`. If it is, hit it directly on the VM with
  `curl -I http://localhost/accounts/login/`. If that 200's, the
  Traefik backend URL is wrong — ping admin.
- **`docker compose up` rebuilds the image but the page still shows
  the old CSS** — Cloudflare or browser cache. Purge or hard-reload.
