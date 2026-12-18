"""Project pages: list, detail, settings, insights, updates and creation."""

import datetime
import json
import re

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Exists, Max, OuterRef, Q, Subquery
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import SimpleLazyObject
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST
from django.views.generic import DetailView, ListView

from apps.activity.models import ActivityLog
from apps.milestones import services as milestone_services
from apps.notifications.services import notify_announcement, notify_project_update_created
from apps.projects.models import Project, ProjectUpdate
from apps.tasks.models import Task
from apps.web import kanban as kanban_lanes
from apps.web.filters import (
    SORTABLE_COLUMNS,
    apply_task_filters,
    apply_task_ordering,
    filter_sidebar_context,
    resolve_show_backlog,
    resolve_show_my_projects,
    user_project_ids,
    workspace_plans_dates,
)
from apps.web.nav import resolve_active_workspace, set_active_workspace
from apps.web.task_rows import payload_response
from apps.web.url_scoping import project_path, request_workspace_slug
from apps.web.views_comments import _attach_update_reactions, _attach_update_thread_reactions
from apps.web.views_common import (
    _OPEN_STATUSES,
    AmbiguousSlug,
    _canonical_redirect,
    _get_user_project_or_404,
    _is_htmx_partial,
    _is_workspace_admin,
    _render_disambiguation,
    _user_is_workspace_admin,
)
from apps.web.views_list_context import (
    _archive_context,
    _backlog_context,
    _board_statuses,
    _build_kanban_columns,
    _column_flags,
    _cycle_banner,
    _graph_context,
    _list_axis_options,
    _optional_axes,
    _params_with_archive_cookie,
    _persist_archive_cookie,
    _plan_context,
    _resolve_list_axis,
    _resolve_view_mode,
    _retired_statuses,
    _table_colspan,
    _wip_context,
)
from apps.workspaces.models import Workspace, WorkspaceMember

User = get_user_model()


class ProjectListView(LoginRequiredMixin, ListView):
    """Index of every project in workspaces the user belongs to.

    Annotates each row with the open-task count and the health of the
    most recent :class:`ProjectUpdate`, all in a single query so the
    template stays N+1-free.
    """

    template_name = "web/projects/list.html"
    context_object_name = "projects"

    def get_queryset(self):
        """Return user-accessible projects with annotated stats.

        ``select_related("lead")`` keeps the lead avatar rendering
        N+1-free; ``distinct=True`` on member count prevents the
        member JOIN from inflating the open_task_count. Each
        per-status count is its own conditional Count so the card
        can render the 5-segment progress bar and breakdown chips
        without an N+1.
        """
        active = resolve_active_workspace(self.request)
        # Cache for ``get_context_data`` so the Mine/All counters don't
        # re-query the project list to compute their own ids set.
        self._active_workspace = active
        if active is None:
            self._mine_project_ids = set()
            return Project.objects.none()
        self._mine_project_ids = user_project_ids(self.request.user, active)
        latest = (
            ProjectUpdate.objects.filter(project=OuterRef("pk")).order_by("-created_at", "-id").values("health")[:1]
        )
        # Archived projects are hidden by default; ``?archived=1`` reveals
        # them (the "Show archived" toggle on the page).
        base = Project.objects.filter(workspace=active)
        if self.request.GET.get("archived") != "1":
            base = base.filter(archived=False)
        # "Mine" tab is the default — narrow to projects the user is in.
        # Project list defaults to the Mine tab — pass default="1" so
        # a fresh visit shows the user's own boards (matches the chosen
        # spec; All tab widens explicitly via ``?show_my_projects=0``).
        if resolve_show_my_projects(self.request, default="1") == "1":
            base = base.filter(pk__in=self._mine_project_ids)
        return (
            base.select_related("workspace", "lead")
            .prefetch_related("members")
            .annotate(
                open_task_count=Count(
                    "tasks",
                    filter=Q(tasks__status__in=_OPEN_STATUSES),
                    distinct=True,
                ),
                total_task_count=Count(
                    "tasks",
                    filter=~Q(tasks__status=Task.STATUS_CANCELLED),
                    distinct=True,
                ),
                planned_count=Count(
                    "tasks",
                    filter=Q(tasks__status=Task.STATUS_PLANNED),
                    distinct=True,
                ),
                ready_count=Count(
                    "tasks",
                    filter=Q(tasks__status=Task.STATUS_READY),
                    distinct=True,
                ),
                todo_count=Count(
                    "tasks",
                    filter=Q(tasks__status=Task.STATUS_TODO),
                    distinct=True,
                ),
                in_progress_count=Count(
                    "tasks",
                    filter=Q(tasks__status=Task.STATUS_IN_PROGRESS),
                    distinct=True,
                ),
                in_review_count=Count(
                    "tasks",
                    filter=Q(tasks__status=Task.STATUS_IN_REVIEW),
                    distinct=True,
                ),
                done_count=Count(
                    "tasks",
                    filter=Q(tasks__status=Task.STATUS_DONE),
                    distinct=True,
                ),
                member_count=Count("members", distinct=True),
                latest_health=Subquery(latest),
                last_activity_at=Max("tasks__updated_at"),
            )
            .order_by("archived", "workspace__name", "name")
            .distinct()
        )

    def get_context_data(self, **kwargs):
        """Expose the user's favourite project ids so each card can
        render its star toggle in the correct (starred / unstarred)
        state without an N+1 lookup; and the ``stale_cutoff`` past
        which the "updated X ago" footer dot loses its pulse.
        """
        ctx = super().get_context_data(**kwargs)
        ctx["favourite_project_ids"] = set(
            self.request.user.favourite_projects.values_list("id", flat=True),
        )
        ctx["stale_cutoff"] = timezone.now() - datetime.timedelta(days=3)
        ctx["health_labels"] = dict(ProjectUpdate.HEALTH_CHOICES)
        # "Show archived" toggle state + Mine/All counters in ONE aggregate
        # so the tab strip + archive toggle don't cost three extra queries.
        active = getattr(self, "_active_workspace", None)
        ctx["show_archived"] = self.request.GET.get("archived") == "1"
        # Mine tab is active by default (matches get_queryset's default).
        ctx["show_my_projects"] = resolve_show_my_projects(self.request, default="1") == "1"
        if active:
            mine_ids = getattr(self, "_mine_project_ids", set())
            counts = Project.objects.filter(workspace=active).aggregate(
                archived_count=Count("id", filter=Q(archived=True)),
                projects_all_count=Count("id", filter=Q(archived=False)),
                projects_mine_count=Count("id", filter=Q(archived=False, pk__in=mine_ids)),
            )
            ctx["archived_count"] = counts["archived_count"]
            ctx["projects_all_count"] = counts["projects_all_count"]
            ctx["projects_mine_count"] = counts["projects_mine_count"]
        else:
            ctx["archived_count"] = 0
            ctx["projects_all_count"] = 0
            ctx["projects_mine_count"] = 0
        return ctx

    def render_to_response(self, context, **response_kwargs):
        """Persist the Mine/All tab choice from the explicit URL param."""
        response = super().render_to_response(context, **response_kwargs)
        raw_list = self.request.GET.getlist("show_my_projects")
        if raw_list:
            value = "1" if "1" in raw_list else "0"
            response.set_cookie(
                "acta_show_my_projects",
                value,
                max_age=60 * 60 * 24 * 365,
                samesite="Lax",
            )
        return response


