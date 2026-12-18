# ADR 0047: Server-side AI extras in the web UI, optional by construction

**Status:** accepted
**Date:** 2026-12-18
**Builds on:** ADR 0034 (task similarity), ADR 0037/0038 (milestones, forecasting), ADR 0046 (early warning)

## Context

The team's own chat model (an OpenAI-compatible LiteLLM gateway, the same
one that serves the `bge-m3` embeddings) is now reachable from the
server. Most heavy AI work happens in people's own clients over MCP, but
a few things only make sense inside the web UI:

1. a **TL;DR** at the top of a task, an epic and a milestone;
2. a **discussion summary** — "what was decided" — on long comment threads;
3. a **risk badge** on a milestone with a sentence on what slows it;
4. **suggestions while creating a task**: why the look-alikes look alike,
   plus project / priority / labels accepted with one click;
5. **search in plain words** turned into ordinary list filters.

The owner's hard requirement: the model may go down or be discontinued at
any time, and that must never break the rest of Acta or its UI.

## Decision

### Three gates, any of which hides everything

`apps.ai.switch.enabled_for(workspace)` is true only when

- the server has a model (`ACTA_AI_MODEL`) and is not killed
  (`ACTA_AI_ENABLED=0`); URL and key default to the embedding gateway's;
- the workspace has not turned AI off (`Workspace.ai_enabled`, a switch in
  Settings → General → AI, admins only);
- the circuit breaker is closed. Any failed call (network error, timeout,
  5xx) opens it for two minutes; a 429/503 for twenty seconds. While it is
  open nobody calls the model, so a dead host costs one timeout, not one
  per page view.

Templates gate every AI element on the `ai_on` filter, so with a gate
closed the shell is never emitted and the page is the page it was before
this ADR. The embedding features (similar tasks, suggested assignee and
labels) do not read any of these gates.

### Pages never wait on the model

Under ASGI all sync views of a worker share one thread, so a view that
waited on a thinking model would freeze that worker for everyone. Views
therefore never call the model:

- every AI element is a lazy HTMX fragment (`apps/web/views_ai.py`);
- the fragment builds the prompt from the database (cheap), then asks
  `apps.ai.runner.fetch(key, job)`, which answers at once from the cache:
  `ready` → the panel; `pending` → a placeholder that polls every 2 s;
  `failed` → an empty body that removes the shell;
- the job (only the HTTP call and parsing, no ORM) runs on a small
  per-process thread pool (`ACTA_AI_CONCURRENCY`, default 2) with a short
  backlog; when it is full, new work is refused rather than queued;
- polls carry the cache key, so a poll re-checks access and reads one
  cache entry instead of rebuilding the prompt; after ~90 s it gives up.

django-q is not used: its two workers deliver notifications, and a slow
model must not delay them.

### Cache key = the prompt

The key is a hash of the model name and the exact messages. Anything the
answer depends on — a status, a new comment, the reader's language, the
date — changes the key, so stale summaries are never shown and unchanged
ones are free for every viewer. Answers are kept 14 days; failures 5
minutes.

### The model explains; arithmetic decides

The milestone badge (on track / watch / at risk) comes from the forecast
and ADR 0046's `forecast_warning`, not from the model. Structured answers
(filters, project / priority / labels, "why similar") are validated
against the workspace's real projects, members and labels; anything
unknown is dropped. Free text is rendered escaped. A thinking model's
`<think>` block is stripped, and an answer cut off mid-reasoning counts as
a failure.

### When it is worth asking

- TL;DR on a task only with a description of 280+ characters, 3+
  comments or 2+ subtasks; on an epic once it has work; on an open
  milestone once work is attached. On load.
- Discussion summary from 5 comments, on click (most visits do not need
  it, and the gateway is shared).
- Create suggestions 1.2 s after the embedding hint settles, so a title
  still being typed never reaches the model.
- Search from the command palette ("Find with AI: …", shown for 2+ words,
  ranked after task matches so Enter keeps opening the first task). On
  failure the banner offers the ordinary text search, because the person
  asked for something.

### Search may use filters no chip offers

