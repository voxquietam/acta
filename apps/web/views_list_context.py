"""Context builders shared by the task list and board pages.

All Tasks, My Work and Project detail render the same view modes (list,
table, kanban, timeline, plan, graph, archive, backlog). The helpers that
resolve the active mode, its cookies and its per-mode context live here so
the page views stay thin.
"""

import collections
import datetime

from django.contrib.auth import get_user_model
from django.db.models import Count, Max, Min, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.functional import SimpleLazyObject

from apps.cycles.services import current_cycle, cycle_summary
from apps.projects.icons import color_class
from apps.tasks.models import Task
from apps.web import plan
from apps.web.filters import (
    resolve_show_archived,
    resolve_show_backlog,
    resolve_show_epic,
    resolve_show_milestone,
    workspace_plans_dates,
)
from apps.web.grouping import group_tasks
from apps.web.nav import resolve_active_workspace
from apps.workspaces.models import Workspace

User = get_user_model()


def _board_statuses(workspace):
    """Return the columns a workspace keeps, in board order.

    Args:
        workspace: The workspace in view, or ``None``.

    Returns:
        The kanban statuses, minus any the workspace retired.
    """
    return workspace.board_statuses() if workspace else Task.KANBAN_STATUS_VALUES


def _retired_statuses(workspace):
    """Return the columns a workspace has turned off.

    Hiding and retiring are different things and the board treats them
    differently: the backlog toggle hides planned and ready client-side
    so flipping it is instant, while a retired column is not rendered at
    all — there is nothing to toggle back.

    Args:
        workspace: The workspace in view, or ``None``.

    Returns:
        A set of status keys to leave out of the board.
    """
    return set(Task.KANBAN_STATUS_VALUES) - set(_board_statuses(workspace))


_VIEW_MODES = {"overview", "kanban", "table", "list", "timeline", "plan", "graph", "backlog", "archive"}
# Views that work on a phone. Kanban, table, plan and graph need a wide
# screen; a phone that asks for one of them gets the list instead.
PHONE_VIEW_MODES = {
    "overview",
    "list",
    "backlog",
    "archive",
}


def _timeline_context(table_tasks, today):
    """Build the timeline (Gantt) context from an already-filtered list.

    Shared by ``AllTasksView`` and ``ProjectDetailView`` so both derive
    the row order and chart window identically. Tasks sort by
    ``start_date`` (nulls last), then ``due_date`` (nulls last). The
    chart window spans the earliest..latest dated task padded by a week
    each side, at least 90 days wide; it falls back to ``today`` when no
    task carries a date.

    Args:
        table_tasks: The filtered task list (reused, not re-queried).
        today: ``date`` used as the chart anchor / fallback window.

    Milestones ride along as markers: a milestone is a date, and a plan
    that draws the work but not the dates it aims at makes the reader do
    the arithmetic. They are read off the projects actually on screen —
    the dates that matter here are the ones whose scope touches this
    work. See docs/decisions/0037-milestones.md.

    Returns:
        A context dict with ``timeline_tasks`` + ``chart_start_iso`` /
        ``chart_end_iso`` / ``today_iso`` + ``timeline_milestones``.
    """
    timeline_tasks = sorted(
        table_tasks,
        key=lambda t: (
            t.start_date is None,
            t.start_date or datetime.date.max,
            t.end_date is None,
            t.end_date or datetime.date.max,
            t.due_date is None,
            t.due_date or datetime.date.max,
        ),
    )
    all_dates = [d for t in timeline_tasks for d in (t.start_date, t.end_date, t.due_date) if d]
    raw_min = min(all_dates) if all_dates else today
    raw_max = max(all_dates) if all_dates else today
    chart_start = raw_min - datetime.timedelta(days=7)
    chart_end = max(raw_max + datetime.timedelta(days=14), chart_start + datetime.timedelta(days=90))
    return {
        "timeline_tasks": timeline_tasks,
        # The chart draws rows, and a row is a task or — on the Plan tab —
        # a group it belongs to. Both columns iterate this one list so the
        # left labels and the bars stay in lockstep.
        "timeline_rows": [{"kind": "task", "task": task, "indent": 0} for task in timeline_tasks],
        "chart_start_iso": chart_start.isoformat(),
        "chart_end_iso": chart_end.isoformat(),
        "today_iso": today.isoformat(),
        # Lazy: the timeline partial renders only in the timeline view,
        # and All Tasks must not pay a query for a chart nobody opened.
        "timeline_milestones": SimpleLazyObject(
            lambda: _timeline_milestones(timeline_tasks, chart_start, chart_end),
        ),
    }


def _timeline_milestones(tasks, chart_start, chart_end):
    """Return the milestones to mark on a timeline's window.

    Scoped to the projects the drawn work lives in and to the window the
    chart actually shows: a marker for a date nobody can see is a query
    for nothing.

    Args:
        tasks: The tasks the timeline draws.
        chart_start: First day of the chart window.
        chart_end: Last day of the chart window.

    Returns:
        A list of milestones, soonest date first.
    """
    from apps.milestones.models import Milestone

    project_ids = {task.project_id for task in tasks}
    if not project_ids:
        return []
    return list(
        Milestone.objects.filter(
            projects__in=project_ids,
            target_date__gte=chart_start,
            target_date__lte=chart_end,
        )
        .distinct()
        .order_by(
            "target_date",
            "id",
        )[:30],
    )