class ProjectDetailView(LoginRequiredMixin, DetailView):
    """Project page with Kanban / Table view switching."""

    context_object_name = "project"

    def _kanban_columns_ctx(self, *, view_base, table_tasks, project, today):
        """Kanban ctx — used by ``?panel=kanban`` and the cold-load kanban view.

        Without lanes the board renders its cards from the JSON rows (ADR
        0039), aging bar included: the columns are built empty from one
        grouped count and no task list is evaluated. A board sliced into
        lanes keeps the server-rendered cards.

        Falls back to ``table_tasks`` (already in the kanban default ordering)
        unless the user clicked a column-sort header on the table — in which
        case ``table_tasks`` carries that custom order and we re-sort a fresh
        ``view_base`` copy back to the kanban grouping order.

        Args:
            view_base: The filtered task queryset of the page.
            table_tasks: The table's tasks (lazy list).
            project: The project in view.
            today: The local date the overdue counts are anchored to.

        Returns:
            A context dict with ``wip_mode`` + ``columns`` + the lanes keys
            (+ ``vboard`` / ``vboard_aging`` on the JSON board).
        """
        wip_mode, wip_limits, wip_over = _wip_context(project.workspace)
        lanes_axis = kanban_lanes.resolve_lanes(self.request)
        if lanes_axis == kanban_lanes.DEFAULT_LANES:
            counts = dict(view_base.order_by().values_list("status").annotate(n=Count("id")))
            return {
                "wip_mode": wip_mode,
                "vboard": True,
                "vboard_aging": True,
                "columns": _build_kanban_columns(
                    [],
                    today=today,
                    wip_mode=wip_mode,
                    wip_limits=wip_limits,
                    over_by_status=wip_over,
                    hide_statuses=_retired_statuses(project.workspace),
                    counts=counts,
                ),
                "lanes_axis": lanes_axis,
                "lanes_options": kanban_lanes.lane_options(lanes_axis),
                "lanes": [],
            }
        table_order_key = (self.request.GET.get("order") or "").strip().lstrip("-")
        if table_order_key in SORTABLE_COLUMNS:
            kanban_tasks = list(view_base.order_by("status", "-priority", "-updated_at"))
        else:
            kanban_tasks = table_tasks
        return {
            "tasks": kanban_tasks,
            "wip_mode": wip_mode,
            "columns": _build_kanban_columns(
                kanban_tasks,
                today=today,
                wip_mode=wip_mode,
                wip_limits=wip_limits,
                over_by_status=wip_over,
                hide_statuses=_retired_statuses(project.workspace),
            ),
            **self._lanes_ctx(kanban_tasks, project=project, statuses=_board_statuses(project.workspace)),
        }

    def _lanes_ctx(self, kanban_tasks, project=None, statuses=None):
        """The board's lanes, when it is sliced by one.

        Args:
            kanban_tasks: The board's tasks, already ordered.
            project: The project in view.
            statuses: The columns the workspace keeps.

        Returns:
            A context dict with ``lanes_axis`` / ``lanes_options`` /
            ``lanes``.
        """
        axis = kanban_lanes.resolve_lanes(self.request)
        return {
            "lanes_axis": axis,
            "lanes_options": kanban_lanes.lane_options(axis),
            "lanes": kanban_lanes.build_lanes(kanban_tasks, axis, project=project, statuses=statuses),
        }

    def _list_axes_ctx(self, *, project):
        """List-view context (inline list body or ``?panel=list``).

        The list renders from the JSON rows and groups them in the browser
        (ADR 0039), so the shell needs only the axis picker.

        Args:
            project: The project in view.

        Returns:
            A context dict: ``list_axis`` + ``list_axis_options`` + ``vlist``.
        """
        list_axis_keys = _optional_axes(("deadline", "status", "priority", "assignee"), project.workspace)
        list_axis = _resolve_list_axis(self.request, default="status", options=list_axis_keys)
        return {
            "list_axis": list_axis,
            "list_axis_options": _list_axis_options(list_axis_keys, list_axis),
            "list_sections_by_axis": {},
            "vlist": True,
        }

    def _archive_tasks(self, project):
        """Archived rows for the Archive tab on the project page.

        Bypasses the ``show_archived`` toggle (the whole point of the tab is
        to see them) but keeps the rest of the filter sidebar in play. The
        project scope is already enforced by the caller; here we just narrow
        to rows with ``archived_at`` set.
        """
        qs = (
            Task.objects.work()
            .filter(project=project, archived_at__isnull=False)
            .select_related("assignee", "reporter", "parent", "project__workspace", "epic", "milestone")
            .prefetch_related("labels")
        )
        params = self.request.GET.copy()
        params["show_archived"] = "1"
        return list(apply_task_filters(qs, params, request_user=self.request.user))

    def _graph_ctx(self, project):
        """Relationship-graph context for this project."""
        return _graph_context(
            Task.objects.work().filter(project=project, archived_at__isnull=True),
            user=self.request.user,
            workspace=project.workspace,
            include_all=self.request.GET.get("graph_all") == "1",
        )

    def get_template_names(self):
        """Full page on cold load; only the panel fragment for HTMX swaps.

        ``HX-Target=task-table-root`` short-circuits to the table-only
        partial so a column sort doesn't repaint kanban + the five
        list-view group axes (which the panel partial rebuilds even
        when the user only wants the rows re-sorted).
        """
        if self.request.headers.get("HX-Target") == "task-table-root":
            return ["web/projects/_table.html"]
        if self.request.GET.get("panel") == "kanban":
            return ["web/projects/_kanban.html"]
        if self.request.GET.get("panel") == "table":
            return ["web/projects/_table.html"]
        if self.request.GET.get("panel") == "list":
            return ["web/projects/_list_panel.html"]
        if self.request.GET.get("panel") == "plan":
            # The Plan slot is lazy like the list and the timeline, but it
            # had no branch here: the fetch fell through to the full inner
            # partial and the whole panel wrapper was swapped INTO the plan
            # slot, whose own copy renders empty — a black screen on any
            # client-side switch into Plan, cured by a reload only because
            # that renders the panel inline.
            return ["web/projects/_plan_panel.html"]
        if self.request.GET.get("panel") == "graph":
            return ["web/projects/_graph_panel.html"]
        if self.request.GET.get("panel") == "backlog":
            return ["web/projects/_backlog_panel.html"]
        if self.request.GET.get("panel") == "archive":
            return ["web/projects/_archive_panel.html"]
        if _is_htmx_partial(self.request):
            return ["web/projects/_view_panel_wrapper.html"]
        return ["web/projects/detail.html"]

    def get_object(self, queryset=None):
        """Resolve the project by slug_prefix and enforce membership.

        Annotates ``is_favourite`` via an ``Exists`` subquery so the
        overview star renders without a separate favourites lookup, plus
        ``my_workspace_role`` so ``viewer_is_workspace_admin`` derives
        from data we already fetched (instead of a separate
        ``WorkspaceMember.filter().first()`` round-trip). Keeps the page
        query count constant. Viewing a project also pulls its workspace
        into focus (active-workspace switch) so the sidebar and the
        scoped views stay consistent with what's on screen.
        """
        slug_prefix = self.kwargs["slug_prefix"]
        favourited = self.request.user.favourite_projects.filter(pk=OuterRef("pk"))
        my_role = WorkspaceMember.objects.filter(
            workspace=OuterRef("workspace_id"),
            user=self.request.user,
        ).values(
            "role"
        )[:1]
        matches = (
            Project.objects.filter(
                slug_prefix=slug_prefix,
                workspace__memberships__user=self.request.user,
            )
            .select_related("workspace", "lead")
            .annotate(
                is_favourite=Exists(favourited),
                my_workspace_role=Subquery(my_role),
            )
        )
        # Same per-workspace uniqueness trap as the task URL: two
        # workspaces may each own a "SER" project, and ``get()`` raised
        # MultipleObjectsReturned — a 500 — for anyone in both.
        # The canonical route states the workspace in the path; ``?w=`` is
        # the older query-string form, still honoured for links minted
        # before the move (ADR 0031).
        hint = request_workspace_slug(self.request) or self.request.GET.get("w")
        if hint:
            hinted = matches.filter(workspace__slug=hint).first()
            if hinted is not None:
                set_active_workspace(self.request, hinted.workspace)
                return hinted
        candidates = list(matches[:5])
        if not candidates:
            raise Http404("No Project matches the given query.")
        if len(candidates) > 1:
            raise AmbiguousSlug(candidates)
        project = candidates[0]
        set_active_workspace(self.request, project.workspace)
        return project

    def get(self, request, *args, **kwargs):
        """Render the project, redirect to its canonical URL, or ask which one.

        Same per-workspace uniqueness trap as the task URL — see
        :func:`_resolve_task_or_404`.
        """
        try:
            self.object = self.get_object()
        except AmbiguousSlug as exc:
            return _render_disambiguation(
                request,
                slug=kwargs["slug_prefix"],
                options=[
                    {
                        "workspace": project.workspace.name,
                        "project": None,
                        "title": project.name,
                        "url": project_path(project),
                    }
                    for project in exc.matches
                ],
            )
        if request.GET.get("panel") == "rows":
            return payload_response(request, self._table_rows_queryset(self.object))
        canonical = _canonical_redirect(request, project_path(self.object))
        if canonical is not None:
            return canonical
        return self.render_to_response(self.get_context_data(object=self.object))

    def _table_rows_queryset(self, project):
        """Return the table's tasks for the JSON rows payload (ADR 0039).

        The same filters and order as ``table_tasks`` in
        :meth:`get_context_data`, without the joins and annotations only the
        server-rendered surfaces read.

        Args:
            project: The project in view.

        Returns:
            A filtered, ordered Task queryset.
        """
        params = _params_with_archive_cookie(self.request)
        qs = apply_task_filters(
            Task.objects.work().filter(project=project),
            params,
            request_user=self.request.user,
        )
        return apply_task_ordering(
            qs,
            self.request.GET,
            default_ordering=(
                "status",
                "-priority",
                "-updated_at",
            ),
        )

    def render_to_response(self, context, **response_kwargs):
        """Persist ``view_mode`` + ``show_archived`` + ``list_axis`` cookies."""
        response = super().render_to_response(context, **response_kwargs)
        # Preference cookies (view / list axis / show_archived / show_backlog)
        # are persisted ONLY on real navigations — never on a lazy ``?panel=``
        # fetch. A panel fetch reads them but must not write them back:
        #   * the view would bounce — a lazy tab switch fires the panel fetch
        #     while the URL still carries the previous ``?view=`` (pushState
        #     runs after), so writing it resets the cookie and ``syncFromCookie``
        #     yanks the user back;
        #   * show_backlog / show_archived are set on the client by the
        #     structural-filter toggles, so a slow background panel response
        #     carrying a stale value would race and overwrite the latest choice
        #     (toggling off "didn't stick" because a late ON-era panel response
        #     stamped the cookie back to 1).
        if not self.request.GET.get("panel"):
            response.set_cookie(
                "acta_view_mode",
                context.get("view_mode", "kanban"),
                max_age=60 * 60 * 24 * 365,
                samesite="Lax",
            )
            if context.get("list_axis"):
                response.set_cookie(
                    "acta_list_axis",
                    context["list_axis"],
                    max_age=60 * 60 * 24 * 365,
                    samesite="Lax",
                )
            _persist_archive_cookie(response, _params_with_archive_cookie(self.request))
            response.set_cookie(
                "acta_show_backlog",
                resolve_show_backlog(self.request),
                max_age=60 * 60 * 24 * 365,
                samesite="Lax",
            )
        return response

    def get_context_data(self, **kwargs):
        """Attach the filtered task list, columns, filter sidebar, and
        project-overview metadata for all three view tabs.

        Every page load renders all three view bodies (overview /
        kanban / table) into the DOM; switching between tabs is a
        client-side ``x-show`` toggle via the ``viewMode`` Alpine
        store, no extra requests. ``view_mode`` here only determines
        the initial active tab.

        View mode resolution order for the initial active tab:
        1. ``?view=`` querystring — explicit user click on the toggle.
        2. ``acta_view_mode`` cookie — remembered choice from the
           previous project the user looked at.
        3. ``kanban`` — first-time default.

        The cookie is refreshed in :meth:`render_to_response` so every
        toggle sticks for the next project switch.
        """
        from apps.common.markdown import render_markdown

        ctx = super().get_context_data(**kwargs)
        view_mode = _resolve_view_mode(
            self.request,
            default="kanban",
            allow_overview=True,
            allow_backlog=True,
            allow_archive=True,
            allow_graph=True,
            allow_plan=True,
        )
        ctx["view_mode"] = view_mode
        ctx["allow_graph"] = True
        ctx["allow_plan"] = True
        # Common per-task display dicts — needed by both the full page
        # and the lazy ``?panel=list`` fragment (``_task_row.html`` uses
        # them via ``status_labels|get_item:...``).
        ctx["status_labels"] = Task.STATUS_LABELS
        ctx["priority_labels"] = dict(Task.PRIORITY_CHOICES)
        ctx["today"] = timezone.localdate()

        from apps.projects.icons import PROJECT_ICON_COLORS, PROJECT_ICONS

        project = self.object
        ctx["is_favourite"] = project.is_favourite  # annotated in get_object (no extra query)
        ctx["description_html"] = render_markdown(project.description) if project.description else ""
        ctx["members"] = list(
            project.members.order_by("first_name", "last_name", "username"),
        )
        # Gate the Overview archive/delete menu to workspace owners/admins.
        # Derived from the ``my_workspace_role`` annotation on ``get_object`` —
        # ``_user_is_workspace_admin`` would re-query ``WorkspaceMember`` for
        # the same row, bumping the project-detail query count by one.
        ctx["viewer_is_workspace_admin"] = project.my_workspace_role in (
            WorkspaceMember.OWNER,
            WorkspaceMember.ADMIN,
        )
        # Renaming is a lighter act than archiving, so the project's own
        # lead gets it too. ``lead_id`` is already loaded — no extra query.
        ctx["viewer_can_rename_project"] = ctx["viewer_is_workspace_admin"] or project.lead_id == self.request.user.id
        ctx["workspace_members"] = _project_workspace_members(project, exclude_user=None)
        ctx["picker_icons"] = PROJECT_ICONS
        ctx["picker_icon_colors"] = PROJECT_ICON_COLORS

        now = timezone.now()
        today = ctx["today"]
        velocity_cutoff = now - datetime.timedelta(days=7)
        # Collapse the seven separate overview SELECTs (status histogram +
        # overdue + velocity + last-activity) into one aggregate. Each
        # ``Count("id", filter=...)`` compiles to a ``FILTER (WHERE …)``
        # clause Postgres evaluates in a single table scan.
        active = Q(archived_at__isnull=True)
        stats = (
            Task.objects.work()
            .filter(project=project)
            .aggregate(
                planned=Count("id", filter=active & Q(status=Task.STATUS_PLANNED)),
                ready=Count("id", filter=active & Q(status=Task.STATUS_READY)),
                todo=Count("id", filter=active & Q(status=Task.STATUS_TODO)),
                in_progress=Count("id", filter=active & Q(status=Task.STATUS_IN_PROGRESS)),
                in_review=Count("id", filter=active & Q(status=Task.STATUS_IN_REVIEW)),
                done=Count("id", filter=active & Q(status=Task.STATUS_DONE)),
                cancelled=Count("id", filter=active & Q(status=Task.STATUS_CANCELLED)),
                overdue=Count(
                    "id",
                    filter=active & Q(due_date__lt=today) & ~Q(status__in=[Task.STATUS_DONE, Task.STATUS_CANCELLED]),
                ),
                velocity_7d=Count(
                    "id",
                    filter=Q(status=Task.STATUS_DONE, updated_at__gte=velocity_cutoff),
                ),
                last_activity=Max("updated_at"),
                # Everything the project holds, cancelled and archived
                # included. The header says how big the project is; Stats
                # says how much of the live work is done. Two different
                # numbers, and a header that repeated the second one was
                # telling the reader nothing it did not already know.
                everything=Count("id"),
            )
        )
        ctx["overview_status_counts"] = {
            Task.STATUS_PLANNED: stats["planned"],
            Task.STATUS_READY: stats["ready"],
            Task.STATUS_TODO: stats["todo"],
            Task.STATUS_IN_PROGRESS: stats["in_progress"],
            Task.STATUS_IN_REVIEW: stats["in_review"],
            Task.STATUS_DONE: stats["done"],
        }
        ctx["overview_total"] = sum(ctx["overview_status_counts"].values())
        ctx["overview_all_tasks"] = stats["everything"]
        ctx["overview_done"] = stats["done"]
        ctx["overview_cancelled"] = stats["cancelled"]
        ctx["overview_overdue"] = stats["overdue"]
        ctx["overview_velocity_7d"] = stats["velocity_7d"]
        ctx["overview_last_activity_at"] = stats["last_activity"]
        # Linear-style: the overview surfaces only the latest update; the
        # full history lives in the inbox Updates tab (filtered by project).
        # Skip the COUNT(*) entirely when there are no updates (the common
        # case), so the empty project keeps its constant query count.
        ctx["overview_latest_updates"] = list(
            project.updates.select_related("author", "milestone").order_by("-created_at", "-id")[:1]
        )
        ctx["overview_updates_total"] = project.updates.count() if ctx["overview_latest_updates"] else 0
        if ctx["overview_latest_updates"]:
            user_id = self.request.user.id
            _attach_update_reactions(ctx["overview_latest_updates"], user_id)
            _attach_update_thread_reactions(ctx["overview_latest_updates"][0], user_id)
            user_is_admin = _is_workspace_admin(user_id, project.workspace_id)
            for update in ctx["overview_latest_updates"]:
                update.can_modify = user_is_admin or update.author_id == user_id
        ctx["overview_project_age_days"] = (today - project.created_at.date()).days
        ctx["health_labels"] = dict(ProjectUpdate.HEALTH_CHOICES)
        ctx["latest_health"] = ctx["overview_latest_updates"][0].health if ctx["overview_latest_updates"] else None
        # Milestones the project aims at — cards plus the dates waiting on
        # a person. Lazy because the Overview body is rendered on every
        # project load (tab switching is client-side), so a workspace that
        # plans no dates must not pay for the four queries, and a lazy
        # ``?panel=`` fetch that renders another tab must not either.
        ctx["overview_milestones"] = SimpleLazyObject(
            lambda: (
                milestone_services.project_overview(project, today)
                if workspace_plans_dates(project.workspace)
                else None
            ),
        )

        # Aging WIP: the timestamp the task last changed status (its
        # ``task.status_changed`` activity row), so the board can show how
        # long a card has sat in its current column. One correlated
        # subquery — not an N+1. Falls back to ``created_at`` in the
        # template when the task never changed status.
        last_status_change = (
            ActivityLog.objects.filter(
                target_type=ActivityLog.TARGET_TASK,
                target_id=OuterRef("pk"),
                event_type="task.status_changed",
            )
            .order_by("-created_at", "-id")
            .values("created_at")[:1]
        )
        base = (
            Task.objects.work()
            .filter(project=project)
            # ``epic__project__workspace`` + ``milestone`` for the same
            # reason ``_user_task_qs`` carries them: the plan chip and the
            # Epic / Milestone columns read the epic's title and the
            # milestone's name off every row, and they render on every row
            # now — the Display switches hide them with a class rather than
            # dropping them from the markup. Without the joins each row was
            # one query, and a column nobody turns on was hiding its cost.
            .select_related(
                "assignee",
                "reporter",
                "parent",
                "project__workspace",
                "epic__project__workspace",
                "milestone",
            )
            .prefetch_related("labels", "blocks", "blocked_by")
            .annotate(status_since=Subquery(last_status_change))
        )
        params = _params_with_archive_cookie(self.request)
        base = apply_task_filters(base, params, request_user=self.request.user)
        # Backlog (planned/ready) is always rendered into the DOM; the "Show
        # backlog" toggle hides/shows it client-side (instant), like "Show
        # archived" — see acta.js ``rowMatches`` + kanban column hiding. The
        # Backlog tab uses ``base`` too (it filters to planned/ready itself).
        view_base = base
        # Both bodies render in the DOM; table honors ``?order=``,
        # kanban keeps the fixed status grouping. We sort once per
        # body — the difference is small enough not to need separate
        # querysets, but mixing orderings on a single list would
        # confuse one of the two views.
        # Lazy for the same reason as on All Tasks: the table reads its
        # rows as JSON (ADR 0039) and must not pay for this list.
        table_tasks = SimpleLazyObject(
            lambda: list(
                apply_task_ordering(
                    view_base,
                    self.request.GET,
                    default_ordering=("status", "-priority", "-updated_at"),
                )
            )
        )
        ctx["table_tasks"] = table_tasks
        # See AllTasksView for the rationale — keeps "clear sort"
        # entirely client-side. Ordering uses the comma-separated
        # querystring shape, not the ORM field tuple, because the
        # client comparators key off the sort-key (``updated``), not
        # the model field (``updated_at``).
        ctx["default_order"] = "status,-priority,-updated"

        # Table-only HTMX swap (column sort header): skip the kanban
        # column build and the five list-axis grouping passes — only
        # ``_table.html`` will render, so those would be wasted work.
        # Cuts sort latency from "rebuild everything" to "ORDER BY +
        # the table partial".
        table_only = self.request.headers.get("HX-Target") == "task-table-root"
        # All non-active view bodies (kanban, table, list, timeline, backlog)
        # render as empty ``data-panel-slot`` divs and are filled by ``acta.js``
        # via ``?panel=<key>`` after first paint (and on demand after a
        # ``acta:task-created`` invalidation). Keeps the cross-view rebuild
        # cost off the cold-load path and guarantees every panel is fresh on
        # the next switch after a create.
        ctx["lazy_view_panels"] = True
        # Per-view lazy panel fragments. Each fetch builds ONLY its own
        # ctx so a table-sort or list-axis switch doesn't pay for the
        # other panels' grouping passes.
        panel = self.request.GET.get("panel")
        if panel == "kanban":
            ctx.update(
                self._kanban_columns_ctx(
                    view_base=view_base,
                    table_tasks=table_tasks,
                    project=project,
                    today=today,
                ),
            )
            return ctx
        if panel == "table":
            ctx["tasks"] = table_tasks
            ctx["show_labels"] = True
            ctx.update(_column_flags(self.request, project.workspace))
            ctx["table_colspan"] = _table_colspan(ctx)
            return ctx
        if panel == "list":
            ctx.update(self._list_axes_ctx(project=project))
            return ctx
        if panel == "plan":
            ctx.update(_plan_context(self.request, table_tasks, today, project=project))
            return ctx
        if panel == "graph":
            ctx.update(self._graph_ctx(project))
            return ctx
        if panel == "backlog":
            ctx.update(_backlog_context(list(base), today=today))
            return ctx
        if panel == "archive":
            ctx.update(_archive_context(self._archive_tasks(project), today=today))
            return ctx
        if table_only:
            ctx["tasks"] = table_tasks
            ctx["show_labels"] = True
        else:
            # Full inner render. With ``lazy_view_panels`` only the active
            # view body renders inline (siblings render as empty
            # ``data-panel-slot`` divs and pull their fragments via
            # ``?panel=`` after first paint), so build the context for the
            # active view alone — not table + kanban + list at once.
            ctx["tasks"] = table_tasks
            if view_mode == "kanban":
                ctx.update(
                    self._kanban_columns_ctx(
                        view_base=view_base,
                        table_tasks=table_tasks,
                        project=project,
                        today=today,
                    ),
                )
            elif view_mode == "list":
                ctx.update(self._list_axes_ctx(project=project))
            elif view_mode == "plan":
                ctx.update(_plan_context(self.request, table_tasks, today, project=project))
            elif view_mode == "graph":
                ctx.update(self._graph_ctx(project))
            elif view_mode == "backlog":
                ctx.update(_backlog_context(list(base), today=today))
            elif view_mode == "archive":
                ctx.update(_archive_context(self._archive_tasks(project), today=today))

        ctx["cycle_banner"] = _cycle_banner(self.request)

        # Per-project page: scope project + workspace filters away.
        # Show labels in the table view (matches All Tasks layout).
        # ``show_backlog`` / ``show_archived`` resolved from cookies so the
        # sidebar toggles render in their persisted state.
        sidebar_params = params.copy()
        sidebar_params["show_backlog"] = resolve_show_backlog(self.request)
        ctx.update(
            filter_sidebar_context(
                self.request,
                hide_assignee=True,
                hide_project=True,
                hide_status=(view_mode == "kanban"),
                hide_my_projects_toggle=True,
                show_backlog_toggle=True,
                htmx_target="#project-view-panel",
                extra_preserved={"view": view_mode},
                effective_params=sidebar_params,
                # Scoped to users who actually have a task in this
                # project (any status) — picking from every workspace
                # member would clutter the strip with people who never
                # appeared on the board.
                available_assignees=list(
                    get_user_model()
                    # ``assigned_tasks__kind``: someone who owns only an
                    # epic here would appear in the strip and then match
                    # no rows, because the board drops epics.
                    .objects.filter(assigned_tasks__project=self.object, assigned_tasks__kind=Task.KIND_TASK)
                    .exclude(pk=self.request.user.pk)
                    .order_by("first_name", "last_name", "username")
                    .distinct(),
                ),
            )
        )
        ctx["show_labels"] = True
        ctx.update(_column_flags(self.request, project.workspace))
        ctx["table_colspan"] = _table_colspan(ctx)

        return ctx


