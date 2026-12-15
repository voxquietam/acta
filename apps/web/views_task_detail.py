"""Task detail page, its HTMX fragments and the helpers they share.

The pickers, timeline and comment helpers here are reused by the inline
edit, link, attachment and comment endpoints in the sibling modules.
"""

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.functional import SimpleLazyObject
from django.views.generic import DetailView

from apps.activity.models import ActivityLog
from apps.comments.models import Comment
from apps.cycles.models import Cycle
from apps.cycles.services import ensure_cycles
from apps.labels.models import Label
from apps.labels.services import grouped_labels
from apps.milestones import services as milestone_services
from apps.projects.models import Project
from apps.reactions.services import attach_reactions, summarize_reactions
from apps.tasks import similarity
from apps.tasks.models import Task
from apps.web.filters import filter_sidebar_context
from apps.web.nav import set_active_workspace
from apps.web.url_scoping import request_workspace_slug, task_path
from apps.web.views_common import (
    AmbiguousSlug,
    _canonical_redirect,
    _get_user_task_or_404,
    _is_workspace_admin,
    _render_disambiguation,
    _resolve_task_or_404,
    _resolve_task_preferring_active,
    _user_task_qs,
)
from apps.web.views_list_context import _build_kanban_columns
from apps.workspaces.models import WorkspaceMember

User = get_user_model()


class TaskDetailView(LoginRequiredMixin, DetailView):
    """Single-task page at ``/projects/<slug_prefix>/<number>/``."""

    context_object_name = "task"
    template_name = "web/projects/task_detail.html"

    def get_template_names(self):
        """Pick modal-mode template when ``?modal=1`` is set.

        The HTMX-driven row click in tables / kanban cards fetches the
        task URL with ``?modal=1`` so the response is just the modal
        shell + body partial, ready to drop into ``#modal-root``.
        Direct URL load (no querystring) returns the full page so
        shared links still open as a regular task page.
        """
        if self.request.GET.get("modal") == "1":
            return ["web/projects/task_detail_modal.html"]
        # An epic's page is its board. The usual rail of status, size and
        # due date would be mostly empty on one — those come from the
        # tasks it collects — and the tasks are what a person opened it
        # for. See docs/decisions/0036-epics.md.
        if self.object is not None and self.object.kind == Task.KIND_EPIC:
            return ["web/projects/epic_detail.html"]
        return [self.template_name]

    def get_object(self, queryset=None):
        """Resolve the task by slug_prefix + number, 404 if foreign.

        Adds ``reporter``, ``parent`` and ``recurrence`` to the base
        queryset's ``select_related`` — all appear on this page (rail's
        "reporter" line, the "subtask of …" breadcrumb, and the
        recurring-series badge in the title cell). The base
        ``_user_task_qs`` omits them so the common table / kanban / list
        views don't pay for joins they never use.

        May raise :class:`AmbiguousSlug`, which :meth:`get` turns
        into a choice page rather than a guess.

        Opening the full page also pulls the task's workspace into focus,
        the way :class:`ProjectDetailView` does for a project — otherwise
        following a link into another workspace left the sidebar, All
        Tasks and every scoped view pointing somewhere else than the task
        on screen. The modal is excluded on purpose: it opens *over* a
        board as a peek, so swapping the whole app's context underneath
        it would be jarring.
        """
        task = _resolve_task_or_404(
            _user_task_qs(self.request.user).select_related("reporter", "parent", "recurrence")
            # Links panel + Blocked badge read all three link sets; the
            # ``__project`` hop is needed because each chip renders the
            # linked task's slug (prefix + number).
            .prefetch_related("blocked_by__project", "blocks__project", "related__project"),
            self.request.user,
            self.kwargs["slug_prefix"],
            self.kwargs["number"],
            # Path segment first, ``?w=`` as the legacy fallback.
            request_workspace_slug(self.request) or self.request.GET.get("w"),
        )
        if self.request.GET.get("modal") != "1":
            set_active_workspace(self.request, task.project.workspace)
        return task

    def get(self, request, *args, **kwargs):
        """Render the task, redirect to its canonical URL, or ask which one.

        The chooser is only reachable when the viewer belongs to both
        workspaces that share the prefix — anything they can't see was
        already filtered out of the queryset, and a single remaining
        candidate opens directly. So it appears exactly when a real choice
        exists.
        """
        try:
            self.object = self.get_object()
        except AmbiguousSlug as exc:
            return _render_disambiguation(
                request,
                slug=f"{kwargs['slug_prefix']}-{kwargs['number']}",
                options=[
                    {
                        "workspace": task.project.workspace.name,
                        "project": task.project.name,
                        "title": task.title,
                        "url": task_path(task),
                    }
                    for task in exc.matches
                ],
            )
        canonical = _canonical_redirect(request, task_path(self.object))
        if canonical is not None:
            return canonical
        return self.render_to_response(self.get_context_data(object=self.object))

    def get_context_data(self, **kwargs):
        """Attach subtasks, comments, activity timeline, and the merged
        modal timeline that interleaves comments with non-comment
        activity events sorted by ``created_at``.

        The merged timeline is consumed by the modal-mode body template
        (``_task_detail_modal_body.html``). Comment activity events
        (``comment.*``) are filtered out of the merge because the
        comments themselves carry the body — keeping both would render
        each post twice.
        """
        ctx = super().get_context_data(**kwargs)
        task = self.object
        ctx["subtasks"] = list(
            task.subtasks.select_related("assignee", "project__workspace").order_by("number"),
        )
        user_id = self.request.user.id
        ctx["comments"] = _task_comments(task, user_id)
        task.reaction_summary = summarize_reactions(
            target_field="task",
            ids=[task.id],
            user_id=user_id,
        ).get(task.id, [])
        ctx["activity"] = _task_activity(task)
        non_comment_activity = [e for e in ctx["activity"] if _timeline_event(e)]
        ctx["timeline"] = _sort_timeline(ctx["comments"], non_comment_activity)
        ctx["status_labels"] = Task.STATUS_LABELS
        ctx["priority_labels"] = dict(Task.PRIORITY_CHOICES)
        ctx["is_favourite_task"] = self.request.user.favourite_tasks.filter(pk=task.pk).exists()
        ctx.update(task_picker_context(task))
        if task.kind == Task.KIND_EPIC:
            ctx.update(_epic_board_context(task, self.request))
        return ctx


