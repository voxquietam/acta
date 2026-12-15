"""Epics overview and the epic side panel."""

import datetime

from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from apps.milestones import services as milestone_services
from apps.reactions.services import summarize_reactions
from apps.tasks.models import Task
from apps.web.filters import apply_task_filters, filter_sidebar_context
from apps.web.nav import resolve_active_workspace
from apps.web.plan import late_days
from apps.web.views_common import _get_user_task_or_404, _user_task_qs
from apps.web.views_task_detail import _task_activity, task_picker_context

# An epic is "paused" when nothing inside it has closed in this long.
# Two weeks is the point where a reader stops assuming the work is simply
# between pushes.
EPIC_PAUSED_AFTER_DAYS = 14


# Six columns, not seven: ``cancelled`` is out for the same reason it is
# out of ``Task.epic_members`` — it is not work any more.
EPIC_BOARD_STATUSES = Task.KANBAN_STATUS_VALUES


def _epic_rows(workspace, params=None, *, user=None):
    """Return the workspace's epics with everything the tab shows.

    Two queries for the whole page: the epics, and their tasks. The
    column that earns the page is the last one — when anything inside an
    epic last closed. "5 of 22 done" does not say whether an epic is
    moving; "26d ago" says it immediately.

    Args:
        workspace: The :class:`Workspace` whose epics to list.
        params: The request's querystring, when the tab's filter dock is
            in play. Only the axes an epic has are offered there, and
            ``show_backlog`` is dropped: an epic stores ``planned`` while
            showing a status derived from its tasks, so that toggle would
            empty the page for a reason nobody could see.
        user: Acting user, for the ``assignee=me`` shortcut.

    Returns:
        Epics ordered by how long they have been quiet, longest first,
        each carrying ``member_done`` / ``member_total`` / ``done_pct`` /
        ``projects`` / ``blocked`` / ``last_done`` / ``paused`` / span.
    """
    qs = (
        Task.objects.epics()
        .filter(project__workspace=workspace, archived_at__isnull=True)
        .select_related("project", "assignee")
        .order_by("-updated_at")
    )
    if params is not None:
        cleaned = params.copy()
        cleaned.pop("show_backlog", None)
        qs = apply_task_filters(qs, cleaned, request_user=user)
    epics = list(qs)
    if not epics:
        return []
    members = list(
        Task.objects.work()
        # ``Task.epic_counted``'s rule: finished work keeps counting
        # after it is archived, shelved work does not.
        .filter(epic__in=epics)
        .filter(Q(archived_at__isnull=True) | Q(status=Task.STATUS_DONE))
        .exclude(status=Task.STATUS_CANCELLED)
        .select_related("project", "milestone")
        .prefetch_related("blocked_by"),
    )
    by_epic: dict[int, list] = {}
    for task in members:
        by_epic.setdefault(task.epic_id, []).append(task)

    today = timezone.localdate()
    for epic in epics:
        tasks = by_epic.get(epic.pk, [])
        epic.member_total = len(tasks)
        epic.member_done = sum(1 for t in tasks if t.status == Task.STATUS_DONE)
        epic.done_pct = round(epic.member_done / epic.member_total * 100) if tasks else None
        # Which teams are carrying it — the answer every other view
        # splits apart, because an epic is the one thing that spans them.
        seen: dict[str, object] = {}
        for task in tasks:
            seen.setdefault(task.project.slug_prefix, task.project)
        epic.projects = [seen[key] for key in sorted(seen)]
        epic.blocked = sum(1 for t in tasks if t.is_blocked)
        starts = [t.start_date for t in tasks if t.start_date]
        ends = [d for t in tasks for d in (t.due_date, t.end_date) if d]
        epic.span_start = min(starts) if starts else None
        epic.span_end = max(ends) if ends else None
        closed = [t.completed_at for t in tasks if t.completed_at]
        epic.last_done = max(closed) if closed else None
        epic.quiet_days = (today - timezone.localtime(epic.last_done).date()).days if epic.last_done else None
        epic.paused = epic.quiet_days is not None and epic.quiet_days > EPIC_PAUSED_AFTER_DAYS
        # What the header counts across the page: how many dates this one
        # effort is spread over, and how much of it already runs past the
        # date it was committed to (ADR 0037).
        epic.milestone_ids = {t.milestone_id for t in tasks if t.milestone_id}
        epic.late = sum(1 for t in tasks if late_days(t) > 0)
    return _sort_epic_rows(epics, (params or {}).get("order") or "")