def _plan_context(request, tasks, today, project=None) -> dict:
    """Build the Plan tab's two-level cut of a project's work.

    One question the boards cannot answer: how this project's work sits
    inside what it has committed to. A milestone holds epics and an epic
    spans milestones, so which dimension leads is the knob, and the rows
    come back flat for one template loop (see :mod:`apps.web.plan`).

    Args:
        request: The active request, for the chosen cut.
        tasks: The project's filtered tasks.
        today: Reference date.
        project: The project in view, or ``None`` across the workspace.

    Returns:
        A context dict with ``plan_rows``, the chosen ``plan_cut`` and
        the knob's options.
    """
    cut = plan.resolve_cut(request)
    render_mode = plan.resolve_render(request)
    context = {
        "plan_cut": cut,
        "plan_cut_label": plan.CUT_LABELS[cut],
        "plan_heading": plan.CUT_HEADINGS[cut],
        "plan_cuts": [{"key": key, "label": label} for key, label in plan.CUT_LABELS.items()],
        # Inside a project the Progress column carries two numbers, and the
        # header has to say which is which.
        "plan_in_project": project is not None,
        # ``plan_columns`` itself comes from ``filter_sidebar_context``,
        # which resolves it for the Display menu — one source, so the menu
        # and the grid cannot disagree.
        "plan_render": render_mode,
        "plan_renders": [{"key": key, "label": label} for key, label in plan.RENDERS.items()],
    }
    rows = plan.build_plan_rows(tasks, cut, today, project=project)
    context["plan_rows"] = rows
    # The header's count line, in the design's words: how many dates this
    # plan is about, and how much work counts towards them.
    # Counted off the work, not off the rows: the flat cut draws no group
    # rows at all and would otherwise report no milestones.
    context["plan_milestone_count"] = len({row["task"].milestone_id for row in rows if row["kind"] == "task"} - {None})
    context["plan_counted"] = sum(1 for row in rows if row["kind"] == "task")
    context["plan_has_groups"] = any(row["kind"] == "group" for row in rows)
    if project is None:
        # Across the workspace, how much of the plan several projects
        # share. The design put a strip of project chips here too; this
        # page already has a project facet in the filter dock, and a
        # second list of every project is a wall, not a header.
        context.update(_plan_shared_count(request))
    if render_mode == "timeline":
        # The Gantt, with the cut's own rows in place of a flat task list:
        # a group draws as a marker (a milestone's date) or a thin span
        # (an epic's window), a task draws as the bar it draws everywhere.
        context.update(_timeline_context(tasks, today))
        context["timeline_rows"] = rows
    return context


def _plan_shared_count(request) -> dict:
    """Count the milestones that several projects aim at.

    The one thing the workspace-wide plan knows that a project's own
    plan cannot: how much of the plan is shared. Everything else about
    "which projects" is the filter dock's job.

    Args:
        request: The active request.

    Returns:
        ``{"plan_shared_count": n}``, or empty without a workspace.
    """
    from apps.milestones.models import Milestone

    workspace = resolve_active_workspace(request)
    if workspace is None:
        return {}
    shared = sum(
        1
        for milestone in Milestone.objects.filter(workspace=workspace).prefetch_related("projects")
        if milestone.projects.count() > 1
    )
    return {"plan_shared_count": shared}


def _resolve_list_axis(request, *, default, options):
    """Resolve the List view group axis: querystring → cookie → default.

    ``options`` is the set of axis keys valid for the current page
    (e.g. My Work disallows ``assignee``, project pages disallow
    ``project``). The cookie name is ``acta_list_axis_<page>`` so
    each page remembers its own choice.
    """
    raw = request.GET.get("axis")
    if raw in options:
        return raw
    cookie_pref = request.COOKIES.get("acta_list_axis")
    return cookie_pref if cookie_pref in options else default


_LIST_AXIS_LABELS = {
    "deadline": "Deadline",
    "status": "Status",
    "priority": "Priority",
    "assignee": "Assignee",
    "project": "Project",
    "cycle": "Cycle",
    "epic": "Epic",
    "milestone": "Milestone",
}


def _cycle_banner(request):
    """Resolve the active-cycle header context, or ``None``.

    Renders only when the view is filtered to **exactly one** concrete
    cycle — ``?cycle=active`` or a single ``?cycle=<id>``. Backlog,
    multi-cycle, and no-cycle views get no banner. The returned dict is
    the cycle plus its :func:`apps.cycles.services.cycle_summary`
    counters, ready to flatten into the template context.

    Args:
        request: The active ``HttpRequest``.

    Returns:
        A context dict (``cycle`` + summary keys), or ``None``.
    """
    values = request.GET.getlist("cycle")
    if len(values) != 1 or values[0] == "backlog":
        return None
    workspace = resolve_active_workspace(request)
    if workspace is None or not workspace.cycle_config()["enabled"]:
        return None
    value = values[0]
    if value == "active":
        cycle = current_cycle(workspace)
    else:
        try:
            cycle = workspace.cycles.filter(pk=int(value)).first()
        except (TypeError, ValueError):
            cycle = None
    if cycle is None:
        return None
    return {"cycle": cycle, **cycle_summary(cycle)}


