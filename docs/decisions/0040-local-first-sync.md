# 0040 — Local-first sync: PowerSync, writes stay in Django

**Status:** proposed · 2026-12-15 (spike S7 of the UI speed-up plan; the
go/no-go for a local-first All Tasks is taken after the S8 prototype)

## Context

All Tasks renders every row on the server: 13.8 MB of HTML and 88k DOM
nodes for 3,000 tasks, 12 s to DOMContentLoaded on the bench (see the S0
baseline). ADR 0039 (S6) attacks that with a JSON model and real
virtualisation. Phase 3 of the plan asks whether we should go one step
further: keep the workspace's tasks in a database inside the browser,
render lists from it with no server round trip, and receive other people's
changes as a stream.

That needs a sync engine. Two candidates were on the table:

- **PowerSync**: replicates Postgres through logical replication into its
  own bucket storage, streams per-user "buckets" to the client SDK, which
  keeps them in SQLite (IndexedDB/OPFS in the browser). Writes are not its
  business: the client queues them and the app uploads them to its own
  backend.
- **Zero** (Rocicorp): also replicates Postgres; reads are ZQL queries the
  server must approve, writes are "mutators" that run optimistically on the
  client and again on the server through a push endpoint.

The hard constraints come from earlier ADRs: every write goes through
Django so that `log_event()` records `actor = request.user` (ADR 0011),
status transitions and required fields are checked in one place
(`apps/tasks/transitions.py`), and notifications and Telegram fan-out keep
working.

## What the spike built

All of it is behind configuration and changes nothing for current users.

- `apps/sync`: `GET /api/v1/sync/token/` signs a 5-minute Ed25519 JWT
  (`sub` = user id, `aud` = `powersync`) for the signed-in user;
  `GET /api/v1/sync/jwks.json` publishes the public key. Both answer 404
  while `POWERSYNC_JWT_PRIVATE_KEY` is empty. `manage.py powersync_keygen`
  prints a key.
- `powersync/`: service config, sync streams and the one-off SQL that
  creates the replication role, the publication and the storage database.
- `docker-compose.powersync.yml`: dev overlay that turns on logical WAL
  and runs the service next to Postgres.
- `scripts/perf/bench_sync.py`: a client of PowerSync's raw HTTP sync
  protocol (the same requests the SDK makes), measuring what is below.

Writes were not re-implemented. The bench changes tasks through the
existing `PATCH /api/v1/tasks/<id>/` and `PATCH /api/v1/tasks/bulk/`, which
is exactly what a PowerSync client's upload handler would call.

## Measurements

Local machine (4 cores, 2.1 GHz), everything on localhost, PowerSync
1.31.1 with Postgres bucket storage on the same Postgres 16 server.
Raw results: `perf/s7-sync-3k.json` and `perf/s7-sync-33k.json` in the
project files.

| Measurement | 3,000 tasks (bench) | 33,000 tasks (10×) |
|---|---|---|
| First sync, time to a complete checkpoint | 0.17–0.25 s | 1.6–1.75 s |
| First sync, bytes (gzip / plain) | 466 KB / 3.5 MB | 4.7 MB / 34.7 MB |
| Buckets per user | 18 | 36 |
| Status change: DRF PATCH round trip (median) | 105–125 ms | 110 ms |
| Status change: seen in another user's stream, from send (median / max) | 74–95 ms / 111 ms | 93 ms / 105 ms |
| Bulk PATCH of 500 tasks: API / all rows at the other user | 6.0 s / 1.9 s | 5.95 s / 1.9 s |
| New member: rows arrive after the membership row is written | 36–51 ms | 46 ms |
| Removed member: buckets dropped after the row is deleted | 34–45 ms | 34 ms |
| Outsider (no membership) | 0 rows, 0 buckets | 0 rows, 0 buckets |
| Postgres connections, 0 vs 10 connected clients | same (≈1–3 replication + 8–14 storage) | same |
| Initial replication of the whole database | — | 12 s |
| PowerSync memory | — | 285 MiB |

For comparison, today a single All Tasks load is 642 KB gzip and 3 s of
server time, every time, and every open tab pins one Postgres connection.
With sync, the 466 KB is paid once per browser; after that a change costs
about 1 KB and arrives within ~100 ms, and connections do not grow with
tabs.

The bulk row shows a pre-existing problem, not a sync one: rows were
committed and replicated after ~1.9 s, the HTTP response came after
6 s. The remaining 4 s is post-commit work in the bulk endpoint, worth a
look by S4/S6.

## Findings that shape the design

1. **`auth.user_id()` is text, our ids are bigint.** A stream filtered
   with `user_id = auth.user_id()` compiles, runs and silently returns
   zero buckets. Every comparison needs `CAST(auth.user_id() AS INTEGER)`.
