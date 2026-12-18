# Operations runbook

Things to do when deploying Acta to a real server (staging / prod) —
not needed for local dev. Living document; append as new ops surface
lands.

The deploy target shape is set by ADR 0015 ("real-time"): ASGI app
under **uvicorn** behind **Caddy** (or nginx). Postgres is a managed
service or a sibling container. No Gunicorn — sync workers break SSE.

## Deploy checklist (TL;DR)

Everything needed for a fresh prod, in order. Details in the sections
below.

### Environment variables — required (the app breaks without these)

| Variable | Notes |
|----------|-------|
| `DJANGO_SETTINGS_MODULE=acta.settings.prod` | else it runs the **dev** config |
| `DJANGO_SECRET_KEY` | a real secret (not the dev placeholder) — prod refuses to boot without it |
| `DJANGO_ALLOWED_HOSTS=actaspace.com` | else every request is rejected |
| `DJANGO_CSRF_TRUSTED_ORIGINS=https://actaspace.com` | else POST/forms over HTTPS fail the CSRF check |
| `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_HOST` (+ `POSTGRES_PORT`) | database |
| `DJANGO_MEDIA_ROOT=/…/media` on a **persistent** volume | else avatars + attachments vanish on container rebuild |

### Environment variables — feature toggles (the feature silently won't work)

| Variable | Enables |
|----------|---------|
| `EMAIL_HOST` / `EMAIL_PORT` / `EMAIL_USE_TLS` / `EMAIL_HOST_USER` / `EMAIL_HOST_PASSWORD` / `DEFAULT_FROM_EMAIL` | sending **workspace invites** by email |
| `ACTA_PUBLIC_BASE_URL=https://actaspace.com` | absolute links in invite emails + task links in Telegram |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_BOT_USERNAME` / `TELEGRAM_WEBHOOK_SECRET` | the Telegram notification bot |
| `ACTA_EMBEDDING_URL` / `ACTA_EMBEDDING_MODEL` / `ACTA_EMBEDDING_API` / `ACTA_EMBEDDING_API_KEY` *(optional)* | "this already exists" suggestions — an Ollama host or an OpenAI-compatible gateway (URL ending in `/v1`, key sent as `Bearer`) plus a **multilingual** model (default `bge-m3`). Empty = feature off. After setting it, run `manage.py backfill_embeddings`; see ADR 0034 |
| `ACTA_AI_MODEL` / `ACTA_AI_URL` / `ACTA_AI_API_KEY` / `ACTA_AI_ENABLED` *(optional)* | AI extras in the web UI (TL;DR, discussion summary, create suggestions, search in plain words) through an OpenAI-compatible chat model. Empty model = off; `ACTA_AI_ENABLED=0` is the kill switch; URL and key default to the embedding gateway's. Per-workspace switch in Settings → General; see ADR 0047 |
| `UVICORN_WORKERS` / `DB_POOL_SIZE` *(optional)* | web worker processes (default **3**) and Postgres connections each one may hold (default **10**); see "Workers and database connections" |
| `ACTA_AGENT_SESSION_IDLE_MINUTES` *(optional)* | minutes without a call after which an agent's session is closed (default **120**) |
| `TELEGRAM_DEPLOY_CHAT_ID` *(optional)* | narrows the pre-deploy heads-up to **one** chat; unset = broadcast to every linked account (see "Deploy heads-up") |

"Sign in with Google" is **not** configured via env vars — the Client ID
and Secret are stored in a `SocialApp` row in Django admin. See "One-time"
§6 below.

### One-time per environment

1. `migrate`
2. `compilemessages` (builds the `uk` `.mo`)
3. `collectstatic`
4. `createsuperuser`
5. `setup_scheduled_jobs` (seeds the recurring-job schedules — see below)
6. Create the **Telegram message templates** in `/admin/` (see "One-time" §5)
7. Set **`ACTA_PUBLIC_BASE_URL`** in the prod env (e.g. `https://actaspace.com`).
   `make deploy` then registers the Telegram webhook automatically
   (`telegram_set_webhook`, run on every deploy — see below); no manual step.
   To register by hand: `telegram_set_webhook --base-url https://actaspace.com`.
8. Set up **Google OAuth** — create the `SocialApp` in `/admin/` (see "One-time" §6)