def _iso_day(value):
    """Return ``YYYY-MM-DD`` for a date or datetime, or ``None``."""
    if value is None:
        return None
    return (value.date() if hasattr(value, "date") else value).isoformat()


# Above this many tasks in scope, the isolated ones are left out of the
# payload and the "show all" switch pays for a refetch instead. A project
# never reaches it; a busy workspace does, and nobody wants a third of a
# megabyte of JSON for a board they may not even scroll.
GRAPH_FULL_PAYLOAD_LIMIT = 400


def _graph_context(scope, *, user, workspace, include_all=False):
    """Build the relationship-graph payload for a project or a workspace.

    Nodes are the live tasks in ``scope`` plus any task on the far end of
    a link that the user can also see — a blocker sitting in a
    neighbouring project is exactly what this view exists to surface, so
    it is drawn and marked ``external``. Edges are the two link kinds plus
    parent/subtask.

    Isolated tasks normally travel too, so the client's "show all" switch
    costs no round-trip. Past ``GRAPH_FULL_PAYLOAD_LIMIT`` tasks that
    stops being a bargain and only the connected ones are sent, with
    ``truncated`` telling the client to come back for the rest.

    Query count is flat whatever the size of the scope: the edges come
    straight off the through tables, and the nodes, their labels and their
    assignees are each fetched by id in one pass.

    Args:
        scope: Queryset of the tasks the board is about (already limited
            to live ones).
        user: Acting user; nodes outside their workspaces are dropped,
            along with any edge that would dangle as a result.
        workspace: Workspace whose running cycle the ``active`` filter
            chip refers to.
        include_all: Force every task into the payload regardless of the
            limit — set when the client asks for the full board.

    Returns:
        Context with ``graph_data`` (nodes + edges, ready for the
        client), plus the node / edge / connected counts.
    """
    live = scope
    project_ids = set(live.values_list("id", flat=True))
    epics_on = bool(workspace and workspace.epics_enabled)

    def _link_rows(manager):
        """Return ``(from_id, to_id)`` pairs touching this project."""
        return list(
            manager.through.objects.filter(
                Q(from_task_id__in=project_ids) | Q(to_task_id__in=project_ids),
            ).values_list("from_task_id", "to_task_id"),
        )

    blocks_rows = _link_rows(Task.blocks)
    related_rows = _link_rows(Task.related)
    parent_rows = list(live.filter(parent__isnull=False).values_list("id", "parent_id"))

    wanted = set(project_ids)
    for pairs in (blocks_rows, related_rows, parent_rows):
        for left, right in pairs:
            wanted.add(left)
            wanted.add(right)

    # ``distinct`` because the membership join multiplies a row per
    # membership the user holds in that workspace.
    rows = (
        Task.objects.work()
        .filter(
            id__in=wanted,
            archived_at__isnull=True,
            project__workspace__memberships__user=user,
        )
        .values(
            "id",
            "number",
            "title",
            "status",
            "priority",
            "size",
            "due_date",
            "start_date",
            "end_date",
            "completed_at",
            "created_at",
            "updated_at",
            "cycle_id",
            "assignee_id",
            "epic_id",
            "project_id",
            "project__slug_prefix",
            "project__name",
            "project__icon",
            "project__icon_color",
            "project__workspace__slug",
        )
        .distinct()
    )
    rows = list(rows)

    # Labels and assignees ride along because the card shows them — two
    # lookups by id, not one per card.
    labels_by_task = {}
    label_ids_by_task = {}
    for task_id, label_id, name, color in Task.labels.through.objects.filter(
        task_id__in=[row["id"] for row in rows],
    ).values_list("task_id", "label_id", "label__name", "label__color"):
        labels_by_task.setdefault(task_id, []).append({"n": name, "c": color})
        label_ids_by_task.setdefault(task_id, []).append(label_id)

    people = {
        person.id: {
            "name": person.display_name,
            "i": (person.display_name or person.username)[:1].upper(),
            "c": person.avatar_color,
        }
        for person in User.objects.filter(id__in={row["assignee_id"] for row in rows if row["assignee_id"]})
    }

    today = timezone.localdate()
    nodes = {
        row["id"]: {
            "id": row["id"],
            "slug": f"{row['project__slug_prefix']}-{row['number']}",
            "title": row["title"],
            "status": row["status"],
            "priority": row["priority"] or 0,
            "project": row["project__name"],
            "projectKey": row["project__slug_prefix"],
            "projectIcon": row["project__icon"] or "folder",
            "projectIconClass": color_class(row["project__icon_color"]),
            "external": row["id"] not in project_ids,
            "size": row["size"],
            "due": date_format(row["due_date"], "M j") if row["due_date"] else "",
            # Overdue and due-today are the two the card colours; working
            # them out here keeps the client free of date maths.
            "dueToday": row["due_date"] == today,
            "overdue": bool(row["due_date"] and row["due_date"] < today and row["status"] not in ("done", "cancelled")),
            "labels": labels_by_task.get(row["id"], []),
            "who": people.get(row["assignee_id"]),
            # Raw ids so the board can answer the filter sidebar, which
            # speaks in ids rather than names.
            "assigneeId": row["assignee_id"],
            # The epic is a region on the canvas rather than a node: it has
            # no edges of its own, so it rides on its tasks (ADR 0036).
            "epicId": row["epic_id"] if epics_on else None,
            "projectId": row["project_id"],
            "cycleId": row["cycle_id"],
            "labelIds": label_ids_by_task.get(row["id"], []),
            # The sidebar's date filter picks one of these by name, so all
            # six travel — as plain ISO days, which is what a range check
            # on the client needs.
            "dates": {
                "created": _iso_day(row["created_at"]),
                "updated": _iso_day(row["updated_at"]),
                "completed": _iso_day(row["completed_at"]),
                "start": _iso_day(row["start_date"]),
                "end": _iso_day(row["end_date"]),
                "due": _iso_day(row["due_date"]),
            },
            # Built here rather than client-side: the canonical path is
            # workspace-scoped, and a node can belong to another workspace.
            "url": reverse(
                "web_ws:task_detail",
                kwargs={
                    "workspace": row["project__workspace__slug"],
                    "slug_prefix": row["project__slug_prefix"],
                    "number": row["number"],
                },
            ),
        }
        for row in rows
    }

    edges = []
    seen = set()

    def _add_edge(source, target, kind):
        """Record one edge, skipping dangling and duplicate pairs."""
        if source not in nodes or target not in nodes or source == target:
            return
        # ``related`` is symmetrical, so Django stores both directions and
        # the pair must collapse to one undirected edge.
        key = (kind, frozenset((source, target))) if kind == "related" else (kind, source, target)
        if key in seen:
            return
        seen.add(key)
        edges.append({"source": source, "target": target, "kind": kind})

    for source, target in blocks_rows:
        _add_edge(source, target, "blocks")
    for source, target in related_rows:
        _add_edge(source, target, "related")
    for child, parent in parent_rows:
        _add_edge(parent, child, "parent")

    # Epics travel as metadata, not as nodes: the canvas draws each one as
    # a region around its tasks (ADR 0036), and the numbers it shows are
    # the epic's whole progress — not the part that fits on screen, which
    # is what tells a filtered region to say "2 of 12 match".
    epics_meta = []
    epic_ids = {row["epic_id"] for row in rows if row["epic_id"]} if epics_on else set()
    if epic_ids:
        rollup = {}
        for member in (
            Task.objects.work()
            # Done work still counts once the auto-archive job files it
            # away — see ``Task.epic_counted``.
            .filter(epic_id__in=epic_ids)
            .filter(Q(archived_at__isnull=True) | Q(status=Task.STATUS_DONE))
            .exclude(status=Task.STATUS_CANCELLED)
            .values("epic_id", "project_id", "project__name")
            .annotate(
                total=Count("id"),
                done=Count("id", filter=Q(status=Task.STATUS_DONE)),
                # The epic's span is its tasks' — it has no dates of its
                # own (ADR 0036), and the panel shows it next to progress.
                span_start=Min("start_date"),
                span_end=Max("end_date"),
            )
        ):
            rollup.setdefault(member["epic_id"], []).append(member)
        for epic in (
            Task.objects.epics()
            .filter(id__in=epic_ids)
            .values("id", "title", "number", "project__slug_prefix", "project__workspace__slug")
        ):
            members = rollup.get(epic["id"], [])
            epics_meta.append(
                {
                    "id": epic["id"],
                    "title": epic["title"],
                    "slug": f"{epic['project__slug_prefix']}-{epic['number']}",
                    "done": sum(m["done"] for m in members),
                    "total": sum(m["total"] for m in members),
                    "start": _iso_day(min((m["span_start"] for m in members if m["span_start"]), default=None)),
                    "end": _iso_day(max((m["span_end"] for m in members if m["span_end"]), default=None)),
                    # Per project, so the panel can say "4 on canvas · 6
                    # total" without a second request.
                    "projects": [
                        {"id": m["project_id"], "name": m["project__name"], "total": m["total"]} for m in members
                    ],
                    "url": reverse(
                        "web_ws:task_detail",
                        kwargs={
                            "workspace": epic["project__workspace__slug"],
                            "slug_prefix": epic["project__slug_prefix"],
                            "number": epic["number"],
                        },
                    ),
                },
            )

    connected = {node_id for edge in edges for node_id in (edge["source"], edge["target"])}
    for node_id, node in nodes.items():
        node["connected"] = node_id in connected

    active_cycle = (
        workspace.cycles.filter(
            start_date__lte=timezone.localdate(),
            end_date__gte=timezone.localdate(),
        ).first()
        if workspace
        else None
    )

    send_all = include_all or len(project_ids) <= GRAPH_FULL_PAYLOAD_LIMIT
    sent = list(nodes.values()) if send_all else [node for node in nodes.values() if node["connected"]]

    return {
        # Handed to ``json_script`` in the template, which does the encoding —
        # passing a pre-dumped string there would escape it a second time.
        "graph_data": {
            "nodes": sent,
            "edges": edges,
            "epics": epics_meta,
            "activeCycleId": active_cycle.id if active_cycle else None,
            "truncated": not send_all,
        },
        # The toolbar's "Gather epics" switch is pointless on a board with
        # no epics on it, so it is not rendered there.
        "graph_has_epics": bool(epics_meta),
        "graph_node_count": len(nodes),
        "graph_edge_count": len(edges),
        "graph_connected_count": len(connected),
    }


