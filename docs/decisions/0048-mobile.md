# 0048 — Phone layout

Status: accepted (2026-12-19)

## Context

On a phone, and above all in the installed PWA on iPhone, every page
looked broken. The audit (390×844, every page and modal) found that the
cause was a handful of shared problems rather than the pages themselves:

1. The app shell was `h-screen` (100vh). On iOS Safari 100vh is the
   height with the toolbar hidden, so the bottom of the shell (the
   Filter/Display dock, the Create button, the comment box) sat under it.
2. `apple-mobile-web-app-status-bar-style: black-translucent` without
   `viewport-fit=cover` and safe-area insets: in the PWA the topbar went
   under the clock and the notch.
3. iOS zooms into any field under 16px on focus and does not zoom back,
   which pushed the layout sideways after the first tap into a field.
4. 28px icon buttons and controls that only appear on hover.
5. Desktop-only surfaces: a 13-column table, the gantt, the graph and the
   kanban board at 390px.

## Decision

Linear Mobile is built for "away from keyboard" work: the inbox, your
own work, filing a task, answering and unblocking. We follow that.

- The shell (`.acta-shell`) is `100dvh` with safe-area padding; fixed
  surfaces (drawer, modals, dock, toasts) clear the insets themselves.
- iOS gets `maximum-scale=1` (added by the pre-paint script) so focus
  does not zoom; pinch zoom still works on iOS. Android keeps the plain
  viewport because it has no focus zoom.
- Below `md:` a bottom tab bar (`_mobile_tabbar.html`): Inbox, My Work,
  New task, Tasks, Projects. The rest stays in the drawer. The topbar
  `+` is hidden on phones; page actions in the topbar drop their label.
- A phone opens a task as a page, never as the overlay, and the task's
  properties come between the description and the activity thread.
  Tapping a cell in a row opens the task instead of filtering by it.
- The pre-paint script keeps an `acta_phone` cookie. With it,
  `_resolve_view_mode` only accepts `PHONE_VIEW_MODES` (overview, list,
  backlog, archive) and falls back to the list; the mobile view picker
  offers the same set.
- On `(hover: none)` hover-only controls are always visible and CSS
  tooltips are off. On `(pointer: coarse)` `.acta-tap` gives 40px targets.

## Consequences

Desktop is unchanged: every rule sits behind `max-width: 767px`,
`hover: none` or `pointer: coarse`. New fixed-position surfaces must
clear `env(safe-area-inset-*)` and, on phones, `--acta-tabbar-h`.