### Deploy heads-up (automatic)

`make deploy` (any branch) first broadcasts a caps **SYSTEM UPDATE
INCOMING** Telegram message to every linked account (`TelegramAccount`,
`enabled=True`), then waits before the disruptive rebuild — so the team can
save in-flight drafts (submitted data survives a restart; unsaved TipTap
text doesn't).

- Wait window: `WAIT` minutes, **default 2**. Tune per run —
  `make deploy WAIT=3` (risky migration) / `make deploy WAIT=1` (quiet
  window). The message ETA is derived from the same var, so they never drift.
- Target: defaults to **all linked accounts**. Set `TELEGRAM_DEPLOY_CHAT_ID`
  to send to a single ops chat / person instead.
- Best-effort: no bot token or nobody linked → it silently no-ops and the
  deploy proceeds (it never blocks on Telegram). Implemented by the
  `notify_deploy` management command.

### Recurring jobs

Run by the **`qcluster`** service (django-q2) — it comes up with the stack;
no crontab. Three daily jobs (auto-archive, attachment GC, cycle
notifications) plus a 10-minute calendar-feed import for calls (ADR 0043)
and a 15-minute job that closes idle agent sessions (ADR 0045),
seeded by `setup_scheduled_jobs` and editable in `/admin/` → Django Q. **Without the `qcluster` service running, done tasks never
auto-archive, orphan files pile up, and cycle start/ending notifications
never fire.** See "Recurring jobs (admin-managed scheduler)" below.

## One-time per environment

These run once when the environment is first provisioned.

### 1. Apply migrations

Every deploy that ships a new migration must run before the new code
serves traffic:

```bash
docker compose exec web python manage.py migrate
```

Migrations are committed with a `!` marker in the subject so they're
easy to spot in `git log` (see `CLAUDE.md` → commit style).

### 2. Compile translations (`.mo` files)

Per ADR 0018, `.po` files are committed but `.mo` files are built at
deploy time:

```bash
docker compose exec web python manage.py compilemessages
```

Re-run after every change to `locale/*/LC_MESSAGES/django.po`.

### 3. Collect static files

If the prod image serves static assets via the app container (or via
the reverse proxy reading from a shared volume):

```bash
docker compose exec web python manage.py collectstatic --noinput
```

### 4. Create the first superuser

```bash
docker compose exec web python manage.py createsuperuser
```

Subsequent users sign in via Google OAuth (ADR 0002) and get added to
workspaces from the admin or via the workspace owner flow.

### 5. Create the Telegram message templates (admin)

The per-kind Telegram DM wording lives in **`TelegramMessageTemplate`**
rows (Django admin → *Telegram message templates*), **not** in code — they
are data. The default body for each kind is now **seeded automatically**:
`docker-entrypoint.sh` runs `python manage.py seed_telegram_templates` on
every start, which creates any missing row (idempotent — admin edits are
preserved). Run it by hand after a DB wipe, or pass `--overwrite` to reset
every row to its default:

```bash
docker compose exec web python manage.py seed_telegram_templates            # create missing
docker compose exec web python manage.py seed_telegram_templates --overwrite # reset all to default
```

For reference, the seeded defaults (also editable in the admin):

| Kind | Body |
|------|------|
| Mention | `💬 <b>{actor}</b> mentioned you\n{task} — {title}\n{quote}` |
| Assigned | `📌 <b>{actor}</b> assigned you a task\n{task} — {title}\n{quote}\n{meta}` |
| Comment | `🗨️ <b>{actor}</b> commented\n{task} — {title}\n{quote}` |
| Status change | `🔄 <b>{actor}</b> moved {status_from} → {status_to}\n{task} — {title}` |
| Priority change | `🎚️ <b>{actor}</b> changed priority {priority_from} → {priority_to}\n{task} — {title}` |
| Due soon | `⏰ <b>{actor}</b> changed the due date\n{task} — {title}\n{due_change}` |
| Project update | `📊 <b>{actor}</b> posted an update · {project}\n{health}\n{quote}` |
| Cycle | `🔁 <b>{cycle}</b>\n{preview}` |

(Use real newlines in the admin textarea, not the literal `\n`.) No template
for *Announcement* is needed — it falls back to a sensible `📣 {title}`
default. Without any rows the bot still works, just in English defaults.

### 6. Set up Google OAuth ("Sign in with Google")

The "Continue with Google" button only appears once a Google `SocialApp`
row exists, so this step is what turns the feature on. The OAuth
credentials are **DB-held in Django admin**, not in env/settings — there
are no `GOOGLE_OAUTH_*` env vars to set despite the historical
placeholders in `.env.example`.

There are two halves: the Google Cloud side (once per Google project) and
the Acta admin side (once per Acta environment).

#### A. Google Cloud — create the OAuth client

Billing is **not** required for OAuth — skip / dismiss any "Start free
trial / add a card" prompt. OAuth clients are free.

1. <https://console.cloud.google.com/> → create a project (e.g. `Acta`).
   Don't go through the `/freetrial/` billing flow.
2. **APIs & Services → OAuth consent screen** (newer console labels this
   **Google Auth Platform**). Configure it once:
   - **App name:** `Acta`, support + developer contact emails.
   - **Audience / User type:** **External**.
3. **Audience** tab → note the **Publishing status**:
   - **Testing** (default): only emails listed under **Test users** can
     sign in. Add every Google account that needs access via
     **+ Add users**, or click **Publish app** to open it to anyone.
     A testing/unverified app shows a Google interstitial — the user
     clicks *Advanced → Go to Acta* to proceed.
   - **In production**: any Google account is allowed.
4. **Clients → Create OAuth client**:
   - **Application type:** Web application.
   - **Authorized redirect URIs** → add one per environment:
     - `https://actaspace.com/accounts/google/login/callback/`
     - `http://localhost:8001/accounts/google/login/callback/` (dev)
     - The trailing slash and the exact `/accounts/google/login/callback/`
       path matter — that's the route allauth exposes.
   - **Authorized JavaScript origins:** leave empty. We use the
     server-side redirect flow, not the browser JS flow.
5. After **Create**, open the client under **Clients** to read its
   **Client ID** and **Client secret** (the "Download JSON" button is
   optional and sometimes a no-op — the two values are all we need).

#### B. Acta admin — create the SocialApp

6. Admin → **Sites** (`django.contrib.sites`): set the `SITE_ID = 1` row's
   domain to the real host (`actaspace.com` on prod). allauth filters
   `SocialApp`s by the current Site, so this must match.
7. Admin → **Social applications → Add**:
   - **Provider:** Google
   - **Name:** `Google` (any label)
   - **Client id:** from step 5
   - **Secret key:** from step 5 (leave **Key** empty)
   - **Sites:** move the `SITE_ID = 1` site into *Chosen sites* — without
     this the button stays hidden.
8. Save. Reload `/accounts/login/` — the "Continue with Google" button
   now renders.

Behaviour (see ADR 0002 update): an existing account logs in when its
verified Google email matches; a brand-new account is created via Google
only when an active workspace invite for that exact email is in flight.

## Workers and database connections

`web` runs **3 Uvicorn workers** by default (`UVICORN_WORKERS`). One
worker is one Python process and one GIL, so with a single worker one
person opening All Tasks stalled the whole app for everyone else: three
All Tasks loads at once took 22–24 s each and Inbox answered in up to
1.1 s. With three workers the same three loads take 2.6–3.4 s and Inbox
stays under 0.6 s (bench, 4-core box, 2026-12-15). Each worker is a full
Django process of ~300–400 MB RSS, so check the VM's free memory before
raising it:

```bash
docker stats --no-stream acta.web       # MEM USAGE across all workers
free -m
```

More workers than heavy requests does not buy much on a 4-core box:
Uvicorn's workers share one listening socket and the kernel does not
balance it, so two heavy pages can land on the same worker. The real fix
for the heavy page is making All Tasks cheaper to render (plan stream S6).

**Connection pool.** Every worker keeps a psycopg pool (Django 5.1's
built-in `OPTIONS["pool"]`, see `postgres_pool_options` in
`acta/settings/base.py`) of at most `DB_POOL_SIZE` connections, default
10, at least 2 kept open. A request borrows a connection and hands it
back when it finishes; open SSE streams hold none. A request that finds
the pool empty waits up to `DB_POOL_TIMEOUT` seconds (default 10) and
then fails with `PoolTimeout`, so the worst case is a slow page, never
Postgres refusing connections for everyone. `CONN_MAX_AGE` stays 0 and
`CONN_HEALTH_CHECKS` is on, so a connection killed by a Postgres restart
is replaced on checkout. `qcluster` runs with `DB_POOL_SIZE=0` because
django-q forks its workers and a pool does not survive a fork.

**Budget.** Postgres runs with `max_connections=100` (it was 300 while
every open SSE tab pinned a connection):

| Who | Connections at most |
|---|---|
| `web`: `UVICORN_WORKERS` × `DB_POOL_SIZE` | 3 × 10 = 30 |
| `qcluster`: sentinel, pusher, monitor, 2 workers | ≈ 5 |
| `manage.py`, backups, `psql`, the stdio MCP server | ≈ 10 |

Raise `max_connections` in `docker-compose.yml` together with workers ×
pool, never on its own. To see who holds what:

```bash
docker compose exec -T db psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c \
  "SELECT application_name, state, count(*) FROM pg_stat_activity
   WHERE backend_type = 'client backend' GROUP BY 1, 2 ORDER BY 3 DESC"
```

**On deploy:** changing `max_connections` recreates the `db` container,
so the first deploy with this setting restarts Postgres (a few seconds of
500s while `web` reconnects).

## Redis

A third service (`acta.redis`), added because two things in the app
assumed there is exactly one web process and neither said so:

* **SSE fan-out.** `send_event` hands an event to the listeners held by
  the process that wrote it. Anything written elsewhere — a qcluster
  job, a `manage.py` command — reached the event table but no open
  browser, and clients only saw it on their next reconnect. With Redis
  the event is published and every process delivers it to its own
  listeners.
* **SSE event history.** The events a reconnecting browser replays by
  `Last-Event-ID` live in one Redis Stream per channel (database 2,
  keys `acta:sse:<channel>`), trimmed to 24 h. Before, they were rows in
  Postgres, several writes per change, and every open tab held a
  Postgres connection to read them. See ADR 0015, amendment 2026-12-15.
* **The shared cache.** With no `CACHES` setting Django uses per-process
  memory, and the MCP rate limiter counts requests in it
  (`apps/mcp/auth.py`). Each worker, and the stdio MCP server, had a
  bucket of its own — so the ceiling was silently multiplied. It is one
  counter now.

**It holds nothing that cannot be rebuilt**, so it runs with persistence
off (`--save "" --appendonly no`) and is not part of the backup story.
Losing it costs a minute of rate-limit history and the SSE replay
history: a tab that reconnects after a Redis restart gets `stream-reset`
and refetches its page once. The `maxmemory` LRU policy can evict an idle
channel's history the same way, with the same harmless result.

All three uses are opt-in on `REDIS_URL`. Leave it empty and the app
behaves exactly as it did before: events go to the Postgres tables,
which is correct for a single web worker, wrong for two, and is what the
test suite runs with. Open streams hold no Postgres connection either
way.

**On deploy:** `make deploy` runs `docker compose up -d --build` with no
service argument, which builds both images and brings the new `redis`
service up — nothing extra to do. Rebuilding by hand is the trap: the
`redis` package is new in `requirements/base.txt`, and `web` and
`qcluster` build separately, so `build web` alone leaves the cluster
crash-looping on an `ImportError` from `django_eventstream`.

```bash
docker compose exec -T redis redis-cli ping      # PONG
docker compose exec -T redis redis-cli info keyspace
```

## Recurring jobs (admin-managed scheduler)

Recurring maintenance runs through **django-q2**, not host crontab. A
single **`qcluster`** process (its own compose service) polls the database
— which doubles as the broker — every 2 seconds (`Q_CLUSTER["poll"]`; the
default 0.2 s was five idle queries a second) and runs each schedule.
(Redis is in the stack, but not for this: it runs without persistence,
and a queued notification must survive a Redis restart, so django-q keeps
the durable ORM broker. See *Redis* below.) Schedules are **editable in the admin** (`/admin/` → *Django Q*
→ *Scheduled tasks*): change the time, disable a job, or run it now,
without SSH.

Seed the default daily schedules once per environment:

```bash
docker compose exec -T web python manage.py setup_scheduled_jobs
```

It's idempotent and only creates *missing* schedules, so re-running it on
each deploy never overwrites a time you've since edited in the admin. The
`qcluster` service comes up with the stack (`docker compose up -d`); on a
fresh deploy it restarts until `web` has applied migrations.

Each job is a callable in `apps/common/scheduled.py` wrapping a management
command — you can still run any of them by hand (e.g. with `--dry-run`).

### archive stale done tasks (~03:30 daily)

Archives every `done` task whose `updated_at` is older than the
per-workspace `Workspace.auto_archive_done_after_days` threshold (default
30 days; NULL per-workspace disables it). Idempotent. Emits
`system.task.archived` activity events with `actor=None`. The first run
processes the whole backlog of stale done rows — `--dry-run` first to see
the batch size; `--workspace <slug>` scopes to one workspace.

### prune event stream (~04:15 daily)

`django_eventstream` persists every SSE broadcast so a reconnecting
browser can replay what it missed. Nothing read those rows after the
reconnect window, and nothing deleted them, so the table only grew.
This drops events older than a week.

The window was generous because the browser ignored `stream-reset` — the
answer the server gives when a client's last seen id has been pruned —
so a tab whose history had aged out sat silently stale until someone
reloaded it. The client handles it now: it refetches the page and says
so, once, until the stream proves it is delivering again. The week is
therefore a comfort rather than a load-bearing margin, and can come down
if the table ever becomes a cost. Flags: `--dry-run`,
`--older-than-days N`.

### gc orphan attachments (~04:00 daily)

Inline editor images are uploaded the instant they're pasted — before the
text is saved — so they linger if the user removes the image or abandons
the modal. This deletes inline images older than a grace window (default
24h) whose serve URL no longer appears in any description/comment body
(the `post_delete` signal drops the blob too). File attachments
(`kind=file`) are never touched. Flags: `--dry-run`, `--older-than-hours N`.

### notify cycle events (~06:00 daily)

For every cadence-running workspace, materializes the rolling cycle windows
(same `ensure_cycles` the web uses — so it also auto-rolls) and fans out
"Cycle N started" / "Cycle N ends tomorrow — M open" notifications.
Idempotent (the `Cycle` row stamps `start_notified_at` /
`end_notified_at`). Flags: `--dry-run`, `--workspace <slug>`.

### close idle agent sessions (every 15 minutes)

Marks agent sessions done once they have had no MCP call for
`ACTA_AGENT_SESSION_IDLE_MINUTES` (default 120), so the Agents page shows
what is really running. Harmless to run by hand at any time.

### write ai project updates (every 15 minutes)

Publishes the project updates Acta's AI writes (ADR 0009 amendment,
`apps/ai/project_updates.py`): the weekly update of each active project
once the weekly slot has passed (default Friday 16:00 Kyiv time), milestone
updates when a milestone closes, misses its date or its forecast slips,
and the workspace's five-line round-up. Does nothing without a chat model
(`ACTA_AI_MODEL`) or with `ACTA_AI_UPDATES_ENABLED=0`; a failing model only
delays the updates to a later run. Writes `ACTA_AI_CONCURRENCY` projects at
once with the model's thinking off; a run that runs out of its few minutes
queues the next one at once instead of waiting 15 minutes, and the run that
writes the round-up queues the email. To write everything now and send the
email if it is due: `python manage.py write_ai_updates` (no time limit).
Repeats are harmless: one weekly update per project and week, one round-up
and one email per workspace and week, also when two runs overlap.