@require_POST
@login_required
def toggle_project_favourite(request, slug_prefix):
    """Star / unstar a project from the user's favourites.

    Sidebar nav lists only favourited projects. Project list cards
    expose a star toggle that POSTs here; response is the freshly
    rendered star button (so the icon flips state in place) plus an
    OOB swap of the sidebar nav list so the new entry appears /
    disappears live.
    """
    project = _get_user_project_or_404(request.user, slug_prefix)
    user = request.user
    if user.favourite_projects.filter(pk=project.pk).exists():
        user.favourite_projects.remove(project)
        is_favourite = False
    else:
        user.favourite_projects.add(project)
        is_favourite = True
    star_html = render_to_string(
        "web/projects/_project_favourite_star.html",
        {"project": project, "is_favourite": is_favourite, "oob": True},
        request=request,
    )
    # The favourites OOB reads ``active_workspace`` / ``nav_has_favourites``
    # straight from the ``workspace_nav`` context processor (request passed),
    # so it re-renders the active workspace's freshly-updated favourites.
    sidebar_oob = render_to_string(
        "web/_sidebar_favourites_oob.html",
        {},
        request=request,
    )
    return HttpResponse(star_html + sidebar_oob)


@require_POST
@login_required
def set_project_icon(request, slug_prefix):
    """Set the project's Lucide icon name from the curated picker.

    ``Project.icon`` is a free-text Lucide name (admin can set anything;
    the renderer falls back to ``folder`` on unknowns). The user-facing
    picker only exposes a curated subset listed in
    ``apps.projects.icons.PROJECT_ICONS`` — submissions outside that
    list are 400'd so an end-user can't paste in a custom Lucide name
    that would render but break the visual catalog.

    Empty value clears the icon (reverts to the ``folder`` default).
    Response is the freshly-rendered icon thumb that the picker swaps
    into ``#project-icon-thumb`` (the trigger element on the overview
    header) so the change is visible without a full page reload.
    """
    from apps.projects.icons import is_curated, is_curated_color

    project = _get_user_project_or_404(request.user, slug_prefix)
    # Each field is updated only when present in the form so the
    # colour-picker form (which omits ``icon``) doesn't accidentally
    # blank the icon, and vice-versa for the icon grid (which omits
    # ``icon_color``). Empty-string submissions are explicit clears.
    update_fields = []
    if "icon" in request.POST:
        icon = request.POST.get("icon", "").strip()
        if icon and not is_curated(icon):
            return HttpResponseBadRequest("icon not in curated set")
        if project.icon != icon:
            project.icon = icon
            update_fields.append("icon")
    if "icon_color" in request.POST:
        color = request.POST.get("icon_color", "").strip()
        if color and not is_curated_color(color):
            return HttpResponseBadRequest("icon_color not in curated palette")
        if project.icon_color != color:
            project.icon_color = color
            update_fields.append("icon_color")
    if update_fields:
        project.save(update_fields=update_fields)
    thumb_html = render_to_string(
        "web/projects/_project_icon_thumb.html",
        {"project": project},
        request=request,
    )
    # OOB swap: the sidebar nav also renders this project's icon via
    # ``[data-project-icon-for]``. Appending the OOB partial here means
    # the rail icon refreshes the moment the picker fires — no need to
    # navigate or hard-refresh.
    sidebar_oob = render_to_string(
        "web/projects/_project_icon_sidebar_oob.html",
        {"project": project},
        request=request,
    )
    return HttpResponse(thumb_html + sidebar_oob)