def _epic_board_context(epic, request):
    """Build the board an epic's page is made of.

    Reuses the kanban the rest of the app already has: ``_build_kanban_
    columns`` is a pure in-memory bucketer over the same six statuses,
    with no project assumptions, and ``_kanban.html`` brings drag-to-
    change-status, collapsible columns, WIP limits and the live insert
    with it. The only thing this adds is the order inside a column —
    blocked first, so what is stuck rises to the top of the column it is
    actually in. Moving it to a "Blocked" column would trade "how far
    along is this" for "what is stuck"; the board has to answer both.

    Args:
        epic: The epic whose tasks to lay out.
        request: The active ``HttpRequest``, for the filter dock.

    Returns:
        A context dict with the kanban ``columns`` plus the rollup, the
        date span, which projects carry the work, and the filter dock.
    """
    # Archived members are always rendered and hidden by the client pass
    # (``data-archived`` on the card, the dock's "Archived tasks" tick),
    # so the toggle works without a round trip — the dock cancels those
    # anyway. Scoped to one epic, this is a handful of extra cards, not
    # the workspace's whole archive.
    members = list(
        epic.epic_members(include_archived=True)
        .select_related("project", "assignee", "epic", "milestone")
        .prefetch_related("labels", "blocks", "blocked_by", "subtasks")
        .order_by("project__slug_prefix", "number"),
    )
    members.sort(key=lambda task: not task.is_blocked)
    # Which teams are carrying this, and how much each. The point of an
    # epic is that the answer spans projects, so the page says it.
    # Counted, not drawn: the archived members ride along for the toggle,
    # but the numbers follow ``Task.epic_counted`` — done work counts
    # wherever it is filed, shelved work counts nowhere.
    counted = [t for t in members if t.archived_at is None or t.status == Task.STATUS_DONE]
    by_project: dict[str, dict] = {}
    for task in counted:
        row = by_project.setdefault(
            task.project.slug_prefix,
            {"project": task.project, "total": 0, "done": 0},
        )
        row["total"] += 1
        if task.status == Task.STATUS_DONE:
            row["done"] += 1
    done, total = epic.epic_counts
    start, end = epic.epic_span
    # Where the epic's work sits, and where it could be committed — both
    # read off the tasks, because an epic stores no milestone of its own
    # (ADR 0037). ``counted`` already excludes the shelved members.
    milestone_rows = milestone_services.epic_milestone_rows(counted)
    milestone_targets = milestone_services.epic_milestone_targets(epic.project.workspace, counted)
    # The dock belongs here as much as on any board, and the project axis
    # matters more: an epic is the one board whose cards come from
    # several. Status is hidden the way it is on any kanban — the columns
    # already are the status.
    # The backlog shows by default here and the toggle is offered: an
    # epic is a plan, and the work it has not started is the part a
    # person opened it to see. Everywhere else the backlog is noise on a
    # board of current work; inside one epic it is the plan's tail.
    dock_params = request.GET.copy()
    if "show_backlog" not in dock_params:
        dock_params["show_backlog"] = "1"
    dock = filter_sidebar_context(
        request,
        hide_status=True,
        hide_project=False,
        hide_my_projects_toggle=True,
        show_backlog_toggle=True,
        backlog_tab_aware=False,
        effective_params=dock_params,
        htmx_target="#epic-board",
        available_assignees=sorted(
            {task.assignee for task in members if task.assignee_id},
            key=lambda user: (user.display_name or user.username or "").lower(),
        ),
    )
    return {
        **dock,
        "columns": _build_kanban_columns(members),
        # The cards are the workspace's, not one project's, so they say
        # which project each came from.
        "show_project": True,
        # Read by the kanban's per-column "+" so a task added here lands
        # in this epic, and by the board wrapper for its own project.
        "board_epic": epic,
        "project": epic.project,
        "wip_mode": None,
        "epic_projects": sorted(by_project.values(), key=lambda row: -row["total"]),
        "epic_milestones": milestone_rows,
        "epic_milestone_targets": milestone_targets,
        # Archived work is not blocked, it is filed — counting it would
        # put a red number on the page for work nobody is waiting on.
        "epic_blocked_total": sum(1 for task in members if task.is_blocked and task.archived_at is None),
        "epic_done": done,
        "epic_total": total,
        "epic_pct": round(done / total * 100) if total else None,
        "epic_start": start,
        "epic_end": end,
    }