### send weekly update emails (every 15 minutes)

After the weekly slot, emails each workspace's week of project updates to
the people who turned it on in their account settings: one email per
person, once per week (`UpdateDigest`). Waits for the AI round-up, or two
hours past the slot without AI. Needs working SMTP (`EMAIL_HOST_USER`,
`EMAIL_HOST_PASSWORD`, `DEFAULT_FROM_EMAIL`) and `ACTA_PUBLIC_BASE_URL` for
the links.

By hand (on the VM: `docker compose exec web python manage.py ...`):

```bash
# print what one person would get this week, send nothing
python manage.py send_update_digest --workspace ksu24 --to vox --dry-run
# send this week's email to one person (or an address) right now, any day
python manage.py send_update_digest --workspace ksu24 --to vox
# the real weekly send to everyone who opted in (once per week)
python manage.py send_update_digest --workspace ksu24 --all
```

### Future hooks

When these subsystems land they will need their own scheduled jobs —
listed here so the runbook covers the full picture:

- **Inactive-workspace cleanup** — none planned yet.
- **Off-site backup sync** — local backups under `/var/backups/acta`
  are produced today by `make backup-prerelease` (auto-called from
  `make deploy`) and the cron-ready `make backup-daily`; an external
  copy to off-host storage (R2 / second VM) is the next step. See
  the Backups section below.