_BACKLOG_STALE_DAYS = 90


def _archive_context(tasks, *, today):
    """Build the Archive context: archived tasks grouped by month.

    Pulls archived rows out of the page's pre-filtered list (no extra
    query), sorts most-recent-first, and slices them into month buckets
    so the user reads "May 2026 / Apr 2026 / …". Each task is annotated
    with ``archived_age_days`` for the row chrome.

    Args:
        tasks: Pre-filtered list (typically the workspace / project
            scope) carrying both archived and active rows.
        today: ``date`` anchor for age calculation.

    Returns:
        Context dict with ``archive_sections`` (list of
        ``{"label", "tasks"}``), ``archive_total``, plus the label dicts
        ``_task_row.html`` reads on the lazy ``?panel=archive`` path
        where the full context isn't otherwise built.
    """
    archived = [task for task in tasks if task.archived_at is not None]
    archived.sort(key=lambda task: task.archived_at, reverse=True)
    for task in archived:
        task.archived_age_days = (today - timezone.localtime(task.archived_at).date()).days
    buckets = collections.OrderedDict()
    for task in archived:
        local = timezone.localtime(task.archived_at)
        key = (local.year, local.month)
        buckets.setdefault(key, []).append(task)
    sections = [
        {
            "key": f"{year:04d}-{month:02d}",
            "label": datetime.date(year, month, 1).strftime("%B %Y"),
            "tasks": rows,
        }
        for (year, month), rows in buckets.items()
    ]
    return {
        "archive_sections": sections,
        "archive_total": len(archived),
        "status_labels": Task.STATUS_LABELS,
        "priority_labels": dict(Task.PRIORITY_CHOICES),
        "today": today,
    }