Plain-words search writes the dock's own parameters (status, project,
assignee, label, priority, size, milestone, exclusions, dates, sort)
plus a few that only it sets, because nobody would click them together:
`reporter`, `epic`, `missing` (size, assignee, due, description, labels,
epic, milestone, priority), `has` (subtasks, parent, blockers, blocking,
comments), `commented_by`, `comments_min`, `touched_by`, `agent` (changed
via MCP) and `touched_after`. They live in `apps/web/filters.py`
(`AI_ONLY_PARAMS`), are validated like any other parameter, ride along
the filter form so a dock change keeps them, are named in words on the
AI banner, and are dropped by its ✕ or the dock's Clear. A filter the
person cannot see never stays on silently.

### Insights: only what reading the text can tell

Nine cards follow one rule: the model is asked only what plain code
cannot compute, i.e. what text means; anything countable stays code and
the model's picks are validated against real ids (`apps/ai/insights.py`,
`apps/web/views_ai_insights.py`).

- Dashboard: *hidden links* (embeddings pick close pairs of open tasks
  in different projects that are not linked yet; the model keeps the
  real ones as same work / affects / related), *what the work was about*
  (the model names 3-5 themes for the range's tasks; counts and shares
  are computed from the keys it returned), *goal vs actual work* (each
  open milestone's description against its tasks and logged commits).
- My Work: *before you start* (gaps to ask about and split suggestions
  for the reader's next to-do/ready tasks) and, on the task page, *how
  was similar work done before* (on demand, from the closest finished
  tasks and their comments).
- Inbox: *urgent by the wording* (unread notifications), *probably for
  you* (recent questions nobody tagged the reader in; code prefilters
  by "?", author and mentions, the model judges the area) and *agreed in
  comments, missing from the task*.

Cards load when scrolled into view, go through the same runner, cache
and switches as everything else, and remove themselves when empty.

## Consequences

- Deploy needs migrations `workspaces.0012` and `accounts.0011` and, to turn it on, one line in
  `.env`: `ACTA_AI_MODEL=<model>` (URL and key are reused). Without it
  nothing changes.
- With several web workers the pools are per process; the cache (Redis)
  is shared, so a poll answered by another worker still finds the result.
  Without Redis (single worker dev setups) the same holds within the
  process.
- A restart loses in-flight jobs; their `pending` marker expires after
  150 s and the next view starts them again.
- Prompts are English. The answer language is a per-person setting
  (`User.ai_language`, Account settings → "AI answer language"): empty, the
  default, follows the language of the material itself — a Ukrainian task
  gets a Ukrainian TL;DR even for a reader with an English UI, and the UI
  language is only the fallback for material with no prose of its own;
  otherwise the pinned language. The rule is part of the prompt, so the
  cache key includes it. Migration `accounts.0011`.

## Slow answers, failure notes and personal switches

- A thinking model reading a long prompt can take minutes. A single read
  timeout no longer opens the circuit breaker (three in a row do), a 429 is
  retried twice inside the call, and a "busy" breaker keeps the extras on:
  background jobs wait it out. Calls get 150 s and 12k tokens by default;
  a panel polls for about six minutes, slowing from 2 s to 5 s.
- Insight cards no longer vanish silently. A failure or an empty result
  leaves one muted line naming the card and the reason (took too long,
  busy, not reachable, found nothing), with "try again" where it helps.
  Smaller panels (TL;DR, summaries) still disappear, as before.
- Each person can switch off any AI feature for themself in account
  settings (`User.ai_off`, keys in `apps.ai.switch.FEATURES`). The server
  and the workspace switch still win.

## Thinking off for simple jobs; Dashboard and Inbox on demand

- Condensing, picking and classifying (TL;DR, discussion, milestone,
  create suggestions, themes, before-you-start, prep, inbox cards) send
  `ACTA_AI_NO_THINK_BODY` (default `chat_template_kwargs.enable_thinking=false`).
  Hidden links, goal vs work and search keep thinking. A gateway that
  rejects the switch (400/422) is asked again without it, and the switch
  is not sent for a day.
- Dashboard and Inbox show one tabbed AI panel instead of side-by-side
  cards of very different height. Opening a page never asks the model: a
  tab shows the stored answer for the current data, else the last answer
  with its age ("data has changed since"), else an "Analyse" button.
  "Refresh" asks again. Long answers fold behind "Show all".