@require_POST
@login_required
def set_project_name(request, slug_prefix):
    """Rename a project from the overview header.

    Workspace admins and the project's own lead may rename; anyone else
    gets a 403. The name is display-only — ``slug_prefix`` carries the
    URLs and the task identifiers, so a rename never invalidates a link
    or renumbers a task.

    An empty submission re-renders the current name unchanged. The field
    is required at the model level, and a silent restore beats a 400 the
    inline editor has nowhere to show.

    Args:
        request: POST carrying ``name``.
        slug_prefix: Project slug prefix from the URL.

    Returns:
        The re-rendered name cell, plus an out-of-band copy for the
        sidebar so the rail label follows immediately.
    """
    project = _get_user_project_or_404(request.user, slug_prefix)
    if not (_user_is_workspace_admin(request.user, project.workspace) or project.lead_id == request.user.id):
        return HttpResponseForbidden("workspace admin or project lead only")
    new_name = (request.POST.get("name") or "").strip()[: Project._meta.get_field("name").max_length]
    if new_name and new_name != project.name:
        project.name = new_name
        project.save(update_fields=["name"])
    cell_html = render_to_string(
        "web/projects/_overview_name.html",
        {
            "project": project,
            "viewer_can_rename_project": True,
        },
        request=request,
    )
    sidebar_oob = render_to_string(
        "web/projects/_project_name_sidebar_oob.html",
        {"project": project},
        request=request,
    )
    return HttpResponse(cell_html + sidebar_oob)