def _backlog_context(tasks, *, today):
    """Build the Backlog grooming context: planned + ready tasks.

    The backlog is the pre-cycle zone — ``ready`` (groomed, pullable) on
    top, ``planned`` (raw) below. Reuses the page's already-filtered task
    list (no extra query) and narrows it to those two statuses, ordered
    priority-first then oldest-first. Each task is decorated with
    ``backlog_age_days`` and ``is_stale`` (a planned task untouched for
    90+ days). Staleness keys off ``status_since`` when the queryset
    carries it (project detail), else ``created_at`` (All Tasks).

    Args:
        tasks: The page's filtered task list (any statuses; filtered here).
        today: ``date`` anchor for age / staleness.

    Returns:
        A context dict with ``backlog_sections`` (Ready, then Planned) +
        ``backlog_total`` and the label dicts ``_task_row.html`` needs.
    """
    cutoff = today - datetime.timedelta(days=_BACKLOG_STALE_DAYS)
    backlog = sorted(
        (t for t in tasks if t.status in (Task.STATUS_PLANNED, Task.STATUS_READY)),
        key=lambda t: (-(t.priority or 0), t.created_at),
    )
    for task in backlog:
        since = getattr(task, "status_since", None)
        anchor = since.date() if since else task.created_at.date()
        task.backlog_age_days = (today - anchor).days
        task.is_stale = task.status == Task.STATUS_PLANNED and anchor <= cutoff
    sections = group_tasks(backlog, "status")
    # Ready first (pullable), Planned below (raw backlog) — Vox's order.
    sections.sort(key=lambda s: 0 if s["key"] == Task.STATUS_READY else 1)
    return {
        "backlog_sections": sections,
        "backlog_total": len(backlog),
        # ``_task_row.html`` needs these; the lazy ``?panel=backlog`` path
        # returns before the full context sets them.
        "status_labels": Task.STATUS_LABELS,
        "priority_labels": dict(Task.PRIORITY_CHOICES),
        "today": today,
    }


def _optional_axes(base_keys, workspace):
    """Append the axes a workspace has switched on.

    ``cycle`` only means something where cadence runs, and ``epic`` only
    where epics do; offering either otherwise is a tab that groups
    everything into one bucket. ``base_keys`` is returned unchanged for a
    workspace that runs neither.

    Args:
        base_keys: The page's default axis-key tuple.
        workspace: The active / project :class:`Workspace`, or ``None``.

    Returns:
        A tuple of axis keys with the enabled optional ones appended.
    """
    keys = tuple(base_keys)
    if workspace is None:
        return keys
    if workspace.cycle_config()["enabled"]:
        keys = (*keys, "cycle")
    if workspace.epics_enabled:
        keys = (*keys, "epic")
    # No switch for milestones: having one is the switch. A workspace
    # that has never planned a date gets no axis, and the first milestone
    # someone creates brings it along. The EXISTS is memoised on the
    # workspace, because the Display menu and the table column ask the
    # same question on the same render.
    if workspace_plans_dates(workspace):
        keys = (*keys, "milestone")
    return keys