@login_required
def task_title_fragment(request, slug_prefix, number):
    """Render the title cell HTML for one task — SSE-triggered refresh.

    Adds ``parent`` to the queryset because ``_title_cell.html`` shows
    the "subtask of <parent>" link and would otherwise lazy-load it on
    render.
    """
    task = _resolve_task_preferring_active(
        _user_task_qs(request.user).select_related("parent"), request.user, slug_prefix, number
    )
    return HttpResponse(
        render_to_string(
            "web/projects/_title_cell.html",
            {"task": task},
            request=request,
        ),
    )


@login_required
def task_topbar_title_fragment(request, slug_prefix, number):
    """Render the topbar task-title span — SSE-triggered refresh."""
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    return HttpResponse(
        render_to_string(
            "web/projects/_topbar_task_title.html",
            {"task": task},
            request=request,
        ),
    )


@login_required
def task_description_fragment(request, slug_prefix, number):
    """Render the description cell HTML for one task — SSE-triggered refresh."""
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    return HttpResponse(
        render_to_string(
            "web/projects/_description_cell.html",
            {"task": task},
            request=request,
        ),
    )


@login_required
def task_comments_fragment(request, slug_prefix, number):
    """Render the comments list (``<li>`` rows) for one task.

    Returns just the row HTML so the caller can ``hx-swap="innerHTML"``
    the existing ``<ul id="comment-list">`` without nesting another
    list.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    comments = _task_comments(task, request.user.id)
    rows = "".join(render_to_string("web/projects/_comment.html", {"comment": c}, request=request) for c in comments)
    return HttpResponse(rows)


@login_required
def task_meta_fragment(request, slug_prefix, number):
    """Render the right-rail metadata + labels panels for one task.

    Used by the SSE-triggered ``hx-get`` on the task detail page —
    when a peer changes ``status / priority / assignee / due_date /
    labels / size``, the rail refreshes itself without a full page
    reload. See ADR 0015.

    ``reporter`` is added to the queryset because the rail prints the
    reporter's display name; without the join it lazy-loads at render
    time.
    """
    task = _resolve_task_preferring_active(
        _user_task_qs(request.user).select_related("reporter"), request.user, slug_prefix, number
    )
    return HttpResponse(
        render_to_string(
            "web/projects/_task_meta.html",
            {
                "task": task,
                "status_labels": Task.STATUS_LABELS,
                "priority_labels": dict(Task.PRIORITY_CHOICES),
                **task_picker_context(task),
            },
            request=request,
        ),
    )


@login_required
def task_timeline_fragment(request, slug_prefix, number):
    """Render the unified comments + activity timeline for one task.

    SSE-triggered ``hx-get`` lands here when a comment is posted or an
    activity event fires; the page-level timeline div refreshes its
    inner ``<ul>`` so peer-driven updates land without a full reload.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    comments = _task_comments(task, request.user.id)
    activity = _task_activity(task)
    non_comment_activity = [e for e in activity if _timeline_event(e)]
    timeline = _sort_timeline(comments, non_comment_activity)
    return HttpResponse(
        render_to_string(
            "web/projects/_task_detail_timeline.html",
            {
                "timeline": timeline,
                "status_labels": Task.STATUS_LABELS,
                "priority_labels": dict(Task.PRIORITY_CHOICES),
            },
            request=request,
        ),
    )


@login_required
def task_meta_compact_fragment(request, slug_prefix, number):
    """Render the horizontal metadata row for one task (modal layout).

    Counterpart of ``task_meta_fragment`` for the modal view, which uses
    a single-line ``_task_meta_compact.html`` partial instead of the
    vertical rail card. SSE peer-updates hit this endpoint when the
    task is open in modal mode.
    """
    task = _resolve_task_preferring_active(
        _user_task_qs(request.user).select_related("reporter"), request.user, slug_prefix, number
    )
    return HttpResponse(
        render_to_string(
            "web/projects/_task_meta_compact.html",
            {
                "task": task,
                "status_labels": Task.STATUS_LABELS,
                "priority_labels": dict(Task.PRIORITY_CHOICES),
                **task_picker_context(task),
            },
            request=request,
        ),
    )