@require_POST
@login_required
def set_project_description(request, slug_prefix):
    """Inline description (Markdown) update on the project overview.

    Mirrors the task-description edit flow: the TipTap editor blurs,
    submits the latest Markdown via HTMX, server saves and re-renders
    the cell. No length cap — descriptions can be long.
    """
    project = _get_user_project_or_404(request.user, slug_prefix)
    new_description = request.POST.get("description", "")
    project.description = new_description
    project.save(update_fields=["description"])
    # Same trick as the task description endpoint — return 204 + no
    # body and let the editor JS update its baseline. Re-rendering the
    # cell would re-mount TipTap and cause the page-scroll hop Vox
    # reported.
    return HttpResponse(status=204)


@require_POST
@login_required
def set_project_notify_scope(request, slug_prefix):
    """Toggle the project's ``notify_members_only`` flag.

    Admin-only. Returns the same form back so the checkbox state reflects
    the persisted value; HTMX swaps it in place. No toast — the change is
    cheap, the checkbox itself is the affordance.
    """
    project = _get_user_project_or_404(request.user, slug_prefix)
    if not _user_is_workspace_admin(request.user, project.workspace):
        return HttpResponseForbidden("admin only")
    new_value = request.POST.get("notify_members_only") == "on"
    if project.notify_members_only != new_value:
        project.notify_members_only = new_value
        project.save(update_fields=["notify_members_only"])
    return HttpResponse(
        render_to_string(
            "web/projects/_overview_notify_scope.html",
            {"project": project},
            request=request,
        ),
    )


