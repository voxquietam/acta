"""All Tasks and My Work pages, plus their facet endpoints."""

import datetime

from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Count, F, Q
from django.http import HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import SimpleLazyObject
from django.views.generic import ListView, TemplateView

from apps.projects.models import Project
from apps.sync import local_first
from apps.tasks.models import Task
from apps.web import focus
from apps.web import kanban as kanban_lanes
from apps.web.filters import (
    apply_task_filters,
    apply_task_ordering,
    assignee_facet_counts,
    available_assignees_for,
    available_projects_for,
    filter_sidebar_context,
    normalise_assignee_tokens,
    project_facet_counts,
    resolve_show_backlog,
    resolve_show_my_projects,
    visible_assignee_facets,
    visible_project_facets,
)
from apps.web.grouping import group_tasks
from apps.web.nav import resolve_active_workspace
from apps.web.task_rows import payload_response
from apps.web.views_common import _MY_WORK_ACTIVE_STATUSES, _MY_WORK_BACKLOG_STATUSES, _is_htmx_partial, _user_task_qs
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
    _params_with_all_tasks_cookies,
    _params_with_archive_cookie,
    _persist_archive_cookie,
    _plan_context,
    _resolve_list_axis,
    _resolve_view_mode,
    _retired_statuses,
    _table_colspan,
    _wip_context,
)
from apps.workspaces.models import Workspace


def _my_work_base_qs(user, workspace):
    """Base My Work queryset: ``user``'s tasks in ``workspace``, windowed.

    Scopes to tasks assigned to ``user`` that are either active / backlog
    or done within the last 7 days — the same window the My Work list and
    its project facet counts share, so the per-project numbers match the
    rows. No ``select_related`` / ordering: callers add what they need
    (the list adds joins + ordering, the facet counter only aggregates).

    Args:
        user: The owner of the My Work view.
        workspace: The active workspace, or ``None``.

    Returns:
        An unordered ``Task`` queryset (empty when ``workspace`` is None).
    """
    if workspace is None:
        return Task.objects.none()
    done_cutoff = timezone.now() - datetime.timedelta(days=7)
    # ``.work()``: an epic can carry an assignee, but it is not something
    # the owner does this week — it is the umbrella over what they do.
    return (
        Task.objects.work()
        .filter(
            assignee=user,
            project__workspace=workspace,
        )
        .filter(
            Q(status__in=_MY_WORK_ACTIVE_STATUSES + _MY_WORK_BACKLOG_STATUSES)
            | Q(status=Task.STATUS_DONE, updated_at__gte=done_cutoff),
        )
    )


def _my_work_queryset(user, params, workspace, *, restrict_to_project_ids=None):
    """Resolve the filtered, ordered My Work queryset for ``user``.

    Scoped to ``workspace`` (the user's active workspace); ``None`` means
    the user belongs to no workspace, so the queryset is empty. Querystring
    filters (``params``) narrow the base queryset — except the assignee
    filter, which is implicit (``me``). Done tasks reach the queryset via
    the page-specific ``Q(status=DONE, updated_at>=cutoff)`` clause so the
    "Recently done" bucket stays populated without showing ancient done
    rows. The not-started backlog (planned / ready) is kept in the
    queryset too — hidden by default and revealed by the client-side
    Show-backlog toggle (``rowMatches`` in acta.js); a JSON export folds
    the ``show_backlog`` cookie into ``params`` so ``_filter_backlog`` can
    gate it server-side instead. If the user picks specific statuses in
    the sidebar, those override the open/recently-done split
    (``apply_task_filters`` honours the selection).

    ``restrict_to_project_ids`` opts My Work into the "only my projects"
    scope when the sidebar toggle is in its default position; passing
    ``None`` widens to every workspace project the user can already see.

    Returns:
        A ``Task`` queryset ordered by due date, priority and recency.
    """
    if workspace is None:
        return Task.objects.none()
    base = (
        _my_work_base_qs(user, workspace)
        .select_related(
            "project__workspace",
            "assignee",
            "reporter",
            "parent__project",
            # The plan chip on every My Work row reads both names, and the
            # table's Epic cell links to the epic — that URL reads the
            # epic's project and workspace.
            "epic__project__workspace",
            "milestone",
        )
        .prefetch_related(
            "labels",
            "blocks",
            "blocked_by",
        )
    )
    if restrict_to_project_ids is not None:
        base = base.filter(project_id__in=restrict_to_project_ids)
    base = apply_task_filters(base, params, request_user=user)
    return base.order_by(
        F("due_date").asc(nulls_last=True),
        "-priority",
        "-updated_at",
    )