## Backups

`actaspace.com` runs a single Postgres + a single media volume on one
VM. A precious-data instance with no replication needs two things from
its backup pipeline: every deploy gets a pre-image to roll back to, and
*something* takes a daily snapshot independent of when deploys happen.
Both are wrapped in `scripts/backup.sh` and exposed as Make targets.

The linear step-by-step for cutting a release (including the first-time
strap-in for this pipeline) lives in
[`release-playbook.md`](release-playbook.md); this section documents
the layout + restore mechanics the playbook leans on.

### Layout

```
$ACTA_BACKUP_DIR (default /var/backups/acta)
├── pre-deploy/                 -- created by `make deploy` (and ad-hoc)
│   └── 20260531-180000-ac2657a/
│       ├── db.dump             -- pg_dump custom format (pg_restore -j)
│       ├── media.tar.zst       -- only when MODE=full (master deploys)
│       └── manifest.json       -- git_sha / target_sha / migrations / sizes
├── daily/                      -- created by `make backup-daily`
│   └── 20260531-040000-ac2657a/   (db.dump + manifest only)
└── restore-safety/             -- auto-created by `make restore`
    └── …                       -- snapshot of state *before* a restore
```

Retention defaults: `pre-deploy/` keeps 14 bundles, `daily/` keeps 7,
`restore-safety/` keeps 5. Each bundle is a single self-contained
folder, so pruning is `rm -rf` on the oldest directory — no manifest
bookkeeping. The script enforces retention per tag at the end of each
run.