def _epic_stats(epics) -> dict:
    """Summarise the whole Epics tab in one line of counts.

    Read off the rows already built, so it costs nothing. "Moving" and
    "paused" split the unfinished ones by whether anything inside closed
    recently — the same reading the Last done column sorts by, because an
    epic that has not moved in three weeks is the page's actual news.

    Args:
        epics: The rows from :func:`_epic_rows`.

    Returns:
        A dict of counts plus the span every epic together covers.
    """
    starts = [epic.span_start for epic in epics if epic.span_start]
    ends = [epic.span_end for epic in epics if epic.span_end]
    finished = [epic for epic in epics if epic.member_total and epic.member_done == epic.member_total]
    unfinished = [epic for epic in epics if epic not in finished]
    span_start = min(starts) if starts else None
    span_end = max(ends) if ends else None
    return {
        "count": len(epics),
        "span_start": span_start,
        "span_end": span_end,
        "done": len(finished),
        "paused": sum(1 for epic in unfinished if epic.paused),
        "moving": sum(1 for epic in unfinished if not epic.paused),
        "split": sum(1 for epic in epics if len(epic.milestone_ids) > 1),
        "cross": sum(1 for epic in epics if len(epic.projects) > 1),
        "late": sum(epic.late for epic in epics),
        "blocked": sum(epic.blocked for epic in epics),
        **_epic_ribbon(epics, span_start, span_end),
    }


RIBBON_PITCH_PX = 7
RIBBON_BAR_PX = 5
RIBBON_MAX_HEIGHT_PX = 56


def _epic_ribbon(epics, span_start, span_end) -> dict:
    """Place every epic's span on one shared strip.

    A table sorted by one column cannot show overlap, and overlap is the
    question a page of efforts raises: what runs at the same time as
    what. One thin bar each, over the window they all share, filled by
    how far along it is. Epics that do not overlap share a lane, and the
    lanes squeeze together past ``RIBBON_MAX_HEIGHT_PX``, so the strip
    stays as tall as the stats line it sits beside instead of growing a
    row per epic.

    Args:
        epics: The rows from :func:`_epic_rows`.
        span_start: First day any epic covers, or ``None``.
        span_end: Last day any epic covers, or ``None``.

    Returns:
        ``ribbon`` rows with ``left`` / ``width`` / ``top`` / ``height`` /
        ``percent`` / ``title``, ``ribbon_height`` in pixels, and
        ``ribbon_today`` as a percentage or ``None`` when today falls
        outside the window.
    """
    if span_start is None or span_end is None:
        return {
            "ribbon": [],
            "ribbon_height": 0,
            "ribbon_today": None,
        }
    total = max((span_end - span_start).days, 1)
    rows = []
    for epic in epics:
        if not epic.span_start or not epic.span_end:
            continue
        left = (epic.span_start - span_start).days / total * 100
        width = max((epic.span_end - epic.span_start).days / total * 100, 1)
        rows.append(
            {
                "left": round(left, 2),
                "width": round(min(width, 100 - left), 2),
                "percent": epic.done_pct or 0,
                "title": f"{epic.title} · {epic.member_done}/{epic.member_total}",
            },
        )
    lane_ends = []
    for row in sorted(rows, key=lambda r: r["left"]):
        lane = next((i for i, end in enumerate(lane_ends) if end < row["left"]), None)
        if lane is None:
            lane = len(lane_ends)
            lane_ends.append(0.0)
        lane_ends[lane] = row["left"] + row["width"]
        row["lane"] = lane
    lanes = len(lane_ends)
    pitch = min(RIBBON_PITCH_PX, RIBBON_MAX_HEIGHT_PX / lanes) if lanes else RIBBON_PITCH_PX
    bar = max(min(RIBBON_BAR_PX, pitch - 1), 1)
    for row in rows:
        row["top"] = round(row.pop("lane") * pitch, 1)
        row["height"] = round(bar, 1)
    today = timezone.localdate()
    inside = span_start <= today <= span_end
    return {
        "ribbon": rows,
        "ribbon_height": round((lanes - 1) * pitch + bar) if lanes else 0,
        "ribbon_today": round((today - span_start).days / total * 100, 2) if inside else None,
    }