def _show_epic_column(request, workspace):
    """Whether the table should render its optional Epic column.

    Off wherever epics are off: a column of dashes is worse than no
    column, and the Display menu does not offer the toggle there either.

    Args:
        request: The active ``HttpRequest``.
        workspace: The workspace in scope, or ``None``.

    Returns:
        ``True`` when the column should render.
    """
    if workspace is None or not workspace.epics_enabled:
        return False
    return resolve_show_epic(request) == "1"


def _column_flags(request, workspace) -> dict:
    """What optional columns the table may render, and which are hidden.

    Two different questions. ``*_enabled`` says the workspace can fill the
    column at all — a board with no epics gets none, and the markup is
    never emitted. ``show_*`` is the viewer's Display toggle, and it only
    hides: the cells render either way, because the toggle runs
    client-side and a server-gated column appeared only after a reload.
    It governs the chip on list rows and kanban cards too, which is the
    whole of what it means on a board with no table.

    Args:
        request: The active ``HttpRequest``.
        workspace: The workspace in scope, or ``None``.

    Returns:
        ``epics_enabled`` / ``milestones_enabled`` / ``show_epic`` /
        ``show_milestone``.
    """
    show_epic = _show_epic_column(request, workspace)
    show_milestone = _show_milestone_column(request, workspace)
    return {
        "epics_enabled": bool(workspace and workspace.epics_enabled),
        "milestones_enabled": workspace_plans_dates(workspace),
        "show_epic": show_epic,
        "show_milestone": show_milestone,
        # The templates hide, never show: a page that never computes these
        # (My Work, the task modal) must not accidentally hide a chip
        # because a flag it does not set reads as false.
        "hide_epic": not show_epic,
        "hide_milestone": not show_milestone,
    }


def _show_milestone_column(request, workspace):
    """Whether the table should render its optional Milestone column.

    Off wherever no date has ever been planned: having a milestone is the
    switch, the same rule the grouping axis follows, so a workspace that
    plans no dates is never offered a column of dashes.

    Args:
        request: The active ``HttpRequest``.
        workspace: The workspace in scope, or ``None``.

    Returns:
        ``True`` when the column should render.
    """
    if not workspace_plans_dates(workspace):
        return False
    return resolve_show_milestone(request) == "1"


def _table_colspan(ctx):
    """Count the table's columns for the empty-state row.

    Eight fixed plus whichever optional ones this render carries. Counted
    here rather than in the template because three optional columns is
    where an inline ``{% if %}`` chain stops being readable — and stops
    being right.

    Args:
        ctx: The context the table renders from.

    Returns:
        The number of columns the ``colspan`` should span.
    """
    # What is rendered, not what is shown: a hidden column still occupies
    # a cell in every row, so an empty-state row has to span it.
    optional = ("show_labels", "show_project", "epics_enabled", "milestones_enabled")
    return 8 + sum(1 for key in optional if ctx.get(key))


def _list_axis_options(option_keys, active_key):
    """Render-ready axis tabs for the List view picker.

    Returns a list of ``{"key", "label", "active"}`` dicts in the
    requested order so the template can render them as a tab group.
    """
    return [{"key": key, "label": _LIST_AXIS_LABELS[key], "active": key == active_key} for key in option_keys]


def _resolve_view_mode(
    request,
    *,
    default,
    allow_overview=False,
    allow_backlog=False,
    allow_archive=False,
    allow_graph=False,
    allow_plan=False,
):
    """Resolve view_mode in the canonical order.

    Order: ``?view=`` querystring → ``acta_view_mode`` cookie → page
    default. Anything that doesn't validate falls back to ``default``.
    On a phone (see ``_is_phone``) only ``PHONE_VIEW_MODES`` validate and
    the fallback is the list.
    Used by AllTasksView (default ``table``) and ProjectDetailView
    (default ``kanban``) so both share the same persistence flow.

    Args:
        request: The active ``HttpRequest``.
        default: Fallback mode for the page when neither querystring
            nor cookie carries a valid value.
        allow_overview: When True ``"overview"`` is a valid value
            (project detail). All Tasks rejects it since there's no
            single project to show an overview of.
        allow_backlog: When True ``"backlog"`` is a valid value
            (project detail's grooming tab). All Tasks rejects it.
        allow_archive: When True ``"archive"`` is a valid value
            (the read-only browser for archived tasks).
        allow_graph: When True ``"graph"`` is a valid value (the
            relationship map) — scoped to the project on project detail
            and to the active workspace on All Tasks.
        allow_plan: When True ``"plan"`` is a valid value — the
            two-level cut of a project's work against what it has
            committed to.

    Returns:
        One of ``"overview"`` / ``"kanban"`` / ``"table"`` / ``"list"`` /
        ``"plan"`` / ``"graph"`` / ``"backlog"`` / ``"archive"``.
    """
    allowed = {"kanban", "table", "list"}
    if allow_overview:
        allowed.add("overview")
    if allow_backlog:
        allowed.add("backlog")
    if allow_archive:
        allowed.add("archive")
    if allow_graph:
        allowed.add("graph")
    if allow_plan:
        allowed.add("plan")
    if _is_phone(request):
        allowed &= PHONE_VIEW_MODES
        default = default if default in allowed else "list"
    view_mode = _fold_timeline(request.GET.get("view"), allowed)
    if view_mode in allowed:
        return view_mode
    cookie_pref = _fold_timeline(request.COOKIES.get("acta_view_mode"), allowed)
    return cookie_pref if cookie_pref in allowed else default