@login_required
def task_row_fragment(request, task_id):
    """Render a single task row for table or list view.

    Returns just the ``<tr>`` (``?as=table``) or the ``<a>`` row
    (``?as=list``) for one task. The client-side SSE handler in
    ``acta.js`` swaps each appearance of ``data-task-id`` after a
    peer's edit — one row at a time, no flash, no scroll jump.

    ``show_project`` / ``show_labels`` default to ``True`` (matches
    the All Tasks rendering); per-project pages also include both
    columns now, so the fragment is shape-stable across pages.
    """
    task = get_object_or_404(_user_task_qs(request.user), pk=task_id)
    as_type = request.GET.get("as", "table")
    template = "web/_task_row.html" if as_type == "list" else "web/projects/_table_row.html"
    return HttpResponse(
        render_to_string(
            template,
            {
                "task": task,
                "status_labels": Task.STATUS_LABELS,
                "priority_labels": dict(Task.PRIORITY_CHOICES),
                "today": timezone.localdate(),
                "show_project": True,
                "show_labels": True,
                "show_epic": True,
                "show_milestone": True,
                "epics_enabled": True,
                "milestones_enabled": True,
            },
            request=request,
        ),
    )


@login_required
def task_activity_fragment(request, slug_prefix, number):
    """Render just the ``_activity_list.html`` partial for one task.

    Used by the SSE-triggered ``hx-get`` on the task detail page —
    when a relevant ``task.*`` or ``comment.*`` event arrives on the
    workspace stream, the activity panel refreshes itself without a
    full page reload. See ADR 0015.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    return HttpResponse(
        render_to_string(
            "web/projects/_activity_list.html",
            {
                "activity": _task_activity(task),
                "status_labels": Task.STATUS_LABELS,
                "priority_labels": dict(Task.PRIORITY_CHOICES),
            },
            request=request,
        ),
    )


def _task_activity(task, limit=25):
    """Return the recent activity events relevant to a single task.

    Includes:
        * Events whose ``target_type='task'`` and ``target_id=task.id``.
        * ``comment.*`` events whose ``payload.task_id`` matches.
          Using the payload (instead of joining through the comments
          table) means an event remains visible on the task even after
          the underlying comment row is deleted.
        * ``attachment.*`` events whose ``payload.task_id`` matches —
          same payload-scoping, so the event stays visible after the
          attachment (and its file) is deleted.

    Excluded from the user-facing feed:
        * ``task.labels_changed`` — too chatty for the timeline.
        * ``task.updated`` whose ``payload.changes`` only touches
          ``title`` and/or ``description`` — title/description history
          will live on a dedicated "full history" page later; the
          inline timeline gets too noisy otherwise. ``task.updated``
          events that also carry other changes (e.g. ``size``) stay
          visible.

    All hidden events are still written to the DB by ``log_event`` so
    dashboards and audit queries can read them directly from
    ``ActivityLog``.

    Attaches ``assigned_from_name`` and ``assigned_to_name`` to every
    ``task.assigned`` event, resolving the user ids in a single
    batched query so the template can show ``X → Y`` without per-row
    lookups. Names use the user's display name (``First Last`` with
    username fallback) so the feed reads naturally — usernames are
    reserved for ``@mention`` autocomplete.

    Args:
        task: The :class:`Task` whose feed to load.
        limit: Maximum number of events to return.

    Returns:
        A list of :class:`ActivityLog` rows, newest first, with the
        assigned-event enrichment described above.
    """
    events = list(
        ActivityLog.objects.filter(
            Q(target_type=ActivityLog.TARGET_TASK, target_id=task.id)
            | Q(target_type=ActivityLog.TARGET_COMMENT, payload__task_id=task.id)
            | Q(target_type=ActivityLog.TARGET_ATTACHMENT, payload__task_id=task.id),
        )
        .exclude(event_type="task.labels_changed")
        .select_related("actor")
        .order_by("-created_at", "-id")[:limit],
    )
    # Hide title-only / description-only ``task.updated`` events from
    # the feed. Done in Python (not via JSON queries) because the test
    # is "what keys are present in payload.changes" — clean expressed
    # imperatively, awkward in SQL across DB backends.
    _hide_only_keys = {"title", "description"}

    def _visible(e):
        if e.event_type != "task.updated":
            return True
        keys = set(((e.payload or {}).get("changes") or {}).keys())
        return bool(keys - _hide_only_keys)

    events = [e for e in events if _visible(e)]
    _enrich_activity_events(events)
    return events


def _enrich_activity_events(events):
    """Attach display-name diffs to assigned / labels_changed events.

    Resolves the user ids (assignee from/to) and label ids (added /
    removed) referenced across ``events`` in two batched queries, then
    sets ``assigned_from_name`` / ``assigned_to_name`` and
    ``added_label_names`` / ``removed_label_names`` so
    ``_activity_event.html`` renders the diff without per-row lookups.

    Args:
        events: A list of :class:`ActivityLog` rows (mutated in place).

    Returns:
        The same ``events`` list, enriched.
    """
    user_ids = set()
    label_ids = set()
    for e in events:
        if e.event_type == "task.assigned" and e.payload:
            for key in ("from_user_id", "to_user_id"):
                uid = e.payload.get(key)
                if uid is not None:
                    user_ids.add(uid)
        elif e.event_type == "task.labels_changed" and e.payload:
            for key in ("added_ids", "removed_ids"):
                label_ids.update(e.payload.get(key) or [])
    user_names = {}
    if user_ids:
        user_names = {u.id: u.display_name for u in User.objects.filter(id__in=user_ids)}
    label_map = {}
    if label_ids:
        label_map = {row["id"]: row for row in Label.objects.filter(id__in=label_ids).values("id", "name", "color")}

    def _labels(ids):
        return [label_map.get(lid, {"name": f"#{lid}", "color": "#71717a"}) for lid in (ids or [])]

    for e in events:
        if e.event_type == "task.assigned" and e.payload:
            e.assigned_from_name = user_names.get(e.payload.get("from_user_id"))
            e.assigned_to_name = user_names.get(e.payload.get("to_user_id"))
        elif e.event_type == "task.labels_changed" and e.payload:
            e.added_label_names = [lbl["name"] for lbl in _labels(e.payload.get("added_ids"))]
            e.removed_label_names = [lbl["name"] for lbl in _labels(e.payload.get("removed_ids"))]
            e.added_labels = _labels(e.payload.get("added_ids"))
            e.removed_labels = _labels(e.payload.get("removed_ids"))
    return events


def _group_events_by_task(events):
    """Group consecutive events that share a task into timeline runs.

    Walks the (already time-ordered) list and starts a new group each
    time the linked task changes, so the template can show one task
    header per run with the events stacked under a left rail.

    Args:
        events: Events carrying a ``linked_task`` attribute (or ``None``).

    Returns:
        A list of ``{"task": <Task|None>, "events": [...]}`` dicts in the
        original order.
    """
    groups = []
    for e in events:
        task = getattr(e, "linked_task", None)
        tid = task.id if task else None
        if groups and groups[-1]["task_id"] == tid:
            groups[-1]["events"].append(e)
        else:
            groups.append({"task_id": tid, "task": task, "events": [e]})
    return groups


def _workspace_members(task):
    """Return the workspace's members ranked for the assignee picker.

    Project members (the chip list on the overview) and the project lead
    come first — same shape the user already understands as "who works
    on this project" — followed by every other workspace member so a
    cross-project assignment is still one click away. Each row carries
    an ``is_project_member`` boolean the template uses to draw the
    "Project / Workspace" section labels.

    Returned as a list (not a queryset) because the project / lead lookup
    needs a Python set membership check — Django ORM can't both
    annotate the boolean AND keep the result distinct on the M2M join
    without a subquery rewrite that doesn't earn its complexity here.
    Eager-loads ``user`` so the template renders avatars / names without
    N+1.

    Args:
        task: The :class:`Task` whose workspace's members to fetch.

    Returns:
        A list of :class:`WorkspaceMember` rows ordered by
        ``-is_project_member, user.username``.
    """
    project = task.project
    project_user_ids = set(project.members.values_list("pk", flat=True))
    if project.lead_id:
        project_user_ids.add(project.lead_id)
    rows = list(
        WorkspaceMember.objects.filter(workspace=project.workspace).select_related("user").order_by("user__username"),
    )
    for member in rows:
        member.is_project_member = member.user_id in project_user_ids
    rows.sort(key=lambda m: (not m.is_project_member, (m.user.username or "").lower()))
    return rows


def _workspace_projects(task):
    """Return the workspace's projects ordered by name.

    Populates the move-task project picker on the task detail rail —
    every project in the task's workspace is an eligible target (the
    viewer is a member, since they can see this task). Scoped to one
    workspace so a move never crosses the active-workspace boundary.

    Args:
        task: The :class:`Task` whose workspace's projects to fetch.

    Returns:
        A queryset of :class:`Project` rows.
    """
    return Project.objects.filter(workspace=task.project.workspace).order_by("name")


def _workspace_labels(task):
    """Return the workspace's labels in picker order (``position``, then ``name``).

    Used by the labels picker to populate its dropdown. Same ordering the
    grouped picker uses so flat and grouped surfaces agree. Returns a
    queryset (not a list) — callers reading the same task multiple times
    in one request should go through :func:`task_picker_context`, which
    memoises the materialised bundle on the task instance. Wave 2 C3 §F2.

    Args:
        task: The :class:`Task` whose workspace's labels to fetch.

    Returns:
        A queryset of :class:`Label` rows.
    """
    return Label.objects.filter(workspace=task.project.workspace).order_by("position", "name")


def _workspace_label_groups(task):
    """Return the workspace's labels organised by :class:`LabelGroup`.

    Wraps :func:`apps.labels.services.grouped_labels` so view code only
    has to pass a task. Used wherever the labels dropdown / picker
    template wants group sections.
    """
    return grouped_labels(task.project.workspace)


def _workspace_cycles(workspace):
    """Return the assignable cycles for a workspace, active first.

    Materializes the rolling windows (so the current + next cycle exist)
    and returns the active and upcoming (planning) cycles — completed
    cycles are not offered as fresh assignment targets. Returns an empty
    list when the workspace is missing or cadence is disabled, which the
    pickers treat as "no cycle UI".

    Side-effect: ``ensure_cycles`` may INSERT new ``Cycle`` rows when
    the rolling window has advanced past the last materialised cycle.
    Idempotent (same input → same row set), but the first caller of a
    new window pays the write cost. A scheduled job could pre-materialise
    in the background to keep page renders read-only. Wave 2 C3 §F3.

    Args:
        workspace: The :class:`Workspace` (or ``None``).

    Returns:
        A list of :class:`~apps.cycles.models.Cycle` rows, active first
        then upcoming by start date.
    """
    if workspace is None or not workspace.cycle_config()["enabled"]:
        return []
    ensure_cycles(workspace)
    return list(
        workspace.cycles.exclude(status=Cycle.COMPLETED).order_by(
            "status",
            "start_date",
        ),
    )


def task_picker_context(task):
    """Return the bundle of workspace-scoped context for every task picker.

    Centralises the ``workspace_members`` / ``workspace_labels`` /
    ``workspace_label_groups`` / ``workspace_projects`` /
    ``workspace_cycles`` / ``attached_label_ids`` block that the task
    detail view and every meta-fragment endpoint inline. Memoised on the
    ``task`` instance so a view that builds the bundle more than once
    (e.g. rail + modal both rendering through the same context) issues
    each helper's queries exactly once.

    ``attached_label_ids`` reads from the prefetched ``task.labels.all()``
    cache (loaded by ``_user_task_qs``); ``values_list`` would bypass
    the prefetch and issue a fresh M2M query. See Wave 1 PR-2 / B3 §3.1
    and Wave 2 PR-2 sweep.

    Args:
        task: The :class:`Task` whose workspace context to assemble.

    Returns:
        A dict ready to splat into a template context.
    """
    cached = getattr(task, "_picker_ctx", None)
    if cached is not None:
        return cached
    workspace = task.project.workspace
    members = _workspace_members(task)
    attached_label_ids = {label.id for label in task.labels.all()}
    ctx = {
        "workspace_members": members,
        "workspace_labels": _workspace_labels(task),
        "workspace_label_groups": _workspace_label_groups(task),
        "workspace_projects": _workspace_projects(task),
        "workspace_cycles": _workspace_cycles(workspace),
        # Lazy for the same reason ``workspace_epics`` is: this bundle also
        # feeds the context menu and the archive / cancel swaps, which never
        # draw the milestone picker, and a query for a list nobody renders
        # is a query nobody should pay for.
        "project_milestones": SimpleLazyObject(lambda: _project_milestones(task.project)),
        "epics_enabled": workspace.epics_enabled,
        # Lazy on purpose: this bundle also feeds the context menu and the
        # archive / cancel swaps, which never render the epic picker, and
        # a query for a list nobody draws is a query nobody should pay
        # for. Only the rail touches it, and only then does it run.
        "workspace_epics": SimpleLazyObject(
            lambda: (
                _workspace_epics(workspace, exclude_pk=task.pk)
                if workspace.epics_enabled and task.kind != Task.KIND_EPIC
                else []
            ),
        ),
        "attached_label_ids": attached_label_ids,
        **_task_suggestions(task, members, attached_label_ids),
    }
    task._picker_ctx = ctx
    return ctx


def _task_suggestions(task, members, attached_label_ids):
    """Return the people and labels that work like ``task`` tends to carry.

    One lookup answers both: the task's own vector is already stored, so
    this is a dot product against the workspace matrix and two counts
    over the result. Returns rows in the shapes the pickers already
    render — member rows and :class:`Label` objects — and empty lists
    whenever the signal is too thin to mean anything (see
    ``similarity.assignees_of`` / ``labels_of``).

    The assignee half is skipped for a task someone already owns, which
    is also the only case its dropdown shows it.
    """
    empty = {"suggested_assignees": [], "suggested_labels": []}
    if not similarity.is_enabled():
        return empty
    try:
        found = similarity.stored_neighbours_of_task(task, limit=12, min_score=similarity.ASSIGNEE_MIN_SCORE)
    except Exception:  # pragma: no cover - a suggestion is never worth a 500
        return empty
    if not found:
        return empty

    people = []
    if not task.assignee_id:
        by_user = {member.user_id: member for member in members}
        ranked = similarity.assignees_of(found)
        people = [by_user[user_id] for user_id, _ in ranked if user_id in by_user]

    label_ids = [label_id for label_id, _ in similarity.labels_of(found, skip_label_ids=attached_label_ids)]
    labels = []
    if label_ids:
        by_id = Label.objects.in_bulk(label_ids)
        labels = [by_id[label_id] for label_id in label_ids if label_id in by_id]
    return {"suggested_assignees": people, "suggested_labels": labels}


def _inline_edit_response(request, task, primary_template, primary_context):
    """Render an inline-edit primary fragment + OOB-swapped activity list.

    HTMX picks up the ``hx-swap-oob`` attribute on the activity ``<ul>``
    and merges it into the current page's ``#activity-list`` without
    requiring a separate request. The primary fragment is swapped into
    the caller-specified target (status cell, priority cell, or the
    end of the comment list).

    Args:
        request: The current Django request.
        task: The :class:`Task` the inline edit was made on.
        primary_template: Template path for the primary fragment.
        primary_context: Context dict for ``primary_template``.

    Returns:
        An :class:`HttpResponse` containing the primary fragment
        followed by the OOB-swapped activity list.
    """
    primary_html = render_to_string(primary_template, primary_context, request=request)
    activity_html = render_to_string(
        "web/projects/_activity_oob.html",
        {
            "task": task,
            "timeline": _build_timeline(task, request.user.id),
            "status_labels": Task.STATUS_LABELS,
            "priority_labels": dict(Task.PRIORITY_CHOICES),
        },
        request=request,
    )
    return HttpResponse(primary_html + activity_html)


def _decorate_comments(comments, task, user_id):
    """Attach ``task`` / ``can_modify`` / ``reaction_summary`` to comments.

    Decorates the given top-level comments AND their prefetched replies in
    place: each gets the already-loaded ``task`` (so the reply / edit URLs
    don't lazy-load it), a ``can_modify`` flag (author or workspace
    admin/owner — drives the edit/delete affordances), and a
    ``reaction_summary`` (all in one reaction query, no N+1).

    Args:
        comments: Iterable of top-level :class:`Comment` rows.
        task: The owning :class:`Task` (with its project loaded).
        user_id: The viewer's id.
    """
    user_is_admin = _is_workspace_admin(user_id, task.project.workspace_id)
    decorated = []
    for comment in comments:
        comment.task = task
        decorated.append(comment)
        for reply in comment.replies.all():
            reply.task = task
            decorated.append(reply)
    for item in decorated:
        item.can_modify = user_is_admin or item.author_id == user_id
    attach_reactions(objs=decorated, target_field="comment", user_id=user_id)


def _task_comments(task, user_id):
    """Top-level task comments, replies prefetched + decorated.

    Only top-level comments (``parent__isnull=True``) are returned — the
    unified timeline shows them as cards, with their one-level replies
    rendered nested inside each card (mirroring the project-update
    threads). Each row + reply is decorated via :func:`_decorate_comments`
    (task, ``can_modify``, ``reaction_summary``).

    Args:
        task: The :class:`Task` whose comments to load.
        user_id: The viewer's id.

    Returns:
        A list of top-level :class:`Comment` rows ordered oldest-first.
    """
    comments = list(
        task.comments.filter(parent__isnull=True)
        .select_related("author")
        .prefetch_related("replies__author", "attachments", "replies__attachments")
        .order_by("created_at")
    )
    _decorate_comments(comments, task, user_id)
    return comments


def _get_user_comment_or_404(user, comment_id):
    """Fetch a comment (task- or project-update-owned) the user may access.

    The membership filter spans both owner types so the unified comment
    edit/delete endpoints work for either; a comment in a workspace the
    user isn't a member of 404s.

    Args:
        user: The acting :class:`User`.
        comment_id: PK of the comment.

    Returns:
        The :class:`apps.comments.models.Comment`, owners eager-loaded.
    """
    return get_object_or_404(
        Comment.objects.select_related(
            "author",
            "task__project__workspace",
            "project_update__project__workspace",
            "meeting__workspace",
            "meeting__project",
        ).filter(
            Q(task__project__workspace__memberships__user=user)
            | Q(project_update__project__workspace__memberships__user=user)
            | Q(meeting__workspace__memberships__user=user)
        ),
        pk=comment_id,
    )


def _comment_owner(comment):
    """Return ``(workspace, project, kind)`` for a comment's owner.

    ``kind`` is ``"task"``, ``"update"``, or ``"meeting"``. Task and update
    comments always resolve to a project + workspace; a meeting comment
    resolves to a workspace and an *optional* project (a meeting may have
    none). The workspace drives permission checks; the project (when set)
    drives the editor's mention / image-upload endpoints.
    """
    if comment.task_id:
        return comment.task.project.workspace, comment.task.project, "task"
    if comment.project_update_id:
        return comment.project_update.project.workspace, comment.project_update.project, "update"
    return comment.meeting.workspace, comment.meeting.project, "meeting"


def _can_modify_any_comment(user, comment):
    """Return True if ``user`` may edit/delete ``comment`` (either owner).

    Allowed for the author or a workspace owner/admin.
    """
    workspace, _project, _kind = _comment_owner(comment)
    return comment.author_id == user.id or _is_workspace_admin(user.id, workspace.id)


def _render_any_comment_card(request, comment):
    """Re-render one comment's card fresh + decorated, picking by owner.

    Task comments render the task card (``_comment`` / ``_comment_reply``)
    decorated via :func:`_decorate_comments`; project-update comments render
    the update card (``_update_comment`` / ``_update_comment_reply``) with
    ``can_modify`` + ``reaction_summary`` attached. Used by the unified
    edit (save) and fragment (cancel) paths.

    Args:
        request: The current request (its user drives ``can_modify``).
        comment: The :class:`Comment` to re-render.

    Returns:
        An :class:`HttpResponse` with the rendered card fragment.
    """
    _workspace, _project, kind = _comment_owner(comment)
    if kind == "task":
        task = comment.task
        fresh = get_object_or_404(
            task.comments.select_related("author").prefetch_related(
                "replies__author",
                "attachments",
                "replies__attachments",
            ),
            pk=comment.id,
        )
        _decorate_comments([fresh], task, request.user.id)
        template = "web/projects/_comment_reply.html" if fresh.parent_id else "web/projects/_comment.html"
        return HttpResponse(render_to_string(template, {"comment": fresh}, request=request))

    if kind == "meeting":
        fresh = get_object_or_404(
            Comment.objects.select_related("author", "meeting__workspace").prefetch_related(
                "attachments",
                "replies__author",
                "replies__attachments",
            ),
            pk=comment.id,
        )
        user_is_admin = _is_workspace_admin(request.user.id, fresh.meeting.workspace_id)
        items = [fresh, *fresh.replies.all()]
        for item in items:
            item.can_modify = user_is_admin or item.author_id == request.user.id
        attach_reactions(objs=items, target_field="comment", user_id=request.user.id)
        scope = "m" if (request.POST.get("scope") or request.GET.get("scope")) == "m" else "page"
        template = "web/meetings/_comment_reply.html" if fresh.parent_id else "web/meetings/_comment.html"
        return HttpResponse(render_to_string(template, {"comment": fresh, "scope": scope}, request=request))

    fresh = get_object_or_404(
        Comment.objects.select_related("author", "project_update__project__workspace").prefetch_related(
            "replies__author",
        ),
        pk=comment.id,
    )
    user_is_admin = _is_workspace_admin(request.user.id, fresh.project_update.project.workspace_id)
    items = [fresh, *fresh.replies.all()]
    for item in items:
        item.can_modify = user_is_admin or item.author_id == request.user.id
    attach_reactions(objs=items, target_field="comment", user_id=request.user.id)
    template = "web/projects/_update_comment_reply.html" if fresh.parent_id else "web/projects/_update_comment.html"
    return HttpResponse(render_to_string(template, {"comment": fresh}, request=request))


def _timeline_event(event):
    """Return True if an activity event should be its own timeline row.

    ``comment.created`` / ``comment.edited`` are dropped — the comment
    card itself (with its ``(edited)`` marker) already conveys them.
    ``comment.deleted`` is kept: the comment is gone, so the event is its
    only remaining trace in the timeline.

    Args:
        event: An :class:`ActivityLog` row.

    Returns:
        True to render the event as a timeline row.
    """
    return (event.event_type or "") not in (
        "comment.created",
        "comment.edited",
    )


def _timeline_sort_key(kind, item):
    """Return the timestamp a timeline row should sort by.

    Normally an item's own ``created_at``. A ``comment.deleted`` event,
    though, is created at deletion time but should appear where the
    comment originally sat — so it sorts by the ``comment_created_at``
    stashed in its payload (falling back to its own time).

    Args:
        kind: ``"comment"`` or ``"event"``.
        item: The :class:`Comment` or :class:`ActivityLog` row.

    Returns:
        A ``datetime`` to sort the timeline by.
    """
    if kind == "event" and (item.event_type or "") == "comment.deleted":
        raw = (item.payload or {}).get("comment_created_at")
        if raw:
            parsed = parse_datetime(raw)
            if parsed is not None:
                return parsed
    return item.created_at


def _sort_timeline(comments, events):
    """Merge + sort timeline rows, handling the deleted-comment position.

    Args:
        comments: Top-level :class:`Comment` rows (already decorated).
        events: The :class:`ActivityLog` rows to show as their own rows.

    Returns:
        A list of ``(kind, item)`` tuples sorted ascending by
        :func:`_timeline_sort_key`.
    """
    return sorted(
        [("comment", c) for c in comments] + [("event", e) for e in events],
        key=lambda kv: _timeline_sort_key(kv[0], kv[1]),
    )


def _build_timeline(task, user_id):
    """Merge top-level comments + non-comment activity events into the
    unified timeline tuple list consumed by ``_task_detail_timeline.html``.

    Comments (and their replies) are decorated with ``reaction_summary``
    so the OOB timeline refresh keeps their reaction bars intact.
    """
    comments = _task_comments(task, user_id)
    activity = _task_activity(task)
    non_comment = [e for e in activity if _timeline_event(e)]
    return _sort_timeline(comments, non_comment)


def _project_milestones(project):
    """Return the open milestones a task in this project may join.

    Scope is the whole reason a milestone can be shared, so the picker
    only offers the ones that cover this task's project. Closed ones are
    left out: joining a milestone someone has already closed is almost
    always a mistake, and the one time it is not, reopening says so out
    loud. See docs/decisions/0037-milestones.md.

    Args:
        project: The task's project.

    Returns:
        A list of :class:`~apps.milestones.models.Milestone`, soonest
        date first.
    """
    from apps.milestones.models import Milestone

    return list(
        Milestone.objects.filter(projects=project, closed_at__isnull=True).order_by("target_date", "id")[:50],
    )


def _workspace_epics(workspace, *, exclude_pk=None):
    """Return the workspace's epics with their progress annotated.

    One aggregate for the whole picker: the rows show "done / total" so a
    person can tell a nearly-finished epic from a fresh one, and walking
    ``epic_counts`` per row would be an N+1 over the workspace.

    Args:
        workspace: The :class:`Workspace` to list epics from.
        exclude_pk: A task id to leave out — an epic cannot collect
            itself.

    Returns:
        A list of :class:`Task` epics, newest first, each carrying
        ``member_done`` and ``member_total``.
    """
    qs = (
        Task.objects.epics()
        .filter(project__workspace=workspace, archived_at__isnull=True)
        .with_epic_rollup()
        .order_by("-updated_at")
    )
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    return list(qs[:50])