`manifest.json` captures `git_sha` (current commit), `target_sha` (the
commit the deploy is about to roll forward to, when called from
`make deploy`), `applied_migrations` (the `[X]` entries from
`showmigrations --plan`), the dump's bytes and the pg version. Use it
to answer "which release does this snapshot match?" when picking a
restore point.

### Pre-deploy snapshot (automatic)

`make deploy` calls `make backup-prerelease` *before* `git fetch` and
*before* the new image rolls out:

- `BRANCH=master` → MODE=full (DB + media), retention 14.
- `BRANCH=dev` or anything else → MODE=db-only, retention 7. Dev
  deploys are frequent and gating-only; media drift is rare and not
  worth a 14× tarball cost.

A failed backup aborts the deploy. To bypass in an emergency:
`SKIP_BACKUP=1 make deploy` — leaves no rollback target, use only when
the current state is already broken.

### Daily snapshot (cron)

Add to root's crontab on the prod VM (path-agnostic via absolute
working dir):

```cron
0 4 * * *  cd /opt/acta && /usr/bin/make backup-daily >> /var/log/acta-backup.log 2>&1
```

DB-only; 04:00 UTC sits before working hours in Europe/Kyiv. If a daily
ever fails, the next pre-deploy snapshot still covers most of the
ground — but check the log.

