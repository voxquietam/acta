# ADR 0009: Project Updates

**Status:** accepted
**Date:** 2026-05-15

## Context

Activity log (written via explicit `log_event()` calls, **not** Django signals — see [0011](0011-activity-log.md)) captures *what happened* at the task level — status changes, comments, assignments. It does not surface *how the project is going overall*. For that, Linear has "Project Updates": short, manually-written status posts with a health indicator.

Without project updates, the team has no canonical place to post "we're on track for the deadline" or "blocked on design feedback, slipping by a week". Activity log doesn't replace that — it's noise filtered for one task at a time.

## Decision

Introduce a `ProjectUpdate` model — a thread of manual, periodic status posts on a project.

### Model

```
ProjectUpdate
  project          FK(Project)
  author           FK(User)
  health           CharField              # enum: on_track | at_risk | off_track | completed
  body             TextField              # markdown
  created_at       auto_now_add
  updated_at       auto_now
```

### Behavior

- Any workspace member can create an update on a project they can access.
- Author can edit/delete their own updates; admins can delete any. Exact permissions: see future `spec/permissions.md`.
- The latest update's `health` is shown as the project's "current health" badge in the project list view.
- Updates are listed newest-first on the project page.
- Markdown rendering (server- or client-side) follows the same approach as task descriptions and comments — decided in the future frontend ADR.

### API surface

> **Amendment (2026-05-20):** the REST shape sketched below was the original
> plan. Updates are now **composed in-app** from the project overview via the
> web view `post_project_update` (`apps/web/views.py`), which replaced the
> earlier "go to the admin to post an update" link. The DRF endpoints below
> are not the live surface; treat this list as historical intent, not the
> current API.

- `GET /api/projects/{id}/updates/` — list
- `POST /api/projects/{id}/updates/` — create
- `PATCH /api/project-updates/{id}/` — edit (author only)
- `DELETE /api/project-updates/{id}/` — delete (author or admin)

## Why

- **Cheap:** one new model, four endpoints, ~1 day of work. Doesn't bloat the MVP.
- **Fills a real gap:** activity log answers "what happened to task X", project updates answer "is this project on track". Different question, different audience.
- **Familiar pattern:** Linear's implementation is well-known and validated; no need to reinvent the shape.
- **Composable with future digest emails / Slack notifications** — out of MVP but the data model already supports it.

## Consequences

- Project list view needs a health badge — small frontend addition.
- Old updates accumulate forever; no archival policy in MVP. Acceptable at the team's volume.
- Activity log does *not* auto-track ProjectUpdate creation/edits in MVP — keeps the activity stream focused on task events. May revisit if it becomes confusing.

## Amendment (2026-05-20): notifications, Inbox tab, and comment threads

Project updates have grown past the "post + read on the project page" shape:

- **They notify the whole workspace.** Creating an update calls
  `notify_project_update_created` (`apps/notifications/services.py`), which
  fans a `PROJECT_UPDATE` notification out to *every* member of the update's
  workspace (author dropped by `notify()`'s self-suppression), delivered over
  the per-user SSE channel (see [0015](0015-real-time.md) Stream-topology
  amendment and [0021](0021-notification-inbox.md)).
- **They feed the Inbox Updates tab.** The persistent inbox ([0021](0021-notification-inbox.md))
  surfaces updates in a dedicated Updates tab — the same audience that gets
  the notification.
- **They carry comments + one-level replies.** A `ProjectUpdate` is now one of
  the two targets of the polymorphic `Comment` model (see
  [0022](0022-polymorphic-comments.md)). Update comments and their single level
  of replies are posted from the web view (`post_update_comment`). Consistent
  with the "activity stream stays task-focused" rule above, **update comments
  do not log activity events** (unlike task comments — see [0011](0011-activity-log.md)).

## Amendment (2026-12-18): Acta's AI writes and publishes updates

Nobody wrote updates by hand, so the feature sat empty. When the server has
a chat model (ADR [0047](0047-server-ai.md)), Acta now writes them itself
and **publishes them straight away** — no drafts, no approval step. The
owner chose that: a draft nobody reviews is no better than no update.
Code lives in `apps/ai/project_updates.py`; one django-q schedule,
*write ai project updates*, runs it every 15 minutes.

- **Weekly.** After the weekly slot (`ACTA_AI_UPDATES_WEEKDAY`/`_HOUR` in
  `ACTA_AI_UPDATES_TIME_ZONE`, default Friday 16:00 Europe/Kyiv), every
  project that is not archived gets one `kind=weekly` update, unless it
  already has one this week or nothing happened since its previous update.
- **Only what changed.** The window starts at the project's previous
  update (any author), capped at 28 days, 7 days for a first update. The
  prompt carries finished, started, new and cancelled tasks, the busiest
  discussions, agent sessions with their logged commits/PRs/results, and
  the previous update's text, with the instruction not to repeat it.
- **Health is computed, not written.** `project_health()` reads the open
  milestones' `forecast_warning`: `overdue` or `never` → off track, any
  other warning → at risk, none → on track. The reasons are stored in
  `ProjectUpdate.facts` and handed to the model to explain. The model
  never picks the health.
- **Milestones.** A milestone closed in the last 3 days, past its date
  with work open (date within the last 7 days), or with a forecast
  (`past_target` / `never`, checked once a day) gets one update per event
  and target date (`kind=milestone_*`, `milestone` FK), posted on the
  project holding most of its tasks. Moving the date re-arms the event.
- **Round-up.** After the week's updates, a `WorkspaceUpdate` (one per
  workspace and week, at most five lines) is written from each project's
  latest update of the week. It is pinned above the list in Inbox →
  Updates and notifies nobody.
- **Authorship and audience.** AI updates have no `author`; the UI shows
  *Acta AI* with the reason (weekly update, milestone closed, ...). They
  notify only the project's lead and members, never the whole workspace:
  every project posting on the same Friday would bury everyone's inbox.
  The lead (and admins) may edit or delete them.
- **Failure.** AI off (server, `ACTA_AI_UPDATES_ENABLED=0`, workspace
  switch) or failing means the run stops quietly; since each step checks
  what already exists, the next run writes what was missed. A run starts
  no model call it could not finish inside django-q's task timeout, and a
  cache lock keeps two runs from writing the same update.
- **From Claude.** The MCP prompt `update` (replacing `weekly-update`)
  hands the user's own model the same facts and computed health and has it
  publish via `acta_project action=post_update`; posted that way, the
  update is the user's own.

Language follows the AI language setting of the project lead (milestone
owner for milestone updates, workspace owner for the round-up), otherwise
the language of the material, Ukrainian or English only.

Updates are written for mostly non-technical readers: the prompts forbid
function, file and variable names, code, commit hashes and jargon, and ask
for what changed for the people who use the work.

### Speed and repeats (2026-12-18)

On the real model one project took most of a 15-minute run, so the week
took hours. The model is now asked without thinking (it only words what
Acta counted and judged), `ACTA_AI_CONCURRENCY` projects are written at
once, a run that runs out of budget queues the next immediately, and the
run that writes the round-up queues the email. `write_ai_updates` does it
all in one go from the shell. Publishing re-checks, with the project row
locked, that the week (or the milestone event) has no update yet, so
overlapping runs never publish twice; the round-up and the email were
already unique per workspace and week.

### Weekly email (2026-12-18)

People may get the week by email (`User.update_digest`: off by default,
*projects I lead or belong to*, or *all projects of my workspaces*; set in
account settings, with a preview). `apps/projects/digest.py` sends **one
email per person and workspace**, never one per update: the AI round-up,
week totals, then every project with something new — its health (latest
update), the week's numbers counted from the tasks (created, closed, in
progress, in review, overdue; no model involved) and the updates posted
that week — off track first. Members-only projects reach only their
members. The *send weekly update emails* schedule (every 15 minutes)
sends once the round-up exists, or two hours after the slot when AI is off
or failing, so the email does not depend on the model. An `UpdateDigest`
row per workspace and week, written before sending, keeps it to one send.
Uses the existing SMTP settings (`EMAIL_HOST_USER` etc.). The email is
light by default (Gmail and Outlook recolour on their own) and switches to
a dark palette through `prefers-color-scheme` where the client honours it.
Its preview says on top why the AI summary is not there yet (before the
slot, being written, or AI off); real sends never carry that line.