@require_POST
@login_required
def set_project_archived(request, slug_prefix):
    """Archive or unarchive a project — soft hide, all data retained.

    Owner/admin only. Reads ``archived`` (``"1"``/``"0"``). Archived
    projects drop out of the sidebar favourites and the active project
    list (the list shows them only under "Show archived"); an archived
    project keeps an Unarchive control on its overview. Redirects to the
    project list on archive and back to the overview on restore, with a
    flash toast.
    """
    project = _get_user_project_or_404(request.user, slug_prefix)
    if not _user_is_workspace_admin(request.user, project.workspace):
        return HttpResponseForbidden("admin only")
    archived = request.POST.get("archived") == "1"
    if project.archived != archived:
        project.archived = archived
        project.save(update_fields=["archived"])
    if archived:
        messages.success(request, _("Project “%(name)s” archived.") % {"name": project.name})
        return redirect("web:project_list")
    messages.success(request, _("Project “%(name)s” restored.") % {"name": project.name})
    return redirect("web:project_detail", slug_prefix=project.slug_prefix)


@require_POST
@login_required
def delete_project(request, slug_prefix):
    """Permanently delete a project and everything under it (DB cascade).

    Owner/admin only; irreversible. Requires ``confirm_slug`` to equal the
    project's ``slug_prefix`` — a typed-confirmation guard against an
    accidental delete. Cascades to tasks, comments, attachments, activity
    and the rest via their FKs. Redirects to the project list.
    """
    project = _get_user_project_or_404(request.user, slug_prefix)
    if not _user_is_workspace_admin(request.user, project.workspace):
        return HttpResponseForbidden("admin only")
    if (request.POST.get("confirm_slug") or "").strip() != project.slug_prefix:
        return HttpResponseBadRequest("slug confirmation does not match")
    name = project.name
    project.delete()
    messages.success(request, _("Project “%(name)s” deleted.") % {"name": name})
    return redirect("web:project_list")


def _cycle_histogram(hours: list[float]) -> dict[str, list]:
    """Bucket a list of cycle/lead-time hours into day-based ranges.

    Returns a ``{labels, data}`` pair ready for a Chart.js bar chart.
    Buckets: <1d, 1-2d, 2-3d, 3-5d, 5-10d, 10d+.
    """
    bounds = [
        (24, "< 1d"),
        (48, "1-2d"),
        (72, "2-3d"),
        (120, "3-5d"),
        (240, "5-10d"),
        (float("inf"), "10d+"),
    ]
    counts = [0] * len(bounds)
    for h in hours:
        for i, (hi, _label) in enumerate(bounds):
            if h < hi:
                counts[i] += 1
                break
    return {"labels": [label for _hi, label in bounds], "data": counts}


@require_POST
@login_required
def set_project_lead(request, slug_prefix):
    """Inline lead change on the project overview.

    Owner/admin only. Accepts an integer ``lead_id`` form field, or an
    empty value to clear the lead. The chosen user must be a member of
    the project's workspace; non-member ids 400. Returns the rendered
    lead cell fragment so HTMX can swap it in place.
    """
    project = _get_user_project_or_404(request.user, slug_prefix)
    if not _user_is_workspace_admin(request.user, project.workspace):
        return HttpResponseForbidden("admin only")
    raw = (request.POST.get("lead_id") or "").strip()
    if raw == "":
        new_lead = None
    else:
        try:
            user_id = int(raw)
        except (TypeError, ValueError):
            return HttpResponseBadRequest("invalid lead_id")
        new_lead = User.objects.filter(
            workspace_memberships__workspace=project.workspace,
            id=user_id,
        ).first()
        if new_lead is None:
            return HttpResponseBadRequest("user not a workspace member")
    project.lead = new_lead
    project.save(update_fields=["lead"])
    project.refresh_from_db(fields=["lead"])
    return HttpResponse(
        render_to_string(
            "web/projects/_overview_lead.html",
            {
                "project": project,
                "workspace_members": _project_workspace_members(project, exclude_user=None),
            },
            request=request,
        ),
    )


@require_POST
@login_required
def post_project_update(request, slug_prefix):
    """Create a status update from the project overview composer.

    Reads ``health`` (one of :attr:`ProjectUpdate.HEALTH_CHOICES`) and a
    Markdown ``body``, authored by the current user. Returns the rendered
    update card so HTMX can prepend it to the overview Updates list.

    Args:
        request: Django request carrying ``health`` + ``body`` fields.
        slug_prefix: Project slug prefix from the URL.

    Returns:
        Rendered ``_overview_update_card.html`` for the new update, or
        400 when ``health`` is invalid or ``body`` is empty.
    """
    from apps.projects.stats import compute_update_stats, resolve_stats_window_start

    project = _get_user_project_or_404(request.user, slug_prefix)
    health = (request.POST.get("health") or "").strip()
    if health not in {key for key, _ in ProjectUpdate.HEALTH_CHOICES}:
        return HttpResponseBadRequest("invalid health")
    body = (request.POST.get("body") or "").strip()
    if not body:
        return HttpResponseBadRequest("body required")
    # Snapshot the project counters BEFORE creating the new update — the
    # window starts at the previous update's ``created_at``, and creating
    # this update first would make the window collapse to zero seconds.
    stats = {}
    if request.POST.get("include_stats") == "on":
        stats = compute_update_stats(project, since=resolve_stats_window_start(project))
    update = ProjectUpdate.objects.create(
        project=project,
        author=request.user,
        health=health,
        body=body,
        stats=stats,
    )
    notify_project_update_created(update=update, actor=request.user)
    update.reaction_summary = []
    update.can_modify = True
    return HttpResponse(
        render_to_string(
            "web/projects/_overview_update_card.html",
            {
                "update": update,
                "health_labels": dict(ProjectUpdate.HEALTH_CHOICES),
            },
            request=request,
        ),
    )