### Restore drill

`make restore FROM=/var/backups/acta/pre-deploy/<bundle>` runs the
restore script, which:

1. Prints the manifest summary.
2. Asks the operator to type `i-understand` (skip with
   `--yes-i-am-sure` for non-interactive runs).
3. Takes a *safety snapshot* of the live DB (and media, if the bundle
   is full) into `restore-safety/`, so the restore itself is reversible.
4. Stops `web` + `qcluster`, runs `pg_restore --clean --if-exists`,
   replaces media volume contents (full mode only), restarts the
   services.

Drill this on a local copy of a recent prod bundle at least monthly:
`scp prod:/var/backups/acta/pre-deploy/<bundle> ./drill/` →
`make restore FROM=./drill/<bundle>` in the local stack. A backup you
haven't restored isn't a backup.

### Off-site (open)

Local backups don't survive the VM dying. The current pipeline produces
files an off-site sync job (rsync to a second host, rclone to R2) can
pick up — the sync itself isn't wired yet. Tracked in TODOs.

## Per-release checklist

For each deploy:

1. `git pull` / image rebuild on the host.
2. `make build-front` (or `make build-js && make build-css`) — rebuild
   the description-editor bundle and the Tailwind stylesheet from
   their sources. The committed artefacts (`static/js/*.bundle.js` and
   `static/css/main.bundle.css`) are required by the templates; skip
   this and the page renders unstyled.