def _is_phone(request):
    """Tell whether the request comes from a phone-width screen.

    The pre-paint script in ``base.html`` keeps an ``acta_phone`` cookie
    in step with the ``(max-width: 767px)`` media query, so the server
    can pick a view that fits before the first byte is rendered.

    Args:
        request: The active ``HttpRequest``.

    Returns:
        True when the last page load ran on a screen narrower than 768px.
    """
    return request.COOKIES.get("acta_phone") == "1"


def _fold_timeline(view_mode, allowed):
    """Resolve the retired ``timeline`` view onto the Plan tab.

    The Plan tab draws the same gantt — its ``Flat`` cut in the Timeline
    render *is* the old tab — so the design carries one tab, not two, and
    so do we. Links, bookmarks and the persisted cookie still say
    ``timeline``; they land on the Plan rather than on the page default.
    ``apps.web.plan.resolve_render`` reads the same value and opens the
    gantt rather than the tree.

    Args:
        view_mode: The raw value from the querystring or the cookie.
        allowed: The view modes this page accepts.

    Returns:
        ``"plan"`` for ``"timeline"`` where the page has a Plan, the
        value unchanged otherwise.
    """
    if view_mode == "timeline" and "plan" in allowed:
        return "plan"
    return view_mode


def _params_with_archive_cookie(request):
    """Return a mutable copy of ``request.GET`` with the persisted
    ``show_archived`` cookie merged in.

    Querystring still wins — the user can flip the toggle in either
    direction for one request and the cookie tracks it. Views call
    this before handing params to ``apply_task_filters`` /
    ``filter_sidebar_context`` so the cookie default doesn't have to
    be re-implemented in either.
    """
    params = request.GET.copy()
    if "show_archived" not in params:
        params["show_archived"] = resolve_show_archived(request)
    return params


def _params_with_all_tasks_cookies(request):
    """All Tasks variant: also merges the ``show_backlog`` cookie.

    All Tasks gates planned/ready server-side (``default_show_backlog
    =False`` in ``apply_task_filters``), so the user's Show-backlog
    toggle must reach the server. ``acta.js`` deliberately keeps
    ``show_backlog`` out of the URL (the toggle is client-side; see
    the ``replaceState`` comment in ``applyClientFilters``), so the
    cookie is the only channel — merge it into ``params`` here.

    Other pages (Project detail, My Work) leave planned/ready in the
    queryset by default and rely on ``rowMatches`` for client-side
    hiding, so they keep using :func:`_params_with_archive_cookie`
    untouched.
    """
    params = _params_with_archive_cookie(request)
    if "show_backlog" not in params:
        params["show_backlog"] = resolve_show_backlog(request)
    return params


def _persist_archive_cookie(response, params):
    """Stamp ``acta_show_archived`` on ``response`` to remember the
    current toggle state for the next request.

    Long max-age (1 year) so the toggle outlives sessions. Same-site
    Lax because filter submits are first-party GETs.
    """
    value = "1" if "1" in params.getlist("show_archived") else "0"
    response.set_cookie(
        "acta_show_archived",
        value,
        max_age=60 * 60 * 24 * 365,
        samesite="Lax",
    )
    return response


def _wip_context(workspace):
    """Resolve a workspace's WIP policy into ``(mode, limits, over_by_status)``.

    ``mode`` / ``limits`` come straight from :meth:`Workspace.wip_config`.
    For ``personal`` mode it also counts each member's **active**
    (non-archived, non-done/cancelled) tasks per limited status across
    the whole workspace and returns, per status, the ``{user_id: count}``
    of members who are over their per-person cap — one grouped query.

    Args:
        workspace: The active :class:`Workspace`, or ``None``.

    Returns:
        ``(mode, limits, over_by_status)``; ``over_by_status`` is empty
        outside personal mode.
    """
    if workspace is None:
        return Workspace.WIP_OFF, {}, {}
    mode, limits = workspace.wip_config()
    over_by_status: dict[str, dict[int, int]] = {}
    if mode == Workspace.WIP_PERSONAL and limits:
        rows = (
            Task.objects.work()
            .filter(
                project__workspace=workspace,
                archived_at__isnull=True,
                assignee__isnull=False,
                status__in=list(limits.keys()),
            )
            .values("status", "assignee_id")
            .annotate(n=Count("id"))
        )
        for row in rows:
            cap = limits.get(row["status"])
            if cap and row["n"] > cap:
                over_by_status.setdefault(row["status"], {})[row["assignee_id"]] = row["n"]
    return mode, limits, over_by_status


