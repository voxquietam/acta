# ADR 0043: Import calls from calendars (iCal feeds)

**Status:** accepted
**Date:** 2026-12-17

## Context

ADR 0030 made calls a first-class `Meeting` and deferred import from Google
Calendar / Zoom. The team schedules most calls in Zoom, Google Meet or
Teams, and those land in someone's calendar. They want the scheduled calls
to show up under Calls in Acta without being logged twice.

Options considered:

1. **Subscribe to the member's secret iCal (ICS) URL.** Every major
   calendar (Google, Outlook / 365, iCloud, Yandex) publishes one. Zoom
   meetings arrive through the calendar Zoom writes to.
2. **Google Calendar OAuth** (`calendar.events.readonly`, `syncToken`,
   push channels). One-click and near real-time, but a sensitive scope:
   an External app needs Google verification, and push needs a public
   webhook. Microsoft Graph would be a second integration of the same size.
3. **Zoom OAuth app.** Gives actual duration, recordings and AI summaries
   after a call; the largest piece of work.

## Decision

**Start with iCal feeds (option 1)**, plus an ICS export of Acta calls the
other way. OAuth integrations stay possible later and would feed the same
model.

- `CalendarFeed` (per member, per workspace): URL, label, `mode`,
  `ignore_keywords`, `is_active`, `last_synced_at` / `last_error`.
- `Meeting` gains `source` (`manual` | `ical`), `external_uid`,
  `external_url` (join link) and `calendar_feed` (`SET_NULL`). A partial
  unique constraint on `(workspace, external_uid)` dedupes: when five
  members' calendars hold the same event it is one call, and each feed adds
  its owner (and matched guests) as participants.
- **What counts as a call.** Always skipped: all-day events, `TRANSP:
  TRANSPARENT` ("free"), `STATUS:CANCELLED`, events the feed owner
  declined, titles containing an ignore keyword. Then by `mode`:
  `video` = has a Zoom / Meet / Teams / Webex / Whereby / Jitsi / Telemost
  link (searched in the provider `X-` properties, `URL`, `LOCATION`,
  `DESCRIPTION`); `video_or_colleagues` (default) = that, or another
  workspace member among guests / organizer (matched on account and
  allauth emails); `all` = every timed event (for a dedicated calendar).
- **Identity.** A one-off event is keyed by its `UID`, so rescheduling it
  updates the same meeting. Recurring series are expanded
  (`recurring-ical-events`) and each occurrence is keyed
  `UID#<original start UTC>`, so a moved occurrence keeps its notes.
- **Sync owns only calendar facts:** title, start, duration, join link,
  and it may add participants. Notes, project, tasks and comments set in
  Acta are never overwritten.
- **Removal.** Only future occurrences inside the window are reconciled.
  An imported call that vanished or got cancelled is deleted only if nobody
  added notes, a project, tasks or comments; otherwise it stays. Past calls
  are never removed. Deleting an imported call by hand writes a
  `DismissedCalendarEvent`, so the next sync does not bring it back.
- **Window:** 30 days back, 60 days ahead (first cut was 7 days back, which
  hid last week's calls on the first sync).
- **Schedule:** django-q `sync calendar feeds` every 10 minutes (seeded by
  `setup_scheduled_jobs`). Adding a feed syncs it inline so a bad address
  is reported at once and the feed is not kept.
- **Fetch safety.** The URL is user input fetched by the server: only
  http(s) / webcal, every hop's host must resolve to public IPs (blocks
  the VPN / LAN, loopback, cloud metadata), at most 3 redirects, 15 s
  timeout, 10 MB cap.
- **Activity log.** Imports write `meeting.created|updated|deleted` with
  `actor=None` (system), like recurring-task materialisation. Updates are
  logged only when something changed. Imports do not notify participants:
  the calendar already did.
- **Export.** `CallsExportToken` per member and workspace serves
  `/calls/feed/<token>.ics` without a session: manual calls the member
  takes part in or logged, from 30 days back, at most 500. Imported calls
  are left out (they already live in a calendar). Rotating the token
  revokes the old URL.
- **UI.** A "Calendar sync" modal on the Calls page (feeds, add form with
  per-provider instructions, export URL). Rows and My Work upcoming cards
  show a calendar badge and a "Join" link.

## Consequences

- Latency is the scheduler period plus the provider's own ICS refresh
  (Google refreshes secret iCal URLs within minutes; Outlook published
  calendars can lag longer).
- Outlook calendars published as "busy only" carry no titles or guests;
  the add form says to publish with full details.
- The feed URL is a secret stored in plain text (it must be fetched).
  It is visible only to its owner in the UI and to staff in the admin.
- DNS rebinding between the check and the connect is not covered; the
  window is small and the answer must still parse as a calendar.
- New dependencies: `icalendar`, `recurring-ical-events` (and `httpx`,
  already present through `mcp`).
- Deferred: Google / Microsoft OAuth with push, Zoom API (real duration,
  recordings, AI summary into notes), pre-call reminders.