@require_POST
@login_required
def post_announcement(request):
    """Broadcast an announcement to every member of the active workspace.

    Gated to owners/admins, or any member when the workspace enables
    ``allow_member_announcements``. Reads a ``title`` (subject) and a
    Markdown ``body``. Fans out one ANNOUNCEMENT notification per member via
    :func:`notify_announcement` (the sender is self-suppressed); linked
    members are always force-notified on Telegram too.

    Args:
        request: Django request carrying ``title`` / ``body``.

    Returns:
        ``HttpResponse`` 204 with an ``HX-Trigger`` carrying the recipient
        count on success; 400 when the active workspace or fields are
        missing; 403 when the user may not announce here.
    """
    workspace = resolve_active_workspace(request)
    if workspace is None:
        return HttpResponseBadRequest("no active workspace")
    if not (_is_workspace_admin(request.user.id, workspace.id) or workspace.allow_member_announcements):
        return HttpResponseForbidden("not allowed to announce")
    title = (request.POST.get("title") or "").strip()
    body = (request.POST.get("body") or "").strip()
    if not title or not body:
        return HttpResponseBadRequest("title and body required")
    count = notify_announcement(
        workspace_id=workspace.id,
        actor=request.user,
        title=title,
        body=body,
    )
    response = HttpResponse(status=204)
    response["HX-Trigger"] = json.dumps({"acta:announcement-sent": {"count": count}})
    return response


def _get_user_update_or_404(user, pk):
    """Resolve a project update scoped to the user's workspaces.

    Args:
        user: The acting :class:`User`.
        pk: ProjectUpdate primary key.

    Returns:
        The :class:`ProjectUpdate` with project + author preloaded.

    Raises:
        Http404: If the update is missing or in another workspace.
    """
    return get_object_or_404(
        ProjectUpdate.objects.select_related("project__workspace", "author", "milestone").filter(
            project__workspace__memberships__user=user,
        ),
        pk=pk,
    )


def _can_modify_update(user, update):
    """Return True if ``user`` may edit/delete ``update``.

    The author and workspace admins always may. An update Acta's AI wrote
    has no author, so the project's lead looks after it instead.
    """
    if update.author_id is not None and update.author_id == user.id:
        return True
    if update.by_ai and update.project.lead_id == user.id:
        return True
    return _is_workspace_admin(user.id, update.project.workspace_id)


def _render_overview_update_card(request, update):
    """Render one overview update card, fully decorated (reactions + thread)."""
    user_id = request.user.id
    _attach_update_reactions([update], user_id)
    _attach_update_thread_reactions(update, user_id)
    update.can_modify = _can_modify_update(request.user, update)
    return render_to_string(
        "web/projects/_overview_update_card.html",
        {
            "update": update,
            "health_labels": dict(ProjectUpdate.HEALTH_CHOICES),
        },
        request=request,
    )


@login_required
def update_edit_form(request, pk):
    """Render the in-place edit composer (health chips + TipTap) for an update.

    Loaded via ``hx-get`` into the overview card's ``#update-body-<pk>``
    slot, or into the inbox preview's ``#inbox-update-body`` slot when the
    user clicks Edit on the Updates tab (``?source=inbox``). The editor
    mounts on ``htmx:afterSwap``, pre-filled from the update body.

    Returns:
        Rendered ``_update_edit_form.html``, 403 if not permitted, or 404
        for a foreign / missing update.
    """
    update = _get_user_update_or_404(request.user, pk)
    if not _can_modify_update(request.user, update):
        raise PermissionDenied()
    ctx = {
        "update": update,
        "health_labels": dict(ProjectUpdate.HEALTH_CHOICES),
    }
    if request.GET.get("source") == "inbox":
        # Inbox surface — Save replaces the preview body, Cancel restores it.
        preview_url = reverse("web:inbox_update_preview", kwargs={"pk": update.id})
        save_url = reverse("web:edit_project_update", kwargs={"pk": update.id})
        ctx.update(
            {
                "post_url": f"{save_url}?source=inbox",
                "submit_target": "#inbox-update-body",
                "submit_swap": "innerHTML",
                "cancel_url": preview_url,
                "cancel_target": "#inbox-preview",
                "cancel_swap": "innerHTML",
            },
        )
    return HttpResponse(
        render_to_string(
            "web/projects/_update_edit_form.html",
            ctx,
            request=request,
        ),
    )


@login_required
def update_card_fragment(request, pk):
    """Re-render one overview update card (used by the edit Cancel)."""
    update = _get_user_update_or_404(request.user, pk)
    return HttpResponse(_render_overview_update_card(request, update))


@require_POST
@login_required
def edit_project_update(request, pk):
    """Save an edit to a project update; return its refreshed overview card.

    Allowed for the author or a workspace admin/owner. Reads ``health`` +
    ``body``; ``updated_at`` bumps so the card shows ``(edited)``. Updates
    are not on the activity log (ADR 0009), so no event is emitted.

    Returns:
        The refreshed ``_overview_update_card.html``, 400 on bad health /
        empty body, 403 if not permitted, or 404 for a foreign update.
    """
    update = _get_user_update_or_404(request.user, pk)
    if not _can_modify_update(request.user, update):
        raise PermissionDenied()
    health = (request.POST.get("health") or "").strip()
    if health not in {key for key, _ in ProjectUpdate.HEALTH_CHOICES}:
        return HttpResponseBadRequest("invalid health")
    body = (request.POST.get("body") or "").strip()
    if not body:
        return HttpResponseBadRequest("body required")
    update.health = health
    update.body = body
    update.save(update_fields=["health", "body", "updated_at"])
    if request.GET.get("source") == "inbox":
        # Inbox surface — primary swap replaces the body slot; an OOB
        # fragment refreshes the health pill in the header so a health
        # change after save is reflected without a full preview reload.
        _attach_update_reactions([update], request.user.id)
        _attach_update_thread_reactions(update, request.user.id)
        update.can_modify = True  # already gated by ``_can_modify_update`` above
        body_html = render_to_string("web/_inbox_update_body.html", {"u": update}, request=request)
        health_html = render_to_string(
            "web/_health_pill.html",
            {"health": update.health, "health_labels": dict(ProjectUpdate.HEALTH_CHOICES)},
            request=request,
        )
        oob = f'<span id="inbox-update-health-pill" hx-swap-oob="innerHTML">{health_html}</span>'
        return HttpResponse(body_html + oob)
    return HttpResponse(_render_overview_update_card(request, update))


@require_POST
@login_required
def delete_project_update(request, pk):
    """Delete a project update and re-render the overview latest-update slot.

    Allowed for the author or a workspace admin/owner. Comments cascade.
    The overview shows only the latest update, so the response is the
    re-rendered ``#overview-updates-list`` (the new latest card, or empty)
    plus an ``HX-Trigger`` flipping the panel's ``hasUpdates`` so the
    empty-state shows when the last update is gone.

    Returns:
        The re-rendered list fragment, 403 if not permitted, or 404 for a
        foreign / missing update.
    """
    update = _get_user_update_or_404(request.user, pk)
    if not _can_modify_update(request.user, update):
        raise PermissionDenied()
    project = update.project
    update.delete()
    if request.GET.get("source") == "inbox":
        # Inbox surface — clear the preview pane and fire an event so the
        # left-hand inbox list refetches (the deleted row disappears) and
        # the unread badge recomputes.
        response = HttpResponse(
            render_to_string("web/_inbox_update_preview.html", {"selected_update": None}, request=request),
        )
        response["HX-Trigger"] = json.dumps({"acta:update-deleted": {"id": pk}})
        return response
    latest = list(project.updates.select_related("author", "milestone").order_by("-created_at", "-id")[:1])
    html = ""
    if latest:
        html = _render_overview_update_card(request, latest[0])
    response = HttpResponse(html)
    response["HX-Trigger"] = json.dumps({"updates-changed": {"hasUpdates": bool(latest)}})
    return response