2. **A stream makes one bucket per distinct value of its partition key,
   which is always a column of the synced table.** The obvious rule for
   `tasks_task_labels` (join through `tasks_task` to the membership) keys
   on the task, i.e. 3,000 buckets, and the sync fails with
   `PSYNC_S2305 Too many parameter query results (limit of 1000)`.
   Keying it through `labels_label` instead (labels belong to one
   workspace) gives one bucket per label. Every future per-task table
   (comments, reactions, attachments, links) needs the same treatment:
   route it through a column that is per project or per workspace, or
   denormalise one onto it. Buckets per user today = 1 + projects + labels;
   KSU24 is far from 1,000, but labels count against it.
3. **PowerSync copies whole source rows into its storage.** The initial
   snapshot is `SELECT *`, and `powersync.current_data` keeps the full
   row for re-evaluation, whatever the streams select. With
   `accounts_user` in the publication, all 8 password hashes were found
   in the storage database. A publication column list does not help: the
   snapshot then fails on the column-level grant. So `accounts_user` is
   left out, and people need a projection table without secrets
   (id, name, avatar) before S8. Rule: **nothing secret in a published
   table.** (Task descriptions are copied too; the storage database is as
   trusted as the main one, so that is fine, but it must be backed up and
   secured like it.)
4. **A sync config error stops replication.** An unqualified column in a
   join was a fatal error at startup, and the service served nothing.
   Validate the config in CI (start the image against a throwaway
   Postgres) before it ever reaches a server.
5. **Logical WAL costs disk when the consumer is down.** PowerSync holds
   one replication slot (two while a new config re-replicates). If the
   service stops, Postgres keeps WAL for it indefinitely. Production needs
   `max_slot_wal_keep_size` set alongside `wal_level = logical`, and an
   alert on slot lag.
6. **Bucket storage grows until compacted.** After the 33k seed the
   storage database was 146 MB against 99 MB of source data, and an
   uncompacted first sync was 62 MB instead of 35 MB plain. `compact` has
   to run on a schedule.

## Why not Zero

Zero was evaluated from its documentation; its image could not be pulled
in the spike environment (registry quota), so there are no Zero numbers.

- Writes run as server mutators behind a push endpoint that `zero-cache`
  calls. The helpers that implement that protocol are TypeScript only;
  the docs say it can be implemented in other languages but that this
  "will be documented in the future". Acta would need either a Python
  re-implementation of an undocumented protocol, or a Node service whose
  mutators write to Postgres directly, around `log_event()`, the
  transition rules and notifications, or call back into Django and lose
  the point.
- Reads are ZQL queries approved by server-side query definitions, again
  TypeScript. Membership rules would live in a second language next to
  Django's.

PowerSync needs none of that: membership is SQL in `sync-config.yaml`,
the token is three claims Django already knows, and writes use the API we
have. The service is Apache-2.0 (Open Edition) and self-hosts as one
container plus a database on the Postgres we already run.

## Decision

- If phase 3 goes ahead, the engine is **PowerSync**, self-hosted, with
  Postgres bucket storage in a separate database on the existing server.
- **Writes stay in Django.** The client's upload handler calls the
  existing DRF endpoints (`apps/tasks/views.py`, the bulk endpoint of
  ADR 0012). PowerSync's own write path is not used. ADR 0011 holds
  unchanged.
- **Auth**: Django issues 5-minute Ed25519 JWTs from the session
  (`apps/sync`), PowerSync verifies them against Django's JWKS. Tokens
  carry only the user id; membership is evaluated by the streams at sync
  time, so removing a member revokes data within a checkpoint (~40 ms
  measured), not at token expiry.
- **Sync rule**: a user gets every row of every workspace they are a
  member of, matching Django's access model. Streams are keyed by
  workspace, project or label, never by task.
- **Not synced**: task descriptions (loaded on open), the activity log,
  comments for now, and `accounts_user` until a secret-free projection
  table exists.

## Before production (owner's decisions, none taken here)

- `wal_level = logical` on the production Postgres: a config change plus
  a restart (a short outage), no data change. Set
  `max_slot_wal_keep_size` in the same change.
- A production PowerSync container, its storage database in backups, and
  a scheduled `compact`.
- The people projection table (a migration) and a CI check of
  `sync-config.yaml`.

## Consequences

- One more long-running service and one more database to operate and back
  up, in exchange for lists that render from local data and for live
  updates that no longer pin a Django thread and a Postgres connection per
  tab.
- S8 builds the All Tasks island on top of this: PowerSync web SDK,
  `?beta=1`, reads from local SQLite, writes through DRF, compared against
  S6 on the same bench. Done in ADR 0042, which also adds the people
  projection table (`accounts_publicprofile`).