def _my_work_tasks(user, params, workspace, *, restrict_to_project_ids=None):
    """Return the My Work tasks for ``user`` as a list.

    See :func:`_my_work_queryset` for the scope and the filters. Grouping
    into sections is delegated to :func:`apps.web.grouping.group_tasks`.

    Returns:
        The evaluated task list.
    """
    return list(
        _my_work_queryset(
            user,
            params,
            workspace,
            restrict_to_project_ids=restrict_to_project_ids,
        ),
    )


class AllTasksView(LoginRequiredMixin, ListView):
    """Workspace-wide task index at ``/tasks/``.

    Lists every task across every workspace the user belongs to,
    with querystring-driven filters (status, priority, project,
    workspace, label, assignee, search). The full filtered set
    renders into a single scrollable block — the team is small
    enough that hundreds of rows render fine, and pagination
    actively gets in the way of the filter-and-scan workflow.
    HTMX requests get the inner partial only — page chrome stays
    cached.
    """

    context_object_name = "tasks"

    def get(self, request, *args, **kwargs):
        """Answer ``?panel=rows`` with the table's JSON rows, else render.

        The rows payload (ADR 0039) goes through :meth:`get_queryset`, so it
        is filtered and ordered exactly like the table it feeds.

        Args:
            request: The active request.
            *args: Positional URL arguments.
            **kwargs: Keyword URL arguments.

        Returns:
            The JSON rows response or the rendered page.
        """
        if request.GET.get("panel") == "rows":
            return payload_response(request, self.get_queryset())
        return super().get(request, *args, **kwargs)

    def get_template_names(self):
        """Full page on cold load, inner fragment for HTMX filter swaps.

        ``HX-Target=task-table-root`` short-circuits to just the
        ``_table.html`` partial — used by the column-sort handler so
        re-sorting doesn't pay the cost of rebuilding kanban + the
        five list-axis grouping passes.
        """
        if self.request.headers.get("HX-Target") == "task-table-root":
            return ["web/projects/_table.html"]
        if self.request.GET.get("panel") == "table":
            return ["web/projects/_table.html"]
        if self.request.GET.get("panel") == "kanban":
            return ["web/projects/_kanban.html"]
        if self.request.GET.get("panel") == "list":
            # ``?panel=list&axis_only=KEY`` is the per-axis lazy fetch fired by
            # the in-panel axis tab on first switch (Wave 3 PR-1 F4). Renders
            # just the section bundle for KEY (no list-panel chrome / Alpine
            # wrapper) so the htmx ``innerHTML`` swap drops it straight into
            # the pending placeholder.
            if self.request.GET.get("axis_only"):
                return ["web/projects/_list_axis_section.html"]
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
            return ["web/_all_tasks_inner.html"]
        return ["web/all_tasks.html"]

    def _graph_ctx(self):
        """Relationship-graph context for the whole active workspace.

        Unlike the project board this one can be large, so the payload
        limit in ``_graph_context`` usually trims it to the connected
        tasks and the client refetches when the user asks for everything.
        """
        active = resolve_active_workspace(self.request)
        scope = (
            # Epics are out of the graph until epic membership is drawn
            # as its own edge kind: an epic has no blocks / related /
            # parent edges of its own, so it would render as an isolated
            # dot and eat payload budget. See ADR 0036.
            _user_task_qs(self.request.user).work().filter(project__workspace=active, archived_at__isnull=True)
            if active
            else Task.objects.none()
        )
        return _graph_context(
            scope,
            user=self.request.user,
            workspace=active,
            include_all=self.request.GET.get("graph_all") == "1",
        )

    def get_queryset(self):
        """Filter the user's accessible tasks by querystring params.

        Returned in table order (``?order=`` querystring) — kanban
        ordering is computed in :meth:`get_context_data` from the same
        filtered set since both bodies render simultaneously.

        Note: the "Show my projects" toggle is enforced **client-side**
        only (acta.js ``rowMatches`` hides rows whose ``data-project-id``
        isn't in the user's project set), same pattern as Show backlog /
        Show archived. Server returns every workspace task so the client
        can flip the toggle without a round-trip.
        """
        # ``_user_task_qs`` stays epic-inclusive on purpose — the detail
        # page and every link / mention / menu endpoint resolve through
        # it — so the boards drop epics here instead. See ADR 0036.
        qs = _user_task_qs(self.request.user).work()
        active = resolve_active_workspace(self.request)
        qs = qs.filter(project__workspace=active) if active else qs.none()
        params = _params_with_all_tasks_cookies(self.request)
        # Server gates planned/ready behind the Show-backlog toggle so the
        # client doesn't ship rows it would only turn around and hide via
        # ``rowMatches`` (the asymmetry was visible as ~13 rows flickering on
        # every chip change). ``default_show_backlog=False`` plus the cookie
        # merge in ``_params_with_all_tasks_cookies`` keeps server + client
        # in lockstep with whatever the user last toggled.
        qs = apply_task_filters(qs, params, request_user=self.request.user, default_show_backlog=False)
        return apply_task_ordering(qs, params)

    def _backlog_tasks(self):
        """Planned + ready for the Backlog tab — independent of the
        ``show_backlog`` toggle (which only hides them from the other views).

        Server returns every workspace planned/ready task; the "Show my
        projects" toggle hides non-member rows client-side."""
        active = resolve_active_workspace(self.request)
        if active is None:
            return []
        qs = _user_task_qs(self.request.user).work().filter(project__workspace=active)
        params = _params_with_archive_cookie(self.request)
        return list(apply_task_filters(qs, params, request_user=self.request.user))

    def _archive_tasks(self):
        """Archived rows for the Archive tab — bypasses the ``show_archived``
        toggle (the whole point of the tab is to see them) but keeps the rest
        of the filter sidebar in play so the user can narrow the archive by
        project / assignee / label etc.

        Like the active task queryset, archive rows are not narrowed by
        "Show my projects" server-side — client toggles it on/off."""
        active = resolve_active_workspace(self.request)
        if active is None:
            return []
        qs = _user_task_qs(self.request.user).work().filter(project__workspace=active, archived_at__isnull=False)
        params = self.request.GET.copy()
        # ``apply_task_filters`` would otherwise hide them again under the
        # default ``show_archived=False``; force the toggle on for this view.
        params["show_archived"] = "1"
        return list(apply_task_filters(qs, params, request_user=self.request.user))

    def render_to_response(self, context, **response_kwargs):
        """Persist ``view_mode`` + ``show_archived`` + ``list_axis`` cookies.

        Also stores or clears the local-first opt-in when ``?beta=`` asks
        (ADR 0042).
        """
        response = super().render_to_response(context, **response_kwargs)
        local_first.persist_choice(self.request, response)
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

    def _kanban_columns_ctx(self, table_tasks, queryset=None):
        """Kanban column context for the kanban body (inline or ``?panel=kanban``).

        Without lanes the board renders its cards from the JSON rows (ADR
        0039): the columns are built empty from one grouped count, and
        ``table_tasks`` is never evaluated. A board sliced into lanes keeps
        the server-rendered cards, since the lanes are a server-side regroup.

        Args:
            table_tasks: The already-filtered task list (lazy).
            queryset: The filtered queryset behind ``table_tasks``; enables
                the JSON board when given.

        Returns:
            A context dict with ``wip_mode`` + ``columns`` (+ ``vboard``).
        """
        workspace = resolve_active_workspace(self.request)
        wip_mode, wip_limits, wip_over = _wip_context(workspace)
        lanes_axis = kanban_lanes.resolve_lanes(self.request)
        if queryset is not None and lanes_axis == kanban_lanes.DEFAULT_LANES:
            counts = dict(queryset.order_by().values_list("status").annotate(n=Count("id")))
            return {
                "wip_mode": wip_mode,
                "vboard": True,
                "columns": _build_kanban_columns(
                    [],
                    wip_mode=wip_mode,
                    wip_limits=wip_limits,
                    over_by_status=wip_over,
                    hide_statuses=_retired_statuses(workspace),
                    counts=counts,
                ),
                "lanes_axis": lanes_axis,
                "lanes_options": kanban_lanes.lane_options(lanes_axis),
                "lanes": [],
            }
        kanban_tasks = sorted(
            table_tasks,
            key=lambda t: (
                Task.STATUS_VALUES.index(t.status) if t.status in Task.STATUS_VALUES else 99,
                -(t.priority or 0),
                -t.updated_at.timestamp(),
            ),
        )
        # All columns (incl. planned / ready) are always built; the kanban
        # hides the planned / ready columns client-side when the backlog
        # toggle is off (acta.js), so the toggle is instant. A column the
        # workspace retired is a different matter — it is not hidden, it
        # is not there.
        return {
            "wip_mode": wip_mode,
            "columns": _build_kanban_columns(
                kanban_tasks,
                wip_mode=wip_mode,
                wip_limits=wip_limits,
                over_by_status=wip_over,
                hide_statuses=_retired_statuses(workspace),
            ),
            **self._lanes_ctx(kanban_tasks, statuses=_board_statuses(workspace)),
        }

    def _lanes_ctx(self, kanban_tasks, project=None, statuses=None):
        """The board's lanes, when it is sliced by one.

        Args:
            kanban_tasks: The board's tasks, already ordered.
            project: The project in view, or ``None``.
            statuses: The columns the workspace keeps, so a lane splits
                the same way the board above it does.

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

    def _list_axes_ctx(self, table_tasks):
        """List-view context (inline list body or ``?panel=list``).

        The list renders from the JSON rows and groups them in the browser
        (ADR 0039), so the shell needs only the axis picker. The older
        ``?panel=list&axis_only=KEY`` fragment still answers with
        server-grouped ``sections`` for clients that ask for it.

        Args:
            table_tasks: The already-filtered task list (lazy).

        Returns:
            A context dict: ``list_axis`` + ``list_axis_options`` + ``vlist``,
            or ``sections`` on the per-axis fragment path.
        """
        list_axis_keys = _optional_axes(
            ("deadline", "status", "priority", "assignee", "project"),
            resolve_active_workspace(self.request),
        )
        axis_only = self.request.GET.get("axis_only")
        if axis_only and axis_only in list_axis_keys:
            return {
                "sections": group_tasks(table_tasks, axis_only, request_user=self.request.user),
            }
        list_axis = _resolve_list_axis(self.request, default="project", options=list_axis_keys)
        # The list groups its JSON rows in the browser (ADR 0039): every
        # axis is a client-side regroup, so nothing is grouped here.
        return {
            "list_axis": list_axis,
            "list_axis_options": _list_axis_options(list_axis_keys, list_axis),
            "list_sections_by_axis": {},
            "vlist": True,
        }

    def get_context_data(self, **kwargs):
        """Attach filter sidebar context + kanban columns when needed.

        Assignee lives in the top strip, not in the sidebar.
        """
        ctx = super().get_context_data(**kwargs)
        view_mode = _resolve_view_mode(
            self.request,
            default="table",
            allow_backlog=True,
            allow_archive=True,
            allow_graph=True,
            allow_plan=True,
        )
        ctx["view_mode"] = view_mode
        ctx["allow_graph"] = True
        ctx["allow_plan"] = True
        ctx["view_panel_target"] = "#task-list-wrapper"
        ctx["show_project"] = True
        ctx["show_labels"] = True
        ctx.update(_column_flags(self.request, resolve_active_workspace(self.request)))
        ctx["table_colspan"] = _table_colspan(ctx)
        if local_first.wants_local_first(self.request):
            ctx["local_first"] = True
            ctx["local_first_config"] = local_first.client_config(
                self.request,
                resolve_active_workspace(self.request),
            )
        # All Tasks renders only the *active* view body inline and lazy-loads
        # the rest via ``?panel=`` (see _view_panel.html). Keeps the
        # workspace-wide page — and every structural-filter round-trip — light
        # instead of rendering table + kanban + list together.
        ctx["lazy_view_panels"] = True
        # Always populate the per-task display dicts — ``_task_row.html``
        # uses them via ``status_labels|get_item:task.status`` etc., and
        # the partial may render on either the full page path or the
        # lazy ``?panel=list`` path.
        ctx["status_labels"] = Task.STATUS_LABELS
        ctx["priority_labels"] = dict(Task.PRIORITY_CHOICES)
        ctx["today"] = timezone.localdate()
        # Default sort order, exposed to the client so a "clear sort"
        # click can re-apply it without a server round-trip. Mirrors
        # the ``default_ordering`` argument passed to
        # ``apply_task_ordering`` (or the Task.Meta.ordering fallback
        # when none is set). Format: comma-separated keys with ``-``
        # prefix meaning descending — same shape as ``?order=`` itself.
        ctx["default_order"] = "-updated"
        # Both bodies render in the DOM so the Alpine ``viewMode`` store
        # can toggle visibility with no round-trip. ``tasks`` (from
        # ``get_queryset``, ``?order=``-aware) feeds the table; columns
        # group a kanban-ordered copy by status.
        # Lazy: the table fetches its rows as JSON (ADR 0039), so a table
        # render never needs the task list — only the server-rendered
        # views (kanban, list, plan) pay for evaluating it.
        queryset = ctx["tasks"]
        table_tasks = SimpleLazyObject(lambda: list(queryset))
        ctx["table_tasks"] = table_tasks
        ctx["tasks"] = table_tasks

        # ``?panel=plan`` — lazy fetch of just the Plan tree. Across the
        # workspace the cut reads the same way it does in one project;
        # a milestone belongs to the workspace, so nothing has to change.
        if self.request.GET.get("panel") == "plan":
            ctx.update(_plan_context(self.request, table_tasks, ctx["today"]))
            return ctx

        # ``?panel=graph`` — lazy fetch of just the relationship board.
        if self.request.GET.get("panel") == "graph":
            ctx.update(self._graph_ctx())
            return ctx

        # ``?panel=backlog`` — lazy fetch of just the grooming body.
        if self.request.GET.get("panel") == "backlog":
            ctx.update(_backlog_context(self._backlog_tasks(), today=ctx["today"]))
            return ctx

        # ``?panel=archive`` — lazy fetch of just the archived-rows body.
        if self.request.GET.get("panel") == "archive":
            ctx.update(_archive_context(self._archive_tasks(), today=ctx["today"]))
            return ctx

        # ``?panel=table`` — lazy fetch of just the table body. ``table_tasks``
        # + ``show_labels`` are already in ``ctx`` above; nothing else needed.
        if self.request.GET.get("panel") == "table":
            return ctx

        # ``?panel=kanban`` — lazy fetch of just the kanban body.
        if self.request.GET.get("panel") == "kanban":
            ctx.update(self._kanban_columns_ctx(table_tasks, queryset))
            return ctx

        # ``?panel=list`` — lazy fetch of just the list body.
        if self.request.GET.get("panel") == "list":
            ctx.update(self._list_axes_ctx(table_tasks))
            return ctx

        # Table-only HTMX swap (column sort header) renders just ``_table.html``
        # — table_tasks is already set, so nothing more to build.
        if self.request.headers.get("HX-Target") == "task-table-root":
            return ctx

        # Full inner render. With lazy panels only the *active* view body is
        # rendered inline (the rest are empty ``?panel=`` slots), so build
        # context for the active view alone — not table + kanban + list at once.
        if view_mode == "kanban":
            ctx.update(self._kanban_columns_ctx(table_tasks, queryset))
        elif view_mode == "list":
            ctx.update(self._list_axes_ctx(table_tasks))
        elif view_mode == "plan":
            ctx.update(_plan_context(self.request, table_tasks, ctx["today"]))
        elif view_mode == "graph":
            ctx.update(self._graph_ctx())
        elif view_mode == "backlog":
            ctx.update(_backlog_context(self._backlog_tasks(), today=ctx["today"]))
        elif view_mode == "archive":
            ctx.update(_archive_context(self._archive_tasks(), today=ctx["today"]))
        # The inner page's empty state. ``exists()`` so a table render, which
        # never needs the task list, does not evaluate ``table_tasks`` here.
        ctx["has_tasks"] = queryset.exists()
        ctx["cycle_banner"] = _cycle_banner(self.request)
        sidebar_params = _params_with_archive_cookie(self.request)
        sidebar_params["show_backlog"] = resolve_show_backlog(self.request)
        sidebar_params["show_my_projects"] = resolve_show_my_projects(self.request)
        ctx.update(
            filter_sidebar_context(
                self.request,
                hide_assignee=True,
                show_backlog_toggle=True,
                project_facets=True,
                assignee_facets=True,
                extra_preserved={"view": view_mode},
                effective_params=sidebar_params,
            )
        )
        return ctx


@login_required
def filter_facets(request):
    """Live facet fragments for the filter sidebar (All Tasks scope).

    Returns ``_facets.html`` — the project-rows partial and the assignee-strip
    chips, each a container the client morphs into its match on a filter
    change. Every facet count reflects the current filters with its OWN axis
    excluded (standard facet semantics); zero-count chips drop (selected ones
    kept).

    Computes ONLY what it renders — the project + assignee rosters and their
    two ``GROUP BY`` aggregations — rather than the whole sidebar context, so
    a filter change doesn't pay for the label/cycle queries it would throw
    away. Runs in parallel with the panel refetch and stays well under it.
    """
    active = resolve_active_workspace(request)
    if active is None:
        return HttpResponse("")
    params = _params_with_all_tasks_cookies(request)
    # Counts have to match the rows: the boards drop epics, so the
    # facets must too, or every project reads one too many.
    base = Task.objects.work().filter(project__workspace=active)

    p_counts = project_facet_counts(base, params, request_user=request.user)
    selected_projects = {int(p) for p in params.getlist("project") if p.isdigit()}
    excluded_projects = {int(p) for p in params.getlist("xproject") if p.isdigit()}
    projects = visible_project_facets(
        available_projects_for(active),
        p_counts,
        selected_ids=selected_projects,
        excluded_ids=excluded_projects,
    )

    a_counts = assignee_facet_counts(base, params, request_user=request.user)
    selected_assignees = normalise_assignee_tokens(params.getlist("assignee"), request.user)
    excluded_assignees = normalise_assignee_tokens(params.getlist("xassignee"), request.user)
    assignees = visible_assignee_facets(
        available_assignees_for(request, active),
        a_counts,
        selected_ids=selected_assignees,
        excluded_ids=excluded_assignees,
    )

    return render(
        request,
        "web/_facets.html",
        {
            "project_facets": True,
            "available_projects": projects,
            "selected_projects": selected_projects,
            "excluded_projects": excluded_projects,
            "assignee_facets": True,
            "available_assignees": assignees,
            "selected_assignees": selected_assignees,
            "excluded_assignees": excluded_assignees,
            "assignee_facet_me": a_counts.get(request.user.id, 0),
            "assignee_facet_unassigned": a_counts.get(None, 0),
        },
    )


def _my_work_calls_context(user, active):
    """Return the My Work calls strip context: upcoming + recent past calls.

    Personal: only meetings the user takes part in (a participant) or logged
    (``created_by``), in the active workspace. Upcoming are soonest-first;
    past are most-recent-first for the thin "recent calls" strip. Both
    capped so the strip never grows unbounded.
    """
    from apps.meetings.models import Meeting

    if active is None:
        return {"upcoming_calls": [], "past_calls": []}
    now = timezone.now()
    base = (
        Meeting.objects.filter(workspace=active)
        .filter(Q(participants=user) | Q(created_by=user))
        .distinct()
        .select_related("project")
        .prefetch_related("participants")
    )
    return {
        "upcoming_calls": list(base.filter(happened_at__gte=now).order_by("happened_at")[:9]),
        "past_calls": list(base.filter(happened_at__lt=now).order_by("-happened_at")[:12]),
    }


def _focus_context(user, workspace, today, meetings):
    """Build the My Work focus strip in one read of the viewer's work.

    Args:
        user: The viewer.
        workspace: The active workspace, or ``None`` for all of them.
        today: Reference date.
        meetings: Their upcoming calls, already loaded for the page.

    Returns:
        Everything the strip draws — the ranked shortlist and its size,
        the day's counts, the tidy-up chips, the commitments, what is
        free to pick up, the four KPI cards, and the right-hand column
        of people, days, calls and what others did.
    """
    tasks = focus.focus_tasks(user, workspace)
    ranked = focus.do_first(tasks, today)
    rows = ranked[: focus.DO_FIRST_LIMIT]
    built = {
        "rows": rows,
        "ranked": len(ranked),
        "summary": focus.summary(tasks, today),
        "tidy": focus.tidy_up(tasks, today),
        # Every ranked task, not just the six on screen: a task that
        # missed the cut is still pressing, and "ready, unblocked, not in
        # Do first" listing a 119-day-overdue row reads as a bug.
        "pick": focus.pick_next(tasks, ranked, today),
        "commitments": focus.commitments(user, tasks, today),
        "kpi": focus.kpi(user, workspace, tasks, today),
        "people": focus.people(user, workspace, tasks),
        "week": focus.week(tasks, today),
        "calls": focus.calls(meetings, tasks, today),
        "feed": focus.feed(user, workspace),
    }
    # What "Everything else" is else to. Every block above that draws a
    # task by name, so the bar underneath can say how much work the
    # viewer has that the page has not already put in front of them.
    shown = {row["task"].id for row in built["rows"]}
    shown |= {row["task"].id for row in built["pick"]}
    for card in built["commitments"]["hot"]:
        for group in card["groups"]:
            shown |= {row["task"].id for row in group["rows"]}
    built["rest"] = sum(1 for task in tasks if task.id not in shown)
    # One flag the template can branch on. Without it the strip's outer
    # gate has to list every block, and the block added next is the one
    # nobody remembers to add to the list.
    built["any"] = any(
        (
            built["rows"],
            built["summary"],
            built["tidy"],
            built["pick"],
            built["commitments"]["hot"],
            built["commitments"]["steady"],
            built["kpi"],
            built["people"],
            built["calls"],
            built["feed"],
        ),
    )
    return built


class MyWorkView(LoginRequiredMixin, TemplateView):
    """The user's personal task inbox at ``/my-work/``.

    Lists every task assigned to the user across workspaces, grouped
    by a deadline-aware bucket. Filterable via the shared filter
    sidebar (assignee filter hidden — always implicitly the user).
    """

    def get(self, request, *args, **kwargs):
        """Answer ``?panel=rows`` with the list's JSON rows, else render.

        The rows feed the grouped list behind "Everything else" (ADR 0039),
        filtered exactly like the page.

        Args:
            request: The active request.
            *args: Positional URL arguments.
            **kwargs: Keyword URL arguments.

        Returns:
            The JSON rows response or the rendered page.
        """
        if request.GET.get("panel") == "rows":
            return payload_response(
                request,
                _my_work_queryset(
                    request.user,
                    _params_with_archive_cookie(request),
                    resolve_active_workspace(request),
                ),
            )
        return super().get(request, *args, **kwargs)

    def get_template_names(self):
        """Full page on cold load, inner fragment for HTMX filter swaps.

        ``?axis_only=KEY`` is the per-axis lazy fetch fired the first
        time the user switches to an axis the cold load left as a
        placeholder. Returns just that axis's sections — the same
        contract All Tasks has used since Wave 3 PR-1 F4.
        """
        if self.request.GET.get("axis_only"):
            return ["web/projects/_list_axis_section.html"]
        if _is_htmx_partial(self.request):
            return ["web/_my_work_inner.html"]
        return ["web/my_work.html"]

    def render_to_response(self, context, **response_kwargs):
        """Persist the ``show_archived`` + ``list_axis`` toggles."""
        response = super().render_to_response(context, **response_kwargs)
        _persist_archive_cookie(response, _params_with_archive_cookie(self.request))
        # A per-axis fetch reads the preference, never writes it back: the
        # client switched axis locally and owns the cookie until then.
        if context.get("list_axis") and not self.request.GET.get("axis_only"):
            response.set_cookie(
                "acta_list_axis",
                context["list_axis"],
                max_age=60 * 60 * 24 * 365,
                samesite="Lax",
            )
        return response

    def get_context_data(self, **kwargs):
        """Build the list panel + filter sidebar context.

        My Work has the same axis picker as All Tasks / project detail
        but excludes the ``assignee`` axis (already implicitly the
        current user). Default axis is ``deadline``.
        """
        ctx = super().get_context_data(**kwargs)
        params = _params_with_archive_cookie(self.request)
        active = resolve_active_workspace(self.request)
        # "Show my projects" toggle is client-side (acta.js rowMatches),
        # so the server always returns every workspace task assigned to
        # the user — the toggle hides foreign-project rows in the DOM.
        queryset = _my_work_queryset(self.request.user, params, active)
        ctx["has_any_tasks"] = queryset.exists()
        # The focus strip reads the viewer's open work once and answers
        # every block off that one list — the ranking, the five counts and
        # the tidy-up chips. Lazy so the ``?axis_only=`` fragment, which
        # renders a list group and nothing else, does not pay for it.
        ctx["today"] = timezone.localdate()
        ctx["status_labels"] = Task.STATUS_LABELS
        ctx["priority_labels"] = dict(Task.PRIORITY_CHOICES)
        ctx.update(_my_work_calls_context(self.request.user, active))
        ctx["focus"] = SimpleLazyObject(
            lambda: _focus_context(self.request.user, active, ctx["today"], ctx["upcoming_calls"]),
        )
        # The grouped list lives behind the "Everything else" disclosure
        # and in the page's own scroll, not in a bounded box of its own.
        ctx["list_in_flow"] = True
        ctx["rest_open"] = self.request.COOKIES.get("acta_my_work_rest") == "1"
        list_axis_keys = _optional_axes(("deadline", "status", "priority", "project"), active)
        list_axis = _resolve_list_axis(self.request, default="deadline", options=list_axis_keys)
        ctx["list_axis"] = list_axis
        ctx["list_axis_options"] = _list_axis_options(list_axis_keys, list_axis)
        # The recently_done bucket stays visible on the deadline axis even
        # when empty — the inbox layout My Work shipped with from day one.
        ctx["list_keep_empty"] = ["recently_done"]
        axis_only = self.request.GET.get("axis_only")
        if axis_only in list_axis_keys:
            # The older per-axis fragment, still answered server-side.
            ctx["sections"] = group_tasks(
                list(queryset),
                axis_only,
                request_user=self.request.user,
                keep_empty={"recently_done"} if axis_only == "deadline" else (),
            )
        else:
            # The list groups its JSON rows in the browser (ADR 0039).
            ctx["list_sections_by_axis"] = {}
            ctx["vlist"] = True
        # Personal WIP: flag the statuses where the current user holds more
        # than their per-person workspace limit, so the status-axis section
        # headers can warn (e.g. "!! 4/2 over WIP" next to In progress).
        wip_self_over = {}
        if active:
            mode, limits = active.wip_config()
            if mode == Workspace.WIP_PERSONAL and limits:
                rows = (
                    Task.objects.work()
                    .filter(
                        project__workspace=active,
                        assignee=self.request.user,
                        archived_at__isnull=True,
                        status__in=list(limits.keys()),
                    )
                    .values("status")
                    .annotate(n=Count("id"))
                )
                for row in rows:
                    cap = limits.get(row["status"])
                    if cap and row["n"] > cap:
                        wip_self_over[row["status"]] = {"count": row["n"], "limit": cap}
        ctx["wip_self_over"] = wip_self_over
        # The Project filter section only offers projects the user actually
        # has tasks in — no point filtering My Work by a project with none.
        my_work_projects = list(
            Project.objects.filter(
                workspace=active,
                tasks__assignee=self.request.user,
            )
            .select_related("workspace")
            .order_by("workspace__name", "name")
            .distinct()
            if active
            else []
        )
        sidebar_params = params.copy()
        sidebar_params["show_my_projects"] = resolve_show_my_projects(self.request)
        sidebar_params["show_backlog"] = resolve_show_backlog(self.request)
        ctx.update(
            filter_sidebar_context(
                self.request,
                available_projects=my_work_projects,
                hide_assignee=True,
                hide_project=False,
                project_facets=True,
                facet_base_qs=_my_work_base_qs(self.request.user, active),
                facet_url=reverse("web:my_work_facets"),
                show_backlog_toggle=True,
                backlog_tab_aware=False,
                htmx_target="#my-work-content",
                effective_params=sidebar_params,
            )
        )

        return ctx


@login_required
def my_work_facets(request):
    """Live project-facet fragment for the My Work filter sidebar.

    My-Work counterpart of :func:`filter_facets`: re-renders the project
    rows partial with per-project counts under the current filters, but
    scoped to the user's own assigned tasks (the same base the My Work
    list draws from) instead of every task in the workspace. Only the
    project axis is faceted — My Work hides the assignee filter (it is
    always implicitly the current user).
    """
    active = resolve_active_workspace(request)
    if active is None:
        return HttpResponse("")
    params = _params_with_archive_cookie(request)
    counts = project_facet_counts(
        _my_work_base_qs(request.user, active),
        params,
        request_user=request.user,
    )
    selected_projects = {int(p) for p in params.getlist("project") if p.isdigit()}
    excluded_projects = {int(p) for p in params.getlist("xproject") if p.isdigit()}
    available = list(
        Project.objects.filter(
            workspace=active,
            tasks__assignee=request.user,
        )
        .select_related("workspace")
        .order_by("workspace__name", "name")
        .distinct()
    )
    projects = visible_project_facets(
        available,
        counts,
        selected_ids=selected_projects,
        excluded_ids=excluded_projects,
    )
    return render(
        request,
        "web/_facets.html",
        {
            "project_facets": True,
            "available_projects": projects,
            "selected_projects": selected_projects,
            "excluded_projects": excluded_projects,
        },
    )