3. `docker compose exec web python manage.py migrate` (no-op if no
   new migrations).
4. `docker compose exec web python manage.py compilemessages` (if any
   `.po` changed).
5. `docker compose exec web python manage.py collectstatic --noinput`
   (if static files changed).
6. Restart the `web` container so uvicorn picks up the new code.
7. Tail logs for the first minute to confirm SSE streams reconnect
   cleanly and no migration deadlock occurred.

## Health checks

- **App**: `GET /healthz/` (TBD — not implemented yet).
- **SSE**: `curl -N https://<host>/sse/workspace/<id>/` should keep
  the connection open. ADR 0015 forbids Gunicorn precisely because
  sync workers fail this check.
- **DB**: standard Postgres health (managed-service dashboard or
  `pg_isready` on a sibling container).

## Performance bench

A reproducible bench for the UI speed-up work. Every change that claims
to make Acta faster attaches its before/after report from this bench.
It never runs against production: `seed_perf` refuses the prod settings
module, and the bench settings (`acta/settings/bench.py`) must never be
deployed.

### What it measures

| Script | Measures |
|---|---|
| `manage.py seed_perf` | Seeds workspace `perf`: 5 projects × 600 tasks, 8 members (`perf-1` … `perf-8`, password `perf`), 12 labels, comments, activity log, 200 inbox notifications. Deterministic and idempotent; `--reset` rebuilds |
| `scripts/perf/bench_server.py` | In-process server time, DB time, query count and HTML size (raw and gzip) for All Tasks (table / kanban / list), the project board and table, task detail, My Work and Inbox, plus one inline status change |
| `scripts/perf/bench_load.py` | Inbox latency idle and while three All Tasks requests render at once, on a live Uvicorn |
| `scripts/perf/bench_sse.py` | Postgres client connections before, while and after N open SSE tabs (`pg_stat_activity`) |
| `scripts/perf/bench_browser.js` | Chromium via Playwright: TTFB, DOMContentLoaded, load, DOM nodes, long tasks and total blocking time per page; row-checkbox and select-all input-to-paint latency on All Tasks; click-to-paint of sidebar and task-modal navigation (fast click and after a 300 ms aim) and the page requests sent by sweeping the pointer over the sidebar (`--nav-runs`) |
| `scripts/perf/run.py` | Runs all of the above and prints one Markdown report, headline metrics first, next to the December 2026 audit baseline |

The bench settings are production-like where it matters for the
numbers: `DEBUG = False`, cached template loader, `CONN_MAX_AGE = 0`.
They serve static files through WhiteNoise's finders, so no
`collectstatic` is needed, and use plain-HTTP cookies.

### Running it

Full run (with the browser) from a host virtualenv against the dev
Postgres and Redis of the compose stack:

```bash
npm i --no-save playwright && npx playwright install chromium   # once
DJANGO_SETTINGS_MODULE=acta.settings.bench POSTGRES_PORT=5433 \
  REDIS_URL=redis://localhost:6379/0 \
  python scripts/perf/run.py --json perf.json
```

`run.py` seeds the data if needed, starts its own Uvicorn on port 8765
(`--workers N` to compare worker counts, default `UVICORN_WORKERS` or
1), runs every bench and stops the server. The bench settings leave the
connection pool off so runs stay comparable with earlier reports; add
`DB_POOL_SIZE=10 … --workers 3` to measure the production setup. The
concurrency bench also reports Postgres backends idle and at peak. A full run takes about four
minutes on a 4-core machine. Without Node or Playwright the browser
part is skipped with a warning.

Server, concurrency and SSE parts inside the web container:

```bash
make bench
```

