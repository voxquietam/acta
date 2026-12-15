# ADR 0015: Real-Time Updates via SSE

**Status:** accepted
**Date:** 2026-05-15

## Context

The MVP commits to live kanban (cards update on every connected client without page reload) and live notification delivery (see [0014](0014-frontend-architecture.md), [0017](0017-notifications.md)). The transport choice — SSE vs WebSocket vs long-polling — and the server-side architecture both need pinning down.

Acta's real-time needs are one-way: server pushes to client, client never needs to push outside of a normal HTTP request. SSE matches this exactly and is far simpler to deploy than WebSocket.

## Decisions

### Transport — Server-Sent Events (SSE)

- One-way server → client streaming over plain HTTP.
- Built-in auto-reconnect in the browser's `EventSource`. HTMX's `hx-ext="sse"` adds attribute-level subscription on top.
- No WebSocket in MVP. Adds upgrade-handshake complexity and bi-directional plumbing we don't need.

### Deployment — **ASGI only, never WSGI**

This is the most important load-bearing constraint of this ADR. SSE on sync WSGI Gunicorn is a known failure mode: each open SSE connection ties up an entire worker process for the duration of the user's session. With 10 users that is 10 workers permanently busy doing nothing, leaving none free for normal HTTP requests.

- Production runs **Uvicorn** (ASGI), one worker, behind Caddy or nginx as reverse proxy.
- The reverse proxy must allow long-lived HTTP connections: `proxy_read_timeout` (nginx) or `flush_interval` (Caddy) tuned to keep SSE alive.
- A sync Django view inside ASGI is auto-wrapped with `sync_to_async`; no application code changes required.
- WSGI Gunicorn is explicitly forbidden for production. Local development can use `manage.py runserver` (works on ASGI when configured).

### Library — `django-eventstream`

- Pure SSE implementation for Django built on top of ASGI.
- Smaller surface than Django Channels (no consumer protocol, no routing layer to learn).
- One ASGI worker handles many concurrent idle SSE connections trivially (~5–50 KB RAM per connection). For 10 users, the entire SSE workload uses < 1 MB.
- Channels (the library) stays available if WebSocket becomes needed later; not required for MVP.

### Stream topology

- One SSE stream per workspace: `/sse/workspace/{workspace_id}/`.
- Clients subscribe on page load if the user is a member of that workspace; HTMX manages the connection lifecycle.
- Events on the stream are JSON envelopes:
  ```json
  {
    "event": "task.status_changed",
    "data": { "task_id": 101, "from": "to-do", "to": "in-progress", "actor_id": 5, "bulk_id": null, "occurred_at": "..." }
  }
  ```
- Events broadcast to a workspace stream are filtered server-side to **exclude the actor** — if Vox moved the card, Vox's own client doesn't get a duplicate event back (it already updated optimistically via the original `PATCH` response). All other connected members get it.

### Event types pushed

The SSE event type matches the corresponding `ActivityLog.event_type` 1:1 (see [0011](0011-activity-log.md)). Same naming, same payload shape. No translation layer.

Subset actually emitted to clients in MVP:

- `task.created`
- `task.status_changed`
- `task.assigned`
- `task.priority_changed`
- `task.due_changed`
- `task.labels_changed`
- `task.updated`
- `task.deleted`
- `comment.created`
- `project_update.created` (manual posts surface as notifications even though they're not in the activity log)

Member admin events (`member.added` / `removed` / `role_changed`) are pushed to admins on the members page only — out of MVP. Can be added later by reusing the same stream and filtering client-side.

### Client-side handling

- **Kanban page:** HTMX `sse-swap` attribute on each card. When `task.status_changed` arrives, the server-pushed payload includes pre-rendered HTML for the card in its new column, and HTMX swaps it.
- **Activity feed page:** HTMX `sse-swap` on the feed container. New events prepend.
- **Task detail page:** HTMX `sse-swap` for the timeline. New events append.
- **Notifications:** vanilla JS listener on the SSE source dispatches a custom `acta:notify` event for events relevant to the current user; an Alpine component shows the toast (see [0017](0017-notifications.md)).

### Server-side broadcast

- `log_event()` (the activity-log helper from [0011](0011-activity-log.md)) is the single broadcast point. After writing the `ActivityLog` row, it calls `eventstream.send_event(...)` to push to the workspace channel.
- The broadcast happens **after** the DB transaction commits — never before. If the transaction rolls back, no event is emitted. Implementation uses `transaction.on_commit(...)`.
- Pre-rendered card HTML for kanban swaps is built in the broadcast path: the server uses the same Django partial template (`task_card.html`) that the kanban page initially renders, so the swap is structurally identical to the first render.

### Authentication and authorization

- The SSE endpoint requires session authentication.
- A user can only subscribe to streams of workspaces they are members of. The endpoint validates membership on connect and on every event filter pass.
- A revoked membership (admin removed the user) terminates the stream connection on the next event filter pass; the client reconnects but is rejected.

### Reconnection and gaps

- `EventSource` auto-reconnects on transient disconnect.
- Each event includes an `occurred_at` timestamp and the underlying `ActivityLog.id`. On reconnect, HTMX sends the last seen event id; the server can replay missed events from the activity log table where `id > last_seen_id`.
- Replay is limited to events from the last 24 hours to bound query cost. Longer gaps mean the user reloads the page (full reconciliation).

### Scaling envelope

- MVP target: 10 concurrent users per workspace, single workspace. Tens of events per minute peak.
- One Uvicorn ASGI worker handles this trivially. In-memory pub/sub backend of `django-eventstream` is fine.
- **When to add Redis backend:**
  - Multiple Uvicorn workers needed (each worker has its own in-memory pub/sub; events emitted in worker A don't reach SSE clients connected to worker B without a shared backend).
  - Or: events need to survive a worker restart.
  - Migration is a config-only change (`EVENTSTREAM_STORAGE_CLASS = 'eventstream.storage.RedisStorage'`) plus adding a Redis service to docker-compose. Not in MVP.
- **When to consider a separate real-time service** (e.g. Mercure, Centrifugo): only if SSE traffic outgrows a single Python process meaningfully (50+ concurrent users sustained). Not in MVP.

## Why

- **SSE** is the simplest possible real-time transport — plain HTTP, auto-reconnect, browser-native. WebSocket is overkill for one-way push.
- **`django-eventstream`** keeps the dependency footprint small and the mental model close to "Django views that happen to stream." Channels is a great library but is a much bigger surface to learn.
- **Reusing `ActivityLog` event types** means there's no separate "real-time event catalog" to maintain. Activity is the source of truth; SSE is just a delivery channel.
- **Broadcasting after commit** avoids the entire class of "we sent the event, then the DB rolled back" bugs.
- **Excluding the actor from their own broadcast** prevents the double-update flash (response replaces card optimistically, then SSE event tries to replace it again).
- **Stream per workspace** is the natural authorization boundary; subscribing to a user channel would force every member to subscribe to N channels (one per task they care about), which is more state.

## Consequences

- Production deployment **must use ASGI (Uvicorn)**, not WSGI Gunicorn — see the dedicated section above. This is a documented departure from the `ksu24.back` deployment pattern.
- SSE connections are long-lived — connection count per worker matters. With `django-eventstream`'s default in-memory backend this is fine for MVP, but the reverse proxy must allow long-lived idle HTTP connections (nginx/Caddy `proxy_read_timeout` increased, gzip/buffering disabled on the SSE route).
- Local development must use `python manage.py runserver` (ASGI-compatible under Django 5) or `uvicorn acta.asgi:application --reload`. Running `gunicorn acta.wsgi:application` locally will silently break SSE — guarded against by not shipping a Gunicorn config.
- Pre-rendering card HTML server-side adds a small per-event cost. Acceptable; revisit only if profiling shows it.
- Replay logic for reconnects has a 24-hour bound; a user who closes their laptop for a week will see a fresh page on next load (no incremental update). Reasonable trade-off.
- If we ever add browser desktop notifications, they can ride on the same SSE event types — no protocol change.

## Open Questions

- ~~Whether to also include `project.updated` and `project_update.created` in the broadcast set.~~ **Resolved (2026-05-20):** `project_update.created` now fans out — see `notify_project_update_created` in `apps/notifications/services.py`, which delivers one `notification.created` event per workspace member over their private `user-<id>` channel (see the Stream topology amendment below). `project.updated` is still not broadcast.
- Whether to gzip/compress the SSE stream behind the reverse proxy. Defer; check after MVP profiling.
- Whether replay window should be configurable per workspace. Default 24h; tunable in settings without ADR change.

## Amendment (2026-05-20): per-user `user-<id>` stream + recipient-only auth

The original "Stream topology" section above committed to **one stream per
workspace** and the "Why" section explicitly argued *against* per-user
channels ("subscribing to a user channel would force every member to
subscribe to N channels"). That reasoning held for *kanban / activity*
broadcast — the channel-per-task fan-out it rejected. It does **not**
apply to **personal notifications**, which the inbox layer (see
[0021](0021-notification-inbox.md)) added. A private per-recipient channel
turned out to be the right shape there, so the topology is now a **two-family
design**:

- **`workspace-<id>`** — the workspace broadcast stream from the original
  decision. Carries the task / activity event set listed above, filtered to
  exclude the actor. Readable by any member of that workspace.
- **`user-<id>`** — a **private per-user notification stream**. Carries a
  single event type, `notification.created`, whose payload is the
  *pre-rendered* inbox row HTML plus the updated sidebar badge HTML (mirrors
  the kanban "server pushes ready HTML" pattern, so the browser swaps with no
  round-trip). One channel per user — not per task — so the rejected
  N-channels cost never materializes.

**Authorization.** `apps/workspaces/sse.WorkspaceChannelManager.can_read_channel`
handles both families. A `user-<id>` channel is readable *only* by the user
whose id matches; everyone else (and anonymous requests) gets a 403. Because
the channel is recipient-private, the broadcaster does **not** need the
actor-exclusion filter the workspace stream uses — `notify()` already drops
self-notifications before a row is ever written, so a notification never
reaches its own actor's channel.

**Producers.** `apps/notifications/services._broadcast_notification` is the
single emitter on `user-<id>`. It is queued on `transaction.on_commit` (same
commit-then-broadcast rule as `log_event`), so a rolled-back request emits
nothing. The recipient set for each notification kind is defined in
[0021](0021-notification-inbox.md) (assignee/reporter, mentions, every member
for `project_update.created`).


## Amendment (2026-09-07): one stream per tab, not one per channel family

The two-family topology above stayed, but the **transport** did not: a tab
opened one `EventSource` for `workspace-<id>` and a second for
`user-<id>`. That cost double on two budgets at once — HTTP/1.1 allows
about six connections per host, and, far worse, **each open stream pins a
database connection for its whole life**. A streaming request never
finishes, so Django never runs `close_old_connections` for it; with
`CONN_MAX_AGE > 0` the connection was not merely held for the stream but
orphaned permanently, because the ASGI thread serving it never handles
another request. Production reached Postgres's 100-connection ceiling and
every request needing the database answered 500. See the `CONN_MAX_AGE`
note in `acta/settings/prod.py` for the measurements.

**Now:** one `EventSource` per tab, at `/events/stream`, carrying every
channel the page needs. Surfaces stamp a `data-sse-channels` marker with
comma-separated channel names — the app shell contributes the active
workspace plus the viewer's `user-<id>`, project and task detail add their
own workspace — and `initActaSse` in `acta.js` opens a single stream for
the union, replacing it when the set changes.

**Authorization is unchanged and still the only gate.** The channel list
travels in the querystring (`?channel=…&channel=…`), which
django-eventstream reads when the route declares no `format-channels`
kwarg, and `WorkspaceChannelManager.can_read_channel` authorizes each name
individually. A channel the viewer may not read is refused for the whole
stream, so a hand-edited querystring buys nothing. Covered by
`TestCombinedStreamEndpoint` in `apps/workspaces/tests/test_sse.py`.

**Measured:** ten tabs cost twenty database connections before and ten
after.

**Deliberately not broadened.** It is tempting to have the server derive
the channel set from the viewer's memberships and subscribe to every
workspace at once. That would be wrong: the `task.created` handler appends
a card to the column matching its status without checking the project, so
a task created in another workspace would surface on a board it does not
belong to. The page decides which workspaces it is showing; the server
only decides whether it may.

The two single-channel routes (`/events/workspace/<id>`,
`/events/user/<id>`) are kept so a tab still running the previous bundle
keeps receiving events until it reloads. No template references them.

## Amendment 2026-10-09 — a gap the client can no longer ignore

Events are persisted, so a reconnecting browser asks for what it missed
by `Last-Event-ID`. When that id is older than the events still stored,
the server cannot answer it and says so with a `stream-reset` event
naming the channels — not an error, a statement that the size of the
gap is unknowable.

Nothing listened for it. The tab went on believing it was in sync, the
board showed the state it held at the moment of the break, and there was
no symptom until somebody noticed the numbers were wrong — the worst
kind of staleness, the kind that looks exactly like being up to date.

The client now treats it as what it is: a reason to stop trusting the
DOM. It drops the page cache and refetches the current URL into
`#app-content` — the same fetch a navigation does, so the chrome, the
sidebar and the scroll container survive — and says so in a toast.

Two guards, both learned from watching it fire:

* **Debounced.** A reset names several channels at once and arrives per
  reconnect; without it each one started its own fetch of the same page.
* **Held down until the stream delivers again.** A connection that keeps
  dropping reconnects stale every time, and the second reset before a
  single real event has arrived carries nothing the first did not. The
  first live event of any type releases the guard.

`stream-reset` is never sent on a first connect — a client with no
`Last-Event-ID` is handed the current position instead — so answering it
by refetching cannot loop.

This is what lets `prune_event_stream` exist at all. Its week-long
window was sized to make a reset improbable; now it only has to make one
rare.

## Amendment 2026-12-15 — streams hold no database connection

The 2026-09-07 amendment halved the cost of an open tab; it did not
remove it. Every open stream still held one Postgres connection for as
long as the tab stayed open: ten tabs, ten connections (measured with
`scripts/perf/bench_sse.py`). Two things caused it, and both are gone.

**Event history moved to Redis Streams** (`apps.workspaces.sse_storage`,
active whenever `REDIS_URL` is set). One stream per channel, trimmed on
every append to `EVENTSTREAM_REPLAY_SECONDS` (24 h, the window this ADR
always promised) and expiring entirely after that long without events.
Publishing an event no longer writes the event row, the counter row and
the trim scan to Postgres: an inline status change went from 44 queries
to 30.

Event ids are Redis entry ids (`<ms>-<seq>`) packed into one integer,
because `django_eventstream` requires integer ids. They come from the
clock, so they keep growing across a Redis restart. Catch-up keeps its
contract: a `Last-Event-ID` whose entry is still stored replays what
followed it; one that is gone (trimmed, expired, evicted under
`maxmemory`, Redis restarted empty, or a pre-switch Postgres id) gets
`stream-reset`, and the client refetches its page, as the 2026-10-09
amendment describes. On the deploy that switches storage, every open tab
therefore refetches once when it reconnects.

Without `REDIS_URL` the old `DjangoModelStorage` stays in place, for
minimal installs and the test suite. `prune_event_stream` stays for it,
and to clear the rows left from before the switch.

**The stream releases its connection between chunks.** The SSE routes
now go through `apps.workspaces.sse.events`, a thin wrapper over the
library view. `django_eventstream` authorizes channels and reads history
with `sync_to_async` on the request's own thread, and Django closes that
thread's connection only on `request_finished`, which a stream never
reaches while the tab is open. The wrapper closes it on that same thread
before handing each chunk out, so a stream waits for events with no
connection at all, and live events, which arrive through the in-process
listener or Redis pub/sub, never open one. A re-read (reconnect, overflow
of the per-listener queue) connects briefly for the membership check and
releases again. The wrapper is what makes this hold even without Redis.

**Measured** (`scripts/perf/run.py`, same machine, 10 tabs): Postgres
connections while the tabs are open +10 → +0, a live event still
reaches 10 / 10 streams and leaves +0 behind. This is what the
`CONN_MAX_AGE = 0` note in `acta/settings/prod.py` and the raised
`max_connections` in `docker-compose.yml` were working around; both can
be revisited with the connection pool (plan stream S2).

## Amendment 2026-12-15 — three workers and a connection pool

Production now runs three Uvicorn workers (`UVICORN_WORKERS`, default 3)
instead of the one this ADR started with: one worker is one GIL, and a
single All Tasks render stalled every other request. SSE already fans
out across workers through Redis pub/sub (2026-12-15 amendment above),
so a stream on worker A receives events written on worker B.

Each worker keeps a psycopg connection pool (`DB_POOL_SIZE`, default 10)
with `CONN_MAX_AGE` still 0, so connections are reused without being
pinned to a thread, and `max_connections` went back from 300 to 100.
Measured: three concurrent All Tasks loads 22–24 s → 2.6–3.4 s each,
Inbox under that load 1.07 s → 0.57 s worst, Postgres backends bounded
at 11–14 under load. Details and the budget: docs/operations.md,
"Workers and database connections".
