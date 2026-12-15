# ADR 0039: The task table renders from a JSON model

**Status:** accepted · 2026-12-15 (surfaces: All Tasks table, list and
board, project table, list and board, My Work's grouped list). Supersedes ADR 0032 and
revisits the "no JS model" stance of ADR 0019 for these task surfaces.

## Context

The task table rendered every row on the server: about 5 KB of HTML per
task. On the S0 bench (3000 tasks, 2376 in the default All Tasks scope)
that was a 12.2 MB page, 2.25 s of server time (almost all of it Django
template rendering — the database part was 76 ms), 84,500 DOM nodes and
7.4 s before the rows were on screen.

ADR 0032 kept every row in the DOM and only hid the scrolled-past ones
with `display: none`, because client sort, the filter pass and the
selection store all walked DOM rows. That shrank the render tree for
restyles, but not the HTML, the parse, or the 84k nodes. Its "Alternatives
rejected" names the honest fix — remove rows from the DOM and run sort,
filter, search and selection against a JS model — as too big for the hover
symptom it was chasing. The symptom now is the whole page.

## Decision

**The table ships no rows.** `_table.html` renders the header, an empty
`<tbody data-vtable>` and a small config script (labels, status and
priority classes, which optional columns are on). The rows come from the
same page URL with `?panel=rows`, as JSON.

**The payload is columnar** (`apps/web/task_rows.py`). A task is one JSON
array in a fixed column order; everything a row only points at — people,
projects, labels, epics, milestones, cycles — travels once in a lookup
table keyed by id. Task URLs and context-menu URLs travel as one template
per project. The view builds the payload with `values_list` plus two
`Exists` annotations for the blocked / blocking flags, so it costs a fixed
nine queries at any size. On the bench: 2376 rows, 85 ms, 410 KB raw,
56 KB gzip. The response carries an ETag over its body; a revalidation
that matches answers 304.

`?panel=rows` goes through the page's own `get_queryset` (All Tasks) or the
same filter + order as `table_tasks` (project), so filters, cookies,
workspace scoping and order are exactly the table's. A new URL was not
added: the panel parameter keeps the workspace-scoped routes (ADR 0031)
and every filter rule for free.

**The model and the window live in their own bundle**,
`static_src/js/task_table.js` + `static_src/js/lib/tasks-model.js`, built by
esbuild into `static/js/task_table.bundle.js` and loaded before acta.js.
They are real modules, unit-tested with vitest, not hand-mirrored into
acta.js like `filter.js` / `sort.js` were.

**Records carry the dataset a server row carried.** Each record has a
`dataset` with the same keys the row's `data-*` attributes had (`status`,
`priority`, `labelIds`, `searchHaystack`, `sortId`, `sortStatus`, …). acta.js
hands its own `rowMatches` and `compareRows` to the table through
`ActaTaskTable.configure`, so there is still one filter and one sort
implementation for every surface. The rows the model renders carry no
`data-status`, so the DOM filter pass skips them; the pass ends by asking
the table to re-filter its model instead.

**Only the window is in the DOM**: the rows in view plus one screen of
overscan above and below, between two spacer rows (window maths from
`lib/virtual.js`, the same block-quantised anchor as ADR 0032). Rows that
stay in the window are reused across scroll steps, keyed by task id and a
record version. About 50–70 rows exist at any time.

**`renderRow` is the twin of `_table_row.html`.** It produces the same
markup, classes and attributes (checked structurally against the server
template on a sample covering archived, recurring, blocked, cycle, epic and
label-overflow rows). The template stays for the row fragment endpoint;
change the two together.

**Selection** keeps its store. "Select all" and Shift-range read the
model's filtered ids (`visibleIds()`), not DOM rows, so they cover rows
outside the window. The store's painter repaints the rendered rows as
before, and freshly rendered rows are painted from the store.

**Live updates patch the model.** Every task event — the viewer's own
included, because the patch is idempotent and is the only thing that can
update a row edited in the modal while it was outside the window — queues
the task id; after a 60 ms debounce one `?panel=rows&ids=…` request fetches
them through the page's filters. A task that comes back is upserted, one
that does not has left the scope and is dropped; `task.deleted` drops the
record without a request. The SSE broadcast no longer pre-renders the
table row (`row_html_table`), and creating a task from the table sends the
new id instead of row HTML.

**The task list is not evaluated for a table render.** `table_tasks` is
lazy in both views; only the server-rendered views (kanban, list, plan)
evaluate it.