Useful flags: `--skip-seed`, `--skip-server`, `--skip-load`,
`--skip-sse`, `--skip-browser`, `--url http://host:port` to measure an
already running server, `--runs` / `--browser-runs` for more samples.
Each script also runs on its own; see its docstring.

### Reading the numbers

Absolute times depend on the CPU: the reference machine for the audit
and the first bench run was a 4-core 2.1 GHz Xeon. Compare before/after
runs from the same machine, and compare sizes, query counts, DOM nodes
and connection counts across machines. Click latency is Chromium's
Event Timing duration (input to next paint), which only reports
interactions of 16 ms or more, so a fast click shows as `< 16 ms`.

## Local-first sync spike (PowerSync)

Dev only, see `docs/decisions/0040-local-first-sync.md`. Nothing here runs
in production, and production Postgres keeps `wal_level = replica` until
the owner decides otherwise.

One-time setup:

```bash
# 1. Signing key for sync tokens, plus passwords for the two PowerSync roles
python manage.py powersync_keygen >> .env      # POWERSYNC_JWT_PRIVATE_KEY=...
echo "POWERSYNC_SOURCE_PASSWORD=$(openssl rand -hex 16)" >> .env
echo "POWERSYNC_STORAGE_PASSWORD=$(openssl rand -hex 16)" >> .env

# 2. Restart Postgres with logical WAL (the overlay sets it)
docker compose -f docker-compose.yml -f docker-compose.dev.yml \
  -f docker-compose.powersync.yml up -d db web

# 3. Replication role, publication and storage database
docker compose exec -T db psql -U acta -d acta \
  -v ps_password="'$POWERSYNC_SOURCE_PASSWORD'" \
  -v storage_password="'$POWERSYNC_STORAGE_PASSWORD'" < powersync/init-source.sql

# 4. Start PowerSync
docker compose -f docker-compose.yml -f docker-compose.dev.yml \
  -f docker-compose.powersync.yml up -d powersync
```

PowerSync stops replicating on any error in `powersync/sync-config.yaml`,
so check `docker logs acta.powersync` after every edit. Compare ids with
`CAST(auth.user_id() AS INTEGER)`, never key a stream by task, and never
add a table holding secrets to the publication: PowerSync copies whole
rows into its storage. Compact the bucket storage after large imports:

```bash
docker compose exec powersync node service/lib/entry.js \
  --rust-addon rust/open_edition_js_entrypoint.node compact
```

The bench (needs `seed_perf` data, Django on :8765 with the key set,
PowerSync on :8080):

```bash
DJANGO_SETTINGS_MODULE=acta.settings.bench POSTGRES_PORT=5433 \
  python scripts/perf/bench_sync.py --json sync.json
```

It reports first-sync time and size, how fast a status change made
through DRF reaches another user's stream, the same for a 500-task bulk
change, what an outsider and a removed member receive, and the Postgres
connections PowerSync holds with 0 and 10 clients. It creates two
throwaway users (`sync-outsider`, `sync-joiner`) and API tokens named
`bench_sync`, and deletes them at the end.

### Local-first All Tasks (S8 prototype)

With the spike stack above running, All Tasks can read its table from the
browser's synced database instead of the server (ADR 0042). It is opt-in
per browser: `?beta=1` on All Tasks sets the `acta_local_first` cookie,
`?beta=0` clears it. Without `POWERSYNC_JWT_PRIVATE_KEY` the switch is
ignored. Only the table view reads locally; kanban, list and plan stay on
the server.

The browser bundle and PowerSync's worker and WebAssembly are not
committed (about 4 MB of binaries). The Docker image builds them; a
checkout that runs Django outside Docker builds them once:

```bash
npm ci && npm run build:js:local
```

Databases set up for the S7 spike need the people table published too:

```bash
docker compose exec -T db psql -U acta -d acta <<'SQL'
GRANT SELECT ON accounts_publicprofile TO powersync_role;
ALTER PUBLICATION powersync ADD TABLE accounts_publicprofile;
SQL
docker restart acta.powersync
```

Bench, server table against local table on the same page (needs
`seed_perf` data, a session cookie for the viewer and an API token of
another member):

```bash
node scripts/perf/bench_local_first.js --url http://127.0.0.1:8765 \
  --workspace perf --session <sessionid> --token <api token> --runs 5 --cold
```