def _build_kanban_columns(
    tasks,
    today=None,
    wip_mode=None,
    wip_limits=None,
    over_by_status=None,
    hide_statuses=None,
    counts=None,
):
    """Build the kanban column dicts from an already-materialised task
    list — single pass over ``tasks`` bucketing by status and
    accumulating per-column substatus stats (``overdue_count``,
    ``active_avatars`` for the header avatar stack, ``done_this_week``
    for the Done column trend line).

    Iterates ``Task.KANBAN_STATUS_VALUES`` so the terminal
    ``cancelled`` status gets no column — cancelled cards drop off the
    board (the queryset already hides them, this is a belt-and-braces
    skip). All in-memory work, no DB hits. ``tasks`` is whatever the
    caller already paid for; this just shape-shifts it for the template.

    WIP limits come from the **workspace** policy (see
    :meth:`Workspace.wip_config`):

    * ``column`` mode — ``wip_limits[status]`` is a team cap on the
      column; the column gets ``limit`` / ``over_limit`` / ``fill_pct``
      for the ``N/limit`` fraction + capacity bar.
    * ``personal`` mode — ``over_by_status[status]`` maps the user ids
      who hold more than their per-person limit in that status
      (workspace-wide); the column flags how many of them appear here so
      their avatars can be ringed.

    Args:
        tasks: Materialised task list (one board's worth).
        today: Date anchor for overdue / done-this-week buckets.
        wip_mode: ``"column"`` / ``"personal"`` / ``None``.
        wip_limits: ``{status_key: max}`` for column mode.
        over_by_status: ``{status_key: {user_id: count}}`` for personal mode.
        hide_statuses: Statuses the workspace retired; they get no column.
        counts: ``{status_key: count}`` for a board whose cards arrive as
            JSON (ADR 0039). The columns are then built empty, sized by
            these counts, and the client fills in cards and header stats.
    """
    wip_limits = wip_limits or {}
    over_by_status = over_by_status or {}
    today = today or datetime.date.today()
    week_ago = today - datetime.timedelta(days=7)

    buckets: dict[str, list] = {status: [] for status in Task.KANBAN_STATUS_VALUES}
    overdue: dict[str, int] = {status: 0 for status in Task.KANBAN_STATUS_VALUES}
    avatars: dict[str, dict[int, "User"]] = {status: {} for status in Task.KANBAN_STATUS_VALUES}
    done_this_week = 0

    for t in tasks:
        status = t.status if t.status in buckets else None
        if status is None:
            continue
        buckets[status].append(t)
        if t.due_date and t.due_date < today and status != Task.STATUS_DONE:
            overdue[status] += 1
        col_avs = avatars[status]
        if t.assignee_id and t.assignee_id not in col_avs and len(col_avs) < 4:
            col_avs[t.assignee_id] = t.assignee
        if status == Task.STATUS_DONE and t.updated_at.date() >= week_ago:
            done_this_week += 1
        # Aging WIP: days the card has sat in its current column, from the
        # ``status_since`` annotation (last status change), for active
        # statuses only — a settled Done card isn't "aging". Drives the
        # card's left-edge age bar. ``None`` when not annotated / done.
        # ``status_since`` is annotated on the queryset only when the
        # caller paid for it: ``ProjectDetailView.get_context_data`` adds
        # the ``Subquery`` (last ``task.status_changed`` activity row),
        # while ``_user_task_qs`` (used by All Tasks / My Work) does not.
        # So the aging bar is project-scoped by construction; cross-
        # project kanban renders without it. Intentional — see
        # ``_task_card.html`` aging-WIP comment for the rationale.
        t.age_days = None
        since = getattr(t, "status_since", None)
        if status != Task.STATUS_DONE and since is not None:
            t.age_days = (today - since.date()).days

    def _limit_for(status):
        try:
            return int(wip_limits.get(status) or 0)
        except (TypeError, ValueError):
            return 0

    is_column = wip_mode == "column"
    is_personal = wip_mode == "personal"
    hide_statuses = hide_statuses or set()
    columns = []
    for status in Task.KANBAN_STATUS_VALUES:
        if status in hide_statuses:
            continue
        count = counts.get(status, 0) if counts is not None else len(buckets[status])
        limit = _limit_for(status) if is_column else 0
        over_members = over_by_status.get(status, {}) if is_personal else {}
        columns.append(
            {
                "key": status,
                "label": Task.STATUS_LABELS[status],
                "tasks": buckets[status],
                "count": count,
                "overdue_count": overdue[status],
                "active_avatars": list(avatars[status].values()),
                "done_this_week": done_this_week if status == Task.STATUS_DONE else 0,
                # Column-mode WIP (team cap on the column).
                "limit": limit,
                "over_limit": bool(limit) and count > limit,
                "at_limit": bool(limit) and count == limit,
                "fill_pct": min(100, round(count * 100 / limit)) if limit else 0,
                # Personal-mode WIP: {user_id: count} of members over their
                # per-person cap in this status (workspace-wide).
                "over_member_count": len(over_members),
                "over_members_map": over_members,
            }
        )
    return columns