## Consequences

Measured with the S0 bench on the same machine, before and after (report:
`perf/s6-json-table.md` in the project files):

- All Tasks table: rows on screen 7.4 s → ~1 s; DOM nodes 84,500 → ~2,600;
  page HTML 12.2 MB → ~0.4 MB; server time 2.25 s → the page plus an 85 ms
  JSON request.
- The browser's Ctrl/Cmd+F does not find rows outside the window. That
  was already so under ADR 0032; the search box filters the model.
- `aria-rowcount` on the table and `aria-rowindex` on every row tell
  assistive technology where a row sits in the full list.
- Dates print as Django's `M j` with month names from the server, so they
  match in every language. "Updated" is the viewer's local day, not the
  server's.
- A rename of a person or a label reaches open tables on the next panel
  load, not live — no task event carries it.
- The epic board, boards sliced into lanes and the `?axis_only=` list
  fragments still render on the server, so `_task_row.html`,
  `_task_card.html` and the HTML paths of the live events stay for them.

## The list, the board and My Work (same day)

The All Tasks list and board and My Work's grouped list read the same
`?panel=rows` payload; the payload gained what they group and draw by
(milestone date and state, cycle state, an "agent-sized" flag). The
surfaces share their model half — fetch, filter, sort, live patches — in
`static_src/js/task_surface.js`; `task_table.js` mounts every kind and
stays `window.ActaTaskTable`.

**The list groups in the browser.** `lib/tasks-list.js` `groupRecords` is
the twin of `apps/web/grouping.py` — the same eight axes, section order,
keys, tones, the milestone date and "N past" risk — checked section for
section against `group_tasks` on the 3000-task bench. Switching axis is a
regroup, not a request. Every section header is rendered; inside each
section's `<ul>` only the rows in view are, between two spacers sized
from the measured row pitch, so the page is as tall as the full list.
The section "select all" box reads its ids from the model.

**The board pages its columns.** Cards vary in height, so a column
renders 30 cards and appends the next 30 as it is scrolled near its end;
nobody scrolls a 900-card column to the bottom. The columns arrive empty
from the server with counts from one grouped query (`counts=` on
`_build_kanban_columns`); the client writes the counts and the overdue /
done-this-week / avatar line from the model. Cards carry `data-vcard`, so
acta.js's server-card handlers (SSE swaps, create inserts) leave them
alone; a drop or a live event refetches the card and re-buckets it. A
board sliced into lanes keeps the server-rendered cards: the lanes are a
server-side regroup.

**My Work** keeps its focus strip on the server and moves only the list
behind "Everything else" to JSON (`?panel=rows` on `/my-work/`). The
`?axis_only=` fragments still answer server-grouped sections.

`renderListRow` and `renderCard` are twins of `_task_row.html` and
`_task_card.html`, checked structurally against the templates on 75 tasks
including cycles, milestones, agent sizes and archived work. A card's
relative time is a port of Django's `timesince` with Django's own unit
strings.

Measured on the same machine before and after: All Tasks list 2.09 s
server, 5.9 s to rows on screen, 61,000 nodes → 28 ms, 0.2 s, 1,700
nodes; board 2.01 s, 4.0 s, 60,000 nodes → 31 ms, 0.24 s, 3,900 nodes;
My Work 398 ms server → 75 ms. With every All Tasks view light, three
parallel All Tasks loads take ~0.1 s each and the Inbox stays at ~0.1 s
beside them.

## The project list and board

The project page's list and board are the same JSON surfaces over the
project's `?panel=rows`. The list keeps the project's four axes and its
"status" default; the board keeps its aging bar. The bar's source is
unchanged — the task's latest `task.status_changed` activity row — but
it travels as a `since` table (task id → day) that the payload adds on
`?aging=1`, read by one grouped query over the rows' ids. Only the
project board asks for it, so the table and All Tasks do not pay for it.
`agingBar` in `lib/tasks-board.js` is the twin of the card's `age_days`
bar (tones at 3 and 7 days, tooltip from 3, none on Done), checked
against the template on 75 cards with ages from 0 to 11 days.

Measured on the same machine before and after (600-task project): list
2.04 s server, 4.3 s to rows on screen, 73,600 nodes → 68 ms, 0.33 s,
3,600 nodes; board 420 ms server, 0.82 s, 14,800 nodes → 70 ms, 0.35 s,
5,200 nodes.