@require_POST
@login_required
def toggle_project_member(request, slug_prefix):
    """Toggle a single user in / out of the project's members M2M.

    Accepts an integer ``user_id`` form field. The user must be a
    member of the project's workspace; non-member ids 400. Returns
    the rendered members chip list fragment.
    """
    project = _get_user_project_or_404(request.user, slug_prefix)
    raw = (request.POST.get("user_id") or "").strip()
    try:
        user_id = int(raw)
    except (TypeError, ValueError):
        return HttpResponseBadRequest("invalid user_id")
    user = User.objects.filter(
        workspace_memberships__workspace=project.workspace,
        id=user_id,
    ).first()
    if user is None:
        return HttpResponseBadRequest("user not a workspace member")
    if project.members.filter(pk=user.pk).exists():
        project.members.remove(user)
    else:
        project.members.add(user)
    members = list(project.members.order_by("first_name", "last_name", "username"))
    return HttpResponse(
        render_to_string(
            "web/projects/_overview_members.html",
            {
                "project": project,
                "members": members,
                "workspace_members": _project_workspace_members(project, exclude_user=None),
            },
            request=request,
        ),
    )


def _project_workspace_members(project, *, exclude_user):
    """Return workspace members eligible to be project lead / members.

    Args:
        project: The :class:`Project` providing the workspace scope.
        exclude_user: Optionally drop this user from the result (used
            when the picker is for "add others").

    Returns:
        Ordered list of :class:`User`.
    """
    qs = project.workspace.members.order_by("first_name", "last_name", "username")
    if exclude_user is not None:
        qs = qs.exclude(pk=exclude_user.pk)
    return list(qs)


# -----------------------------------------------------------------------------
# Project create modal
# -----------------------------------------------------------------------------


@login_required
def create_project(request):
    """Create-project modal: GET renders the form, POST creates the project.

    ADR 0010 grants project creation to any workspace member (including
    plain Member role), so the only gate is workspace membership — no
    extra admin check here.

    GET:
        Returns the modal HTML fragment (``_create_project_modal.html``).
        Re-fires itself on workspace ``<select>`` change via ``hx-get``
        so the lead picker can refresh against the new workspace's
        members.

    POST:
        Validates name + slug_prefix + workspace + lead; on success
        creates the :class:`Project` and tells HTMX to navigate to the
        new project's detail page via ``HX-Redirect``.
    """
    if request.method == "POST":
        return _create_project_post(request)
    if not _is_htmx_partial(request):
        return redirect("/projects/")
    return _create_project_get(request)


def _create_project_get(request):
    """Render the create-project modal pre-filled from the querystring.

    The workspace dropdown change event fires this view again with the
    new workspace pre-selected (``?workspace=<id>``), so the lead
    picker can re-populate with that workspace's members.

    With no explicit ``?workspace=``, the form opens on the workspace the
    user is currently in. Falling back to the alphabetically first one
    instead silently aimed the form at an unrelated workspace: opening it
    from inside "UNU" pre-selected "KSU24", and the only hint was a slug
    collision against projects the user could not even see from there.
    """
    workspaces = list(Workspace.objects.filter(memberships__user=request.user).order_by("name"))
    selected_workspace = None
    raw_ws = request.GET.get("workspace") or ""
    if raw_ws:
        try:
            ws_id = int(raw_ws)
        except (TypeError, ValueError):
            ws_id = None
        if ws_id is not None:
            selected_workspace = next((w for w in workspaces if w.pk == ws_id), None)
    if selected_workspace is None:
        active = resolve_active_workspace(request, members=workspaces)
        if active is not None:
            selected_workspace = next((w for w in workspaces if w.pk == active.pk), None)
    if selected_workspace is None and workspaces:
        selected_workspace = workspaces[0]

    members = []
    if selected_workspace is not None:
        members = list(selected_workspace.members.order_by("first_name", "last_name", "username"))

    return HttpResponse(
        render_to_string(
            "web/_create_project_modal.html",
            {
                "workspaces": workspaces,
                "selected_workspace": selected_workspace,
                "members": members,
                "pre_name": request.GET.get("name") or "",
                "pre_slug_prefix": request.GET.get("slug_prefix") or "",
                "pre_description": request.GET.get("description") or "",
                "pre_lead_id": _safe_int(request.GET.get("lead")),
            },
            request=request,
        ),
    )


def _safe_int(raw):
    """Return ``int(raw)`` or ``None`` — small helper used by the GET path."""
    try:
        return int(raw) if raw not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _create_project_post(request):
    """Validate + persist a new project and HX-Redirect to its detail page.

    All access checks: the workspace must be one the user is a member
    of; the lead (if set) must also be a workspace member. Anything
    else returns ``400`` with a short reason. The slug_prefix is
    matched against the regex from the model validator BEFORE the DB
    insert so the bad-shape case returns a friendlier ``400`` than a
    raw IntegrityError.
    """
    raw_workspace = request.POST.get("workspace") or ""
    try:
        workspace_id = int(raw_workspace)
    except (TypeError, ValueError):
        return HttpResponseBadRequest(_("Invalid workspace"))
    workspace = Workspace.objects.filter(
        memberships__user=request.user,
        pk=workspace_id,
    ).first()
    if workspace is None:
        return HttpResponseBadRequest(_("Workspace not accessible"))

    name = (request.POST.get("name") or "").strip()
    if not name:
        return HttpResponseBadRequest(_("Name is required"))
    if len(name) > 120:
        return HttpResponseBadRequest(_("Name too long"))

    slug_prefix = (request.POST.get("slug_prefix") or "").strip().upper()
    if not re.match(r"^[A-Z]{2,6}$", slug_prefix):
        return HttpResponseBadRequest(_("Slug prefix must be 2–6 uppercase Latin letters."))
    if Project.objects.filter(workspace=workspace, slug_prefix=slug_prefix).exists():
        return HttpResponseBadRequest(_("Slug prefix already used in this workspace"))

    description = request.POST.get("description") or ""

    lead = None
    raw_lead = (request.POST.get("lead") or "").strip()
    if raw_lead:
        try:
            lead_id = int(raw_lead)
        except (TypeError, ValueError):
            return HttpResponseBadRequest(_("Invalid lead"))
        lead = User.objects.filter(
            workspace_memberships__workspace=workspace,
            pk=lead_id,
        ).first()
        if lead is None:
            return HttpResponseBadRequest(_("Lead must be a member of the project's workspace."))

    with transaction.atomic():
        project = Project.objects.create(
            workspace=workspace,
            name=name,
            slug_prefix=slug_prefix,
            description=description,
            lead=lead,
        )
        # Creator is the first member by default — otherwise the "Mine"
        # tab would hide the project they just made (and so would the
        # sidebar "My Projects" filter).
        project.members.add(request.user)
        if lead is not None and lead != request.user:
            project.members.add(lead)

    # Boosted client-side nav (no full-page reload / loader): swap
    # ``#app-content`` to the new project and close the modal via
    # ``acta:project-created``. The new project isn't a favourite yet, so
    # the sidebar (favourites only) needs no refresh.
    response = HttpResponse(status=204)
    response["HX-Trigger"] = "acta:project-created"
    response["HX-Location"] = json.dumps(
        {
            "path": project_path(project),
            "target": "#app-content",
            "select": "#app-content",
            "swap": "outerHTML show:top",
            "headers": {"HX-Boosted": "true"},
        }
    )
    return response
