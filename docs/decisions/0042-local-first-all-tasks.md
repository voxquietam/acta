# 0042 — Local-first All Tasks prototype

**Status:** prototype · 2026-12-15 (stream S8 of the UI speed-up plan;
behind `?beta=1`, off unless the browser opts in. Whether to go further
is the owner's call, see "What it would take to keep it".)

## Context

ADR 0040 chose PowerSync for a local-first phase and measured the sync
engine on its own. ADR 0039 (S6) had in the meantime moved the task table
to a JSON model: the server sends a columnar rows payload
(`apps/web/task_rows.py`), the browser keeps the rows as data and renders
only the window in view (`static_src/js/task_surface.js`,
`task_table.js`, `lib/tasks-model.js`).

S8 asks: is All Tasks noticeably better when its rows come from a
database inside the browser instead of from the server? The plan called
for a separate front-end package with its own framework. S6 made that
unnecessary: the renderer, filters, sort, selection and live patching
already run on a payload, so the prototype only has to produce the same
payload from local data.

## Decision

**Same table, different row source.** The table shell marks its body
`data-vtable-source="local"`. `TaskSurface.load()` then asks
`window.ActaLocalSource` for the payload instead of fetching
`?panel=rows`; everything after that (decode, matcher, sort, window,
selection, inline edits) is S6's code, unchanged.

**`static_src/js/local_first.js`** (built to
`static/js/local_first.bundle.js`, an ES module) opens a PowerSync
database per signed-in user (`acta-<user id>.sqlite`, OPFS) and builds the
payload of `build_payload` from it: the same columns, lookup tables and
URL templates. The constant part of the payload (columns, months, avatar
URL) and the URL shapes come from the server
(`apps/sync/local_first.py:client_config`), built from `build_payload`
over an empty queryset, so the two cannot drift. Verified: on 2,376 and
23,638 visible tasks every field of every record matches the server's,
and the visible set is identical.

**Changes arrive row by row.** SQLite triggers on `tasks_task` and
`tasks_task_labels` (the SDK's trigger manager) name the tasks a sync
batch touched; only those are read back and handed to the table's
existing `apply()`. A change to a lookup table (a person, label or project
renamed) re-reads the workspace and reloads the table. Server events
(SSE) no longer cause a request: the stream carries the same change.

**Writes stay in Django.** Inline edits keep posting to the existing
endpoints with S4's optimistic paint; the changed row comes back through
the stream. Nothing is written to the local database, so ADR 0011
(actor = `request.user`) holds unchanged.

**A snapshot paints before SQLite opens.** Opening the database and
reading a cold workspace costs 0.3–0.5 s at 3,000 tasks and 1–3 s at
30,000 on the bench machine. The last payload per user and workspace is
kept in IndexedDB; a reload paints from it at once, then the first
database read patches whatever changed meanwhile. In the same tab
(htmx swaps) the in-memory model is reused.

**People are synced through `accounts_publicprofile`** (migration
`accounts.0010`), a projection of the user without secrets — display
name, username, avatar colour and version, active flag — kept current by
a `post_save` signal that writes only when a visible field changed
(sign-ins do not touch the published table). `accounts_user` stays out
of the publication (ADR 0040, finding 3). One bucket per colleague.

**Opt-in per browser.** `?beta=1` sets the `acta_local_first` cookie,
`?beta=0` clears it; HTMX partials and filter swaps keep the mode
because they carry the cookie. Ignored while sync is not configured.

**Sign-out wipes the device copy** (database and snapshots) from any tab
that has loaded the module.

**Assets are built, not committed.** `npm run build:js:local` bundles the
module and copies PowerSync's pre-built worker and WebAssembly
(`static/local_first/worker/`, encrypted SQLite builds and source maps
left out). The Docker frontend stage runs it. First visit downloads about
740 KB gzip (module 173 KB, worker 26 KB, SQLite 520 KB), cached after.

## Measurements

Bench: `scripts/perf/bench_local_first.js`, one Chromium profile, same
machine (4 cores, 2.1 GHz), Django bench settings with three workers,
PowerSync 1.31.1, SDK `@powersync/web` 2.7.2. Medians of 5 runs; S6 is
the server-fed table on the same page (`?beta=0`). Raw results:
`perf/s8-local-first-3k.json` and `perf/s8-local-first-30k.json` in the
project files.

| | 3,000 tasks: S6 | 3,000: local | 30,000 tasks: S6 | 30,000: local |
|---|---|---|---|---|
| Reload, rows on screen | 252 ms | 191 ms | 1,146 ms | 344 ms |
| Sidebar click Inbox → All Tasks, rows on screen | 361 ms | 246 ms | 1,134 ms | 374 ms |
| Another user's status change, seen in the table | 176 ms | 165 ms | 160 ms | 258 ms |
| First visit on a new device (sync included) | — | 4.3 s | — | 5.8 s |

Measured on `perf/optimization` at eb96976.
The first-visit rows sync every workspace of the user: 33,000 tasks in
both cases (the bench user belongs to both workspaces). Without the
snapshot a reload paints in 0.65–1.0 s (3,000) and 1.2–3.3 s (30,000),
slower than S6 at the small size: the snapshot is what makes the warm
path fast. The SDK's default storage (IndexedDB) read the 3,000-task
table in ~400 ms; OPFS (`vfs: "auto"`) reads it in ~50 ms once warm.

What the numbers say:

- At the bench size (3,000 tasks) local-first wins about 60 ms on a
  reload and 115 ms on navigation. The rest of the time is the page shell
  (filter sidebar with facet counts, server-rendered), which this
  prototype does not touch.
- At 30,000 tasks it is three times faster, because S6's cost
  grows with the rows (query, JSON, transfer) and the local path's does
  not.
- Remote changes arrive in the same ~150–250 ms either way; PowerSync's
  own delivery (~90 ms, ADR 0040) plus applying it in the SDK's worker
  is about what S6's SSE plus a 60 ms debounce plus one request costs.

## Gaps (prototype only)

- Only the table view. Kanban, list and plan still fetch from the server
  (they share `TaskSurface`, so they would follow with a config each).
- Blocked / blocking icons are missing: `tasks_task_blocks` has no
  workspace or project column to key a stream by, and keying by task
  breaks the 1,000-bucket limit (ADR 0040, finding 2). Needs a
  denormalised column or an explicit through model.
- Order ties: tasks updated in the same microsecond can come out in a
  different order than Postgres returns them (seen only with seeded data).
- Created / completed dates use the viewer's local day, the server uses
  the server's time zone; they differ only around midnight.
- The trigger manager is marked experimental in SDK 2.x.
- Not measured on a copy of KSU24's production data (`scripts/restore.sh`
  needs a backup this environment does not have).
- A device signed out from a tab that never opened All Tasks in local
  mode keeps its copy until the next sign-out from one that did.

## What it would take to keep it

Everything in ADR 0040's "Before production" (logical WAL and a Postgres
restart, a PowerSync container and its storage database in backups,
scheduled compaction, a CI check of `sync-config.yaml`), plus: the
`GRANT` / `ALTER PUBLICATION` for `accounts_publicprofile`, the blocks
column above, moving kanban and list to the local source, and a sign-out
wipe that does not depend on the tab.

If the owner keeps S6 instead, this prototype can stay behind `?beta=1`
at no cost to anyone who does not opt in, or be removed with
`apps/sync/local_first.py`, `static_src/js/local_first.js`, the
`local_first` branch in `TaskSurface` and the two template lines.