#: Sort keys the Epics tab offers, mirroring the ``data-sort-*`` the rows
#: carry and the comparators in acta.js. Missing values sort last in both.
_EPIC_SORT_KEYS = {
    "title": lambda e: (e.title or "").lower(),
    "priority": lambda e: e.priority or 99,
    "done": lambda e: e.done_pct or 0,
    "dates": lambda e: (e.span_start is None, e.span_start or datetime.date.min),
    "quiet": lambda e: (0 if e.quiet_days is None else 1, -(e.quiet_days or 0)),
}


def _sort_epic_rows(epics, order):
    """Order the tab's rows, honouring ``?order=`` when it names a column.

    The click itself is handled client-side (acta.js reshuffles in place),
    so this runs for a cold load or a shared link — which must land on the
    same order the click produced, or the URL lies about what it shows.

    Args:
        epics: The decorated rows.
        order: The ``order`` querystring value; ``-`` prefix descends.

    Returns:
        The list, sorted. Falls back to quietest-first, which is the
        column that earns the page: "5 of 22 done" does not say whether
        an epic is moving, "26d ago" does.
    """
    key = _EPIC_SORT_KEYS.get(order.lstrip("-"))
    if key is None:
        return sorted(epics, key=_EPIC_SORT_KEYS["quiet"])
    return sorted(epics, key=key, reverse=order.startswith("-"))


@login_required
def epic_panel(request, slug_prefix, number):
    """Render an epic's details for the drawer on the Epics tab.

    The same blocks the epic's own page shows in its right-hand aside —
    description, where the work sits, properties, files, activity — so
    the tab can answer "what is this epic" without leaving the list.
    Built from the same helpers the detail view uses rather than a second
    assembly of the same context.

    Returns:
        The panel fragment, or ``404`` when the task is not an epic —
        the drawer has no meaning for anything else.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    if task.kind != Task.KIND_EPIC:
        raise Http404("Not an epic")
    task.reaction_summary = summarize_reactions(
        target_field="task",
        ids=[task.id],
        user_id=request.user.id,
    ).get(task.id, [])
    # Where its work sits, off the same helper the epic's page uses. The
    # members ride in counted — done work counts wherever it is filed,
    # shelved work counts nowhere (``Task.epic_counted``).
    members = list(
        _user_task_qs(request.user).filter(epic=task).select_related("milestone", "project"),
    )
    counted = [member for member in members if member.archived_at is None or member.status == Task.STATUS_DONE]
    return HttpResponse(
        render_to_string(
            "web/_epic_panel.html",
            {
                "task": task,
                "epic_milestones": milestone_services.epic_milestone_rows(counted),
                "activity": _task_activity(task),
                "status_labels": Task.STATUS_LABELS,
                "priority_labels": dict(Task.PRIORITY_CHOICES),
                "size_values": Task.SIZE_VALUES,
                **task_picker_context(task),
            },
            request=request,
        ),
    )


@login_required
def epics_overview(request):
    """The Epics tab — every epic in the workspace against the statuses.

    One row per epic: who is carrying it, how far along, over what span,
    and — the column that earns the page — when anything inside it last
    closed. "5 of 22 done" does not say whether an epic is moving; "26d
    ago" does, so the quiet ones sort to the top.

    Renders an empty state when the workspace turned epics off, so a
    stale link does not 404 on someone who just flipped the switch.
    """
    workspace = resolve_active_workspace(request)
    enabled = workspace is not None and workspace.epics_enabled
    epic_rows = _epic_rows(workspace, request.GET, user=request.user) if enabled else []
    return render(
        request,
        "web/epics.html",
        {
            "workspace": workspace,
            "epics_enabled": enabled,
            "epics": epic_rows,
            "epic_stats": _epic_stats(epic_rows),
            "paused_after_days": EPIC_PAUSED_AFTER_DAYS,
            # The dock, minus the axes an epic does not have one of: its
            # status is derived from its tasks, and size, cycle and
            # deadline it never carries at all. Offering them would be a
            # filter that answers with an empty page and no reason.
            # Priority stays: it is the epic's own field, and the column
            # on this page is the one answer to "which effort first".
            **filter_sidebar_context(
                request,
                hide_status=True,
                hide_size=True,
                hide_cycle=True,
                hide_date=True,
                form_url=reverse("web:epics_overview"),
                htmx_target="#epics-body",
            ),
            "filter_dock_noun": "epics",
        },
    )
