"""Shared task-list filter logic.

Used by AllTasksView, MyWorkView, and ProjectDetailView — they all
filter the same kind of Task queryset by the same set of querystring
params. This module centralises the parsing + filter-application so
the three views share one canonical implementation.
"""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db.models import Case, Count, Exists, F, IntegerField, OuterRef, Q, Value, When
from django.db.models.functions import Lower
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from apps.activity.models import ActivityLog
from apps.comments.models import Comment
from apps.labels.services import grouped_labels
from apps.projects.models import Project
from apps.tasks.models import Task
from apps.web.nav import resolve_active_workspace
from apps.web.plan import COLUMNS as PLAN_COLUMNS
from apps.web.plan import resolve_columns as resolve_plan_columns


def apply_task_filters(qs, params, *, request_user, default_show_done=True, default_show_backlog=True):
    """Apply querystring filters to a Task queryset.

    Each field is handled by a focused helper so this function stays
    flat and the per-field logic (include + exclude pair) is local.
    Add a new filter dimension by adding a helper and one extra call
    here.

    Args:
        qs: Base Task queryset (already scoped).
        params: ``request.GET``-like mapping with ``getlist``.
        request_user: For the ``assignee=me`` filter shortcut.
        default_show_done: When False, done tasks are excluded unless
            the caller opts in via explicit ``status``. All pages
            currently default True (done stays visible) — the flag is
            kept as a seam for a future per-user preference where the
            user can toggle "always hide done" once and for all in
            their settings.
    """
    qs = _filter_archived(qs, params)
    qs = _filter_status(qs, params, default_show_done=default_show_done)
    qs = _filter_backlog(qs, params, default_show_backlog=default_show_backlog)
    qs = _filter_int_field(qs, params, field="priority", include="priority", exclude="xpriority")
    qs = _filter_int_field(qs, params, field="size", include="size", exclude="xsize")
    qs = _filter_int_field(qs, params, field="project_id", include="project", exclude="xproject")
    # Workspace is no longer a filter axis — it's the global active-workspace
    # scope (see apps.web.nav.resolve_active_workspace); the queryset reaching
    # here is already scoped to one workspace.
    qs = _filter_assignee(qs, params, request_user)
    qs = _filter_labels(qs, params)
    qs = _filter_cycle(qs, params)
    qs = _filter_milestone(qs, params)
    qs = _filter_due(qs, params)
    qs = _filter_meta(qs, params)
    qs = _filter_date_range(qs, params)
    qs = _filter_search(qs, params)
    qs = _filter_ai_only(qs, params, request_user)
    return qs


def project_facet_counts(base_qs, params, *, request_user):
    """Tasks-per-project counts for the sidebar's project facet (SPIKE).

    Standard faceted-search semantics: every active filter is applied
    EXCEPT the project axis itself, so each project chip shows how many
    tasks it would contribute under the current filters — switching the
    project selection still surfaces non-zero options instead of every
    other chip collapsing to 0. Resolves in one ``GROUP BY`` query.

    Args:
        base_qs: Task queryset already scoped to the page (e.g. the
            active workspace). Visibility defaults (archived / backlog /
            cancelled) come from ``apply_task_filters`` so the counts
            match what the list actually shows.
        params: ``request.GET``-like mapping (the same effective params
            the sidebar renders from — cookies already merged in).
        request_user: For the ``assignee=me`` shortcut.

    Returns:
        ``{project_id: count}``. Projects with no matching task are
        absent; callers default a missing id to 0.
    """
    facet_params = params.copy()
    for key in ("project", "xproject"):
        if key in facet_params:
            del facet_params[key]
    rows = (
        apply_task_filters(base_qs, facet_params, request_user=request_user)
        .values("project_id")
        .annotate(n=Count("id"))
    )
    return {row["project_id"]: row["n"] for row in rows}


def visible_project_facets(available_projects, counts, *, selected_ids, excluded_ids):
    """Filter + stamp project rows for the sidebar's project facet.

    Keeps a project only when it has a non-zero count under the current
    filters, OR it is explicitly selected / excluded (so the user can
    always toggle an active project off even after a sibling filter zeroed
    its count). Stamps ``facet_count`` on each surviving project. Shared by
    the cold-load sidebar render and the live facet endpoint so both apply
    the same hide-zeros rule.

    Returns:
        The filtered list of projects, each carrying ``facet_count``.
    """
    rows = []
    for proj in available_projects:
        count = counts.get(proj.id, 0)
        if count == 0 and proj.id not in selected_ids and proj.id not in excluded_ids:
            continue
        proj.facet_count = count
        rows.append(proj)
    return rows


def assignee_facet_counts(base_qs, params, *, request_user):
    """Faceted task count per assignee (and unassigned).

    Mirror of :func:`project_facet_counts` for the assignee axis: every
    active filter applies EXCEPT the assignee axis itself. One GROUP BY.

    Returns:
        ``{assignee_id_or_None: count}``. The ``None`` key is the
        unassigned bucket; numeric keys are user ids (the ``me`` / "You"
        chip reads the request user's own id).
    """
    facet_params = params.copy()
    for key in ("assignee", "xassignee"):
        if key in facet_params:
            del facet_params[key]
    rows = (
        apply_task_filters(base_qs, facet_params, request_user=request_user)
        .values("assignee_id")
        .annotate(n=Count("id"))
    )
    return {row["assignee_id"]: row["n"] for row in rows}


def visible_assignee_facets(available_assignees, counts, *, selected_ids, excluded_ids):
    """Filter + stamp member chips for the sidebar's assignee facet.

    Keeps a member only when they have a non-zero count under the current
    filters, OR are explicitly selected / excluded. Stamps ``facet_count``.
    The "You" and "Unassigned" chips are always rendered (their counts are
    passed separately), so they are not part of this list. ``selected_ids``
    / ``excluded_ids`` are the string token sets from the querystring.
    """
    rows = []
    for user in available_assignees:
        count = counts.get(user.id, 0)
        if count == 0 and str(user.id) not in selected_ids and str(user.id) not in excluded_ids:
            continue
        user.facet_count = count
        rows.append(user)
    return rows


def normalise_assignee_tokens(values, user):
    """Fold the viewer's own user id into the ``me`` token.

    The assignee strip pins the viewer as a single ``me`` chip and leaves
    them out of the roster (:func:`available_assignees_for`), so a link
    filtering by their numeric id — the dashboard heat-map builds one —
    lit up no chip at all. The sidebar then read "no assignee filter",
    the client-side pass mirrored that empty state back into the URL, and
    the board was left server-filtered with a client that no longer knew
    it: every card a peer pushed over SSE landed visible on a board
    filtered to someone else, and only a reload put it right.

    ``apply_task_filters`` accepts both spellings (see :func:`_assignee_q`),
    so folding one into the other changes nothing about which tasks match.

    Args:
        values: Raw ``assignee`` / ``xassignee`` tokens from the querystring.
        user: The viewing user; anonymous users get the tokens untouched.

    Returns:
        The token set with the viewer's own id rewritten to ``me``.
    """
    tokens = set(values)
    if not (user and user.is_authenticated):
        return tokens
    own = str(user.id)
    return {"me" if token == own else token for token in tokens}


def available_projects_for(active):
    """Project picker options for a workspace, ordered for the sidebar.

    Shared by :func:`filter_sidebar_context` (cold render) and the live
    facet endpoint so both build the same list from one place.
    """
    if not active:
        return []
    return list(
        Project.objects.filter(workspace=active)
        .select_related("workspace")
        .order_by("workspace__name", "name")
        .distinct(),
    )


def available_assignees_for(request, active):
    """Assignee strip roster for a workspace.

    Active members of any shared workspace + former members who still
    carry orphan task assignments, EXCLUDING the request user (pinned
    separately as the "You" chip). ``is_former`` is stamped on each and
    former members sort to the end. Shared by :func:`filter_sidebar_context`
    and the live facet endpoint. Two queries on purpose — the membership
    set and the orphan-assignee set are distinguished so the template can
    paint the "(former)" marker.
    """
    if not active:
        return []
    user_model = get_user_model()
    user = request.user
    active_member_ids = set(
        user_model.objects.filter(workspace_memberships__workspace=active)
        .exclude(pk=user.pk)
        .values_list("pk", flat=True)
        .distinct(),
    )
    former_assignee_ids = set(
        # Only assignments to real work count: an epic's owner who has
        # nothing else assigned would otherwise join the roster and then
        # filter the board down to nothing.
        user_model.objects.filter(assigned_tasks__project__workspace=active, assigned_tasks__kind=Task.KIND_TASK)
        .exclude(pk=user.pk)
        .exclude(pk__in=active_member_ids)
        .values_list("pk", flat=True)
        .distinct(),
    )
    roster = list(
        user_model.objects.filter(pk__in=active_member_ids | former_assignee_ids).order_by(
            "first_name",
            "last_name",
            "username",
        ),
    )
    for member in roster:
        member.is_former = member.pk in former_assignee_ids
    roster.sort(key=lambda u: (u.is_former, (u.first_name or u.username or "").lower()))
    return roster


def _filter_archived(qs, params):
    """Exclude archived tasks unless ``?show_archived=1`` is set.

    Archive is orthogonal to status — an archived task keeps its
    ``done`` (or whichever) status so unarchiving restores it. We
    hide them by default everywhere; the toggle in the filter sidebar
    flips the flag for one request.

    The view layer (``resolve_show_archived``) merges querystring +
    cookie into ``params`` before calling here, so a ``True`` cookie
    persists across navigations without the user re-toggling.
    """
    if "1" in params.getlist("show_archived"):
        return qs
    return qs.filter(archived_at__isnull=True)


def resolve_show_archived(request):
    """Resolve the effective ``show_archived`` for this request.

    Order: ``?show_archived=`` querystring → ``acta_show_archived``
    cookie → False. Returns ``"1"`` / ``"0"`` suitable for stuffing
    back into a mutable ``params`` copy that ``apply_task_filters``
    reads.

    The querystring carries **two** ``show_archived`` values when the
    toggle submits — a hidden ``0`` (so unchecked sends an explicit
    value) and the checkbox ``1`` if checked. ``params.get`` would
    pick the first ("0") and break the toggle; we look for ``"1"`` in
    the list explicitly.
    """
    raw_list = request.GET.getlist("show_archived")
    if raw_list:
        return "1" if "1" in raw_list else "0"
    return "1" if request.COOKIES.get("acta_show_archived") == "1" else "0"


def resolve_show_epic(request):
    """Resolve whether the table renders its optional Epic column.

    A column, not a scope: it changes what a row shows, never which rows
    exist, so it is read here and handed to the template rather than
    joining the filter pipeline. Same querystring → cookie → off ladder
    as the scope toggles, because it lives in the same Display menu.

    Args:
        request: The active ``HttpRequest``.

    Returns:
        ``"1"`` or ``"0"``.
    """
    raw_list = request.GET.getlist("show_epic")
    if raw_list:
        return "1" if "1" in raw_list else "0"
    return "1" if request.COOKIES.get("acta_show_epic") == "1" else "0"


def workspace_plans_dates(workspace) -> bool:
    """Whether this workspace has ever planned a date, read once per render.

    Milestones have no on/off switch — having one is the switch — so three
    places ask this on every render: the grouping axes, the Display menu
    and the table column. Three ``EXISTS`` for one fact is how a page's
    query count creeps, so the answer is memoised on the workspace
    instance, which ``resolve_active_workspace`` and ``project.workspace``
    both hand back unchanged within a request.

    Args:
        workspace: The workspace in scope, or ``None``.

    Returns:
        ``True`` when the workspace holds at least one milestone.
    """
    if workspace is None:
        return False
    cached = getattr(workspace, "_acta_plans_dates", None)
    if cached is None:
        cached = workspace.milestones.exists()
        workspace._acta_plans_dates = cached
    return cached


def resolve_show_milestone(request):
    """Resolve whether the table renders its optional Milestone column.

    Same shape as :func:`resolve_show_epic` and for the same reason: it
    changes what a row shows, never which rows exist.

    Args:
        request: The active ``HttpRequest``.

    Returns:
        ``"1"`` or ``"0"``.
    """
    raw_list = request.GET.getlist("show_milestone")
    if raw_list:
        return "1" if "1" in raw_list else "0"
    return "1" if request.COOKIES.get("acta_show_milestone") == "1" else "0"


def resolve_show_backlog(request):
    """Resolve the effective ``show_backlog`` for this request.

    Mirrors :func:`resolve_show_archived` (querystring → ``acta_show_backlog``
    cookie → off). Used by All Tasks, where the not-started backlog
    (planned / ready) is hidden by default and a sidebar toggle reveals it.
    """
    raw_list = request.GET.getlist("show_backlog")
    if raw_list:
        return "1" if "1" in raw_list else "0"
    return "1" if request.COOKIES.get("acta_show_backlog") == "1" else "0"


def resolve_show_my_projects(request, *, default="0"):
    """Resolve ``show_my_projects`` for this request.

    ``"1"`` narrows to projects the user is member of or leads;
    ``"0"`` widens to every project in the active workspace. Cookie
    cascade mirrors the other ``show_*`` toggles.

    Callers pass ``default`` because the two UIs that read this differ:

    * Filter-sidebar toggle on All Tasks / My Work — default ``"0"``
      (off): a fresh user sees everything that lives in the workspace
      and opts into narrowing.
    * Mine / All tab strip on ``/projects/`` — default ``"1"`` (Mine):
      the page is project-management focused, so the relevant default
      is the user's own boards.
    """
    raw_list = request.GET.getlist("show_my_projects")
    if raw_list:
        return "1" if "1" in raw_list else "0"
    cookie = request.COOKIES.get("acta_show_my_projects")
    if cookie is None:
        return default
    return "1" if cookie == "1" else "0"


def user_project_ids(user, workspace=None):
    """Return the set of project ids the user is member of or leads.

    Owner / admin role is intentionally NOT a free pass here — "Mine"
    must read as "boards I'm actually on", not "boards I can manage".
    Admins still see every project in the workspace via the "All" tab;
    the default "Mine" lens stays personal so leaving a project actually
    removes it from the user's everyday view. Project creation
    auto-adds the creator (and lead) to ``members`` so the project they
    just made doesn't immediately vanish.

    Scoped to ``workspace`` when given. Used by the view layer to narrow
    task querysets and by the project list view to draw the "Mine" tab.
    """
    qs = Project.objects.filter(Q(members=user) | Q(lead=user))
    if workspace is not None:
        qs = qs.filter(workspace=workspace)
    return set(qs.values_list("pk", flat=True))


def _filter_backlog(qs, params, *, default_show_backlog):
    """Hide planned / ready (the not-started backlog) unless asked to show.

    Off by default only where the caller opts in (``default_show_backlog
    =False``, i.e. All Tasks). When hidden, planned / ready drop out —
    except any the user explicitly selected in the status filter, so an
    explicit ``?status=planned`` still works. When ``show_backlog`` isn't
    in ``params`` at all (project detail, My Work) the default applies and
    nothing is hidden.
    """
    if "show_backlog" in params:
        show = "1" in params.getlist("show_backlog")
    else:
        show = default_show_backlog
    if show:
        return qs
    selected = set(params.getlist("status"))
    hide = [s for s in (Task.STATUS_PLANNED, Task.STATUS_READY) if s not in selected]
    return qs.exclude(status__in=hide) if hide else qs


def _filter_status(qs, params, *, default_show_done):
    """Apply ``status`` / ``xstatus`` (logical workflow column).

    Cancelled tasks are terminal and hidden by default in every list /
    table / kanban queryset — only an explicit ``?status=cancelled``
    (the sidebar status chip) brings them back. This is more aggressive
    than done (which ``default_show_done`` keeps visible) because a
    cancelled task is "won't do" and should stay out of the way.
    """
    statuses = params.getlist("status")
    if statuses:
        qs = qs.filter(status__in=statuses)
    else:
        if not default_show_done:
            qs = qs.exclude(status=Task.STATUS_DONE)
        qs = qs.exclude(status=Task.STATUS_CANCELLED)
    excluded = params.getlist("xstatus")
    if excluded:
        qs = qs.exclude(status__in=excluded)
    return qs


def _filter_int_field(qs, params, *, field, include, exclude):
    """Generic include/exclude pair for an integer-FK or enum column.

    Args:
        qs: Queryset to narrow.
        params: ``request.GET``-like mapping.
        field: ORM field path (e.g. ``"priority"``, ``"project_id"``).
        include: Querystring key for inclusion.
        exclude: Querystring key for exclusion (``x<include>``).
    """
    ins = _safe_int_list(params.getlist(include))
    if ins:
        qs = qs.filter(**{f"{field}__in": ins})
    outs = _safe_int_list(params.getlist(exclude))
    if outs:
        qs = qs.exclude(**{f"{field}__in": outs})
    return qs


def _assignee_q(values, request_user):
    """Build a ``Q`` clause from a list of ``assignee`` querystring values."""
    q = Q()
    user_ids = []
    for a in values:
        if a == "me":
            q |= Q(assignee=request_user)
        elif a == "unassigned":
            q |= Q(assignee__isnull=True)
        else:
            try:
                user_ids.append(int(a))
            except (TypeError, ValueError):
                pass
    if user_ids:
        q |= Q(assignee_id__in=user_ids)
    return q


def _filter_assignee(qs, params, request_user):
    """Apply ``assignee`` / ``xassignee`` with ``me`` / ``unassigned`` tokens."""
    assignees = params.getlist("assignee")
    if assignees:
        qs = qs.filter(_assignee_q(assignees, request_user))
    excluded = params.getlist("xassignee")
    if excluded:
        qs = qs.exclude(_assignee_q(excluded, request_user))
    return qs


def _filter_labels(qs, params):
    """Apply ``label`` / ``xlabel`` — exclude uses a subquery.

    The ``label=none`` token narrows to tasks carrying no label at all
    (used by the dashboard hygiene card); it takes precedence over any
    numeric ids in the same param.
    """
    raw = params.getlist("label")
    if "none" in raw:
        return qs.filter(labels__isnull=True)
    ins = _safe_int_list(raw)
    if ins:
        qs = qs.filter(labels__id__in=ins).distinct()
    outs = _safe_int_list(params.getlist("xlabel"))
    if outs:
        # Plain ``exclude(labels__id__in=...)`` drops a task if ANY of
        # its labels matches; we want "drop tasks that carry this label
        # at all". Resolve matching ids in a subquery first.
        matching = Task.objects.filter(labels__id__in=outs).values_list("id", flat=True)
        qs = qs.exclude(id__in=matching)
    return qs


def _filter_milestone(qs, params):
    """Apply the ``milestone`` filter: ``none`` or a milestone id.

    Accepts repeated ``?milestone=`` values, OR-combined:

    * ``none`` — work committed to no milestone.
    * a numeric milestone **id** — work committed to that one.

    No live "open milestones" token on purpose: the dock evaluates this
    axis in the browser, and the row cannot tell an open milestone from
    a closed one without carrying its state too. The picker already
    lists only open ones, so selecting them is the same question asked
    in a way both sides can answer.

    No ``milestone`` param leaves the queryset untouched.
    """
    values = params.getlist("milestone")
    if not values:
        return qs
    q = Q()
    ids = []
    for value in values:
        if value == "none":
            q |= Q(milestone__isnull=True)
        else:
            try:
                ids.append(int(value))
            except (TypeError, ValueError):
                continue
    if ids:
        q |= Q(milestone_id__in=ids)
    if q:
        qs = qs.filter(q)
    return qs


def _filter_cycle(qs, params):
    """Apply the ``cycle`` filter: ``active`` / ``backlog`` / a cycle id.

    Accepts repeated ``?cycle=`` values, OR-combined:

    * ``active`` — tasks in the workspace's active cycle.
    * ``backlog`` — tasks not committed to any cycle (``cycle IS NULL``).
    * a numeric cycle **id** — tasks in that specific cycle.

    No ``cycle`` param leaves the queryset untouched (cycles are an
    opt-in axis; absence means "don't filter by cycle").
    """
    values = params.getlist("cycle")
    if not values:
        return qs
    from apps.cycles.models import Cycle

    q = Q()
    ids = []
    for value in values:
        if value == "active":
            q |= Q(cycle__status=Cycle.ACTIVE)
        elif value == "backlog":
            q |= Q(cycle__isnull=True)
        else:
            try:
                ids.append(int(value))
            except (TypeError, ValueError):
                continue
    if ids:
        q |= Q(cycle_id__in=ids)
    if q:
        qs = qs.filter(q)
    return qs


def _filter_due(qs, params):
    """Apply the ``due`` deadline shortcut: ``overdue`` / ``soon`` / ``none``.

    Repeatable and OR-combined. ``overdue`` / ``soon`` implicitly drop
    done + cancelled tasks (a finished task is never "due"); ``none``
    keeps any status. Powers the dashboard attention + hygiene links and
    is a useful sidebar-free shortcut on its own.

    * ``overdue`` — ``due_date <= today`` and still open.
    * ``soon`` — ``due_date`` within the next 3 days and still open.
    * ``none`` — no due date set.
    """
    from datetime import timedelta

    from django.utils import timezone

    values = params.getlist("due")
    if not values:
        return qs
    today = timezone.localdate()
    open_q = ~Q(status__in=[Task.STATUS_DONE, Task.STATUS_CANCELLED])
    q = Q()
    for v in values:
        if v == "overdue":
            q |= Q(due_date__lte=today) & open_q
        elif v == "soon":
            q |= Q(due_date__gt=today, due_date__lte=today + timedelta(days=3)) & open_q
        elif v == "none":
            q |= Q(due_date__isnull=True)
    return qs.filter(q) if q else qs


def _filter_meta(qs, params):
    """Presence shortcuts for the dashboard hygiene cards.

    * ``desc=none`` — tasks with an empty description.
    """
    if params.get("desc") == "none":
        qs = qs.filter(description="")
    return qs


#: Filters only the AI search writes (ADR 0047). No chip offers them —
#: they answer questions people ask in words but would never click
#: together — so the AI banner names them, and its ✕ (or the dock's Clear)
#: drops them with the rest. ``ai`` / ``ai_note`` ride along so the banner
#: survives a dock change.
AI_ONLY_PARAMS = [
    "reporter",
    "epic",
    "missing",
    "has",
    "commented_by",
    "comments_min",
    "touched_by",
    "agent",
    "touched_after",
]
AI_CARRIED_PARAMS = [
    *AI_ONLY_PARAMS,
    "ai",
    "ai_note",
]

#: ``missing=<token>`` → the lookup that finds rows without that value.
AI_MISSING = {
    "size": Q(size__isnull=True),
    "assignee": Q(assignee__isnull=True),
    "due": Q(due_date__isnull=True),
    "description": Q(description=""),
    "labels": Q(labels__isnull=True),
    "epic": Q(epic__isnull=True),
    "milestone": Q(milestone__isnull=True),
    "priority": Q(priority=Task.NO_PRIORITY),
}
AI_HAS = [
    "subtasks",
    "parent",
    "blockers",
    "blocking",
    "comments",
]


def _ai_user_ids(values, request_user) -> list[int]:
    """Turn ``me`` / numeric tokens into user ids, dropping the rest."""
    ids = []
    for value in values:
        if value == "me" and request_user is not None and request_user.is_authenticated:
            ids.append(request_user.pk)
        elif str(value).isdigit():
            ids.append(int(value))
    return ids


def _open_tasks():
    """Return the tasks that still block anything: not done, cancelled or archived."""
    return Task.objects.filter(archived_at__isnull=True).exclude(
        status__in=[
            Task.STATUS_DONE,
            Task.STATUS_CANCELLED,
        ],
    )


def _filter_ai_only(qs, params, request_user):
    """Apply the filters only the AI search writes (see :data:`AI_ONLY_PARAMS`).

    Every value is validated here as well, so a hand-edited URL narrows
    the list or is ignored, never errors. Activity-based filters
    (``touched_by``, ``agent``) read the activity log by subquery and
    honour ``touched_after``; ``touched_by`` also counts comments the
    person wrote.

    Args:
        qs: The Task queryset.
        params: ``request.GET``-like mapping.
        request_user: For ``me``.

    Returns:
        The narrowed queryset.
    """
    reporters = _ai_user_ids(params.getlist("reporter"), request_user)
    if reporters:
        qs = qs.filter(reporter_id__in=reporters)
    epics = _safe_int_list(params.getlist("epic"))
    if epics:
        qs = qs.filter(epic_id__in=epics)
    for token in params.getlist("missing"):
        if token in AI_MISSING:
            qs = qs.filter(AI_MISSING[token])
    has = set(params.getlist("has"))
    if "subtasks" in has:
        qs = qs.filter(Exists(Task.objects.filter(parent=OuterRef("pk"))))
    if "parent" in has:
        qs = qs.filter(parent__isnull=False)
    if "blockers" in has:
        qs = qs.filter(Exists(_open_tasks().filter(blocks=OuterRef("pk"))))
    if "blocking" in has:
        qs = qs.filter(
            Exists(_open_tasks().filter(blocked_by=OuterRef("pk"))),
            status__in=[s for s in Task.STATUS_VALUES if s not in (Task.STATUS_DONE, Task.STATUS_CANCELLED)],
        )
    if "comments" in has:
        qs = qs.filter(Exists(Comment.objects.filter(task=OuterRef("pk"))))
    commenters = _ai_user_ids(params.getlist("commented_by"), request_user)
    if commenters:
        qs = qs.filter(Exists(Comment.objects.filter(task=OuterRef("pk"), author_id__in=commenters)))
    raw_min = (params.get("comments_min") or "").strip()
    if raw_min.isdigit() and 1 <= int(raw_min) <= 500:
        busy = (
            Comment.objects.filter(task__isnull=False)
            .values("task")
            .annotate(n=Count("pk"))
            .filter(n__gte=int(raw_min))
            .values("task")
        )
        qs = qs.filter(pk__in=busy)
    since = _parse_date(params.get("touched_after"))
    events = ActivityLog.objects.filter(target_type=ActivityLog.TARGET_TASK)
    if since:
        events = events.filter(created_at__date__gte=since)
    touchers = _ai_user_ids(params.getlist("touched_by"), request_user)
    if touchers:
        comments = Comment.objects.filter(task=OuterRef("pk"), author_id__in=touchers)
        if since:
            comments = comments.filter(created_at__date__gte=since)
        qs = qs.filter(
            Exists(events.filter(target_id=OuterRef("pk"), actor_id__in=touchers)) | Exists(comments),
        )
    if params.get("agent") == "1":
        qs = qs.filter(Exists(events.filter(target_id=OuterRef("pk"), via=ActivityLog.VIA_MCP)))
    return qs


def describe_ai_only_filters(params, *, request_user, workspace) -> list[str]:
    """Name the AI-only filters in force, for the AI search banner.

    They have no chip, so without this the list would be narrowed by
    something the person cannot see.

    Args:
        params: ``request.GET``-like mapping.
        request_user: For ``me``.
        workspace: The active workspace; names come only from it.

    Returns:
        Short, translated phrases, one per active filter.
    """
    from django.utils.translation import gettext as _

    if not any(params.getlist(key) for key in AI_ONLY_PARAMS):
        return []
    User = get_user_model()
    wanted = set()
    for key in ("reporter", "commented_by", "touched_by"):
        wanted.update(_ai_user_ids(params.getlist(key), request_user))
    names = {
        u.pk: u.display_name for u in User.objects.filter(pk__in=wanted, workspace_memberships__workspace=workspace)
    }

    def who(key):
        """Return the comma-joined names for one people filter."""
        return ", ".join(names[i] for i in _ai_user_ids(params.getlist(key), request_user) if i in names)

    out = []
    if who("reporter"):
        out.append(_("created by %(who)s") % {"who": who("reporter")})
    epic_ids = _safe_int_list(params.getlist("epic"))
    if epic_ids:
        epics = Task.objects.filter(pk__in=epic_ids, project__workspace=workspace).select_related("project")
        out.append(_("epic %(names)s") % {"names": ", ".join(e.slug for e in epics)})
    missing_names = {
        "size": _("no size"),
        "assignee": _("no assignee"),
        "due": _("no due date"),
        "description": _("no description"),
        "labels": _("no labels"),
        "epic": _("no epic"),
        "milestone": _("no milestone"),
        "priority": _("no priority"),
    }
    out += [str(missing_names[m]) for m in params.getlist("missing") if m in missing_names]
    has_names = {
        "subtasks": _("has subtasks"),
        "parent": _("is a subtask"),
        "blockers": _("waits on an open task"),
        "blocking": _("an open task waits on it"),
        "comments": _("has comments"),
    }
    out += [str(has_names[h]) for h in params.getlist("has") if h in has_names]
    if who("commented_by"):
        out.append(_("commented by %(who)s") % {"who": who("commented_by")})
    raw_min = (params.get("comments_min") or "").strip()
    if raw_min.isdigit():
        out.append(_("%(n)s+ comments") % {"n": raw_min})
    since = _parse_date(params.get("touched_after"))
    since_text = (" " + _("since %(date)s") % {"date": date_format(since, "M j")}) if since else ""
    if who("touched_by"):
        out.append(_("changed by %(who)s") % {"who": who("touched_by")} + since_text)
    if params.get("agent") == "1":
        out.append(_("changed by an AI agent") + since_text)
    return out


def _parse_date(raw):
    """Parse a ``YYYY-MM-DD`` string into a date, or ``None`` if invalid."""
    from datetime import date

    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


# Public ``date_field`` token → the Task column it filters. ``due`` is a
# DateField; the rest are DateTimeFields compared by calendar day.
DATE_FILTER_COLUMNS = {
    "created": "created_at",
    "updated": "updated_at",
    "completed": "completed_at",
    "start": "start_date",
    "end": "end_date",
    "due": "due_date",
}
# Columns that are plain DateFields (compared as-is); the rest are
# DateTimeFields compared by calendar day via a ``__date`` lookup.
_DATE_ONLY_COLUMNS = {
    "start_date",
    "end_date",
    "due_date",
}
DATE_FILTER_DEFAULT = "completed"


def _filter_date_range(qs, params):
    """Apply the ``date_after`` / ``date_before`` range on a chosen field.

    ``date_field`` selects which Task date the range applies to — one of
    ``created`` / ``updated`` / ``completed`` / ``due`` (default
    ``created``). Both bounds are inclusive and independent. Rows whose
    chosen date is null (e.g. ``completed`` on an unfinished task, or
    ``due`` with no deadline) drop out whenever a bound is set.
    """
    column = DATE_FILTER_COLUMNS.get((params.get("date_field") or DATE_FILTER_DEFAULT).strip())
    if column is None:
        return qs
    after = _parse_date(params.get("date_after"))
    before = _parse_date(params.get("date_before"))
    if not (after or before):
        return qs
    prefix = column if column in _DATE_ONLY_COLUMNS else f"{column}__date"
    if after:
        qs = qs.filter(**{f"{prefix}__gte": after})
    if before:
        qs = qs.filter(**{f"{prefix}__lte": before})
    return qs


def _filter_search(qs, params):
    """Apply ``?q=`` full-text search over title + description."""
    q = (params.get("q") or "").strip()
    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(description__icontains=q))
    return qs


def _safe_int_list(raw_values):
    """Parse a list of querystring values into ints, dropping non-numeric entries."""
    out = []
    for v in raw_values:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            pass
    return out


# Smart ordering rank for status: logical workflow order rather than
# alphabetical. ``default=99`` keeps any future / unknown status code
# from accidentally surfacing above meaningful ones.
_STATUS_ORDER = Case(
    When(status=Task.STATUS_PLANNED, then=Value(0)),
    When(status=Task.STATUS_READY, then=Value(1)),
    When(status=Task.STATUS_TODO, then=Value(2)),
    When(status=Task.STATUS_IN_PROGRESS, then=Value(3)),
    When(status=Task.STATUS_IN_REVIEW, then=Value(4)),
    When(status=Task.STATUS_DONE, then=Value(5)),
    When(status=Task.STATUS_CANCELLED, then=Value(6)),
    default=Value(99),
    output_field=IntegerField(),
)
# Priority needs a two-stage rank: the int values 1-4 already form the
# correct urgent → low sequence, but the special ``NO_PRIORITY=0`` value
# must sink to the bottom regardless of direction (it's "absence" of
# priority, not a low priority). Sort by the "is no-priority" flag
# first (ascending — real values first, no-prio last), then by the
# raw ``priority`` field in the user-chosen direction.
_PRIORITY_NOPRIO_LAST = Case(
    When(priority=Task.NO_PRIORITY, then=Value(1)),
    default=Value(0),
    output_field=IntegerField(),
)

# Columns the table header may sort by. ``"id"`` uses ``number`` so the
# sequential per-project counter sorts numerically (slug prefixes never
# differ within a single project, and across-project numeric ordering
# is still meaningful — newer tasks have higher numbers).
SORTABLE_COLUMNS = (
    "id",
    "title",
    "status",
    "priority",
    "size",
    "assignee",
    "project",
    "epic",
    "milestone",
    "due",
    "updated",
)


def apply_task_ordering(qs, params, *, default_ordering=("-updated_at",)):
    """Apply a smart ``?order=`` clause to a Task queryset.

    For enum columns (``status``, ``priority``) the order is logical
    (planned → done; urgent → low) rather than alphabetical. For
    ``title`` we lowercase to ignore case. ``assignee`` sorts by name
    with unassigned rows sinking to the bottom in both directions
    (same for nullable ``size`` and ``due_date``). ``milestone`` sorts by
    its target date rather than its name — it is a date, and the column
    is read as "what is committed first".

    Args:
        qs: Base Task queryset.
        params: ``request.GET``-like mapping.
        default_ordering: Tuple of order_by terms used when ``order``
            is absent or invalid.

    Returns:
        The queryset with ``.order_by(...)`` applied.
    """
    raw = (params.get("order") or "").strip()
    direction = "desc" if raw.startswith("-") else "asc"
    key = raw.lstrip("-")
    if key not in SORTABLE_COLUMNS:
        return qs.order_by(*default_ordering)

    def directed(expr):
        return expr.desc() if direction == "desc" else expr.asc()

    def directed_nulls_last(field_name):
        f = F(field_name)
        return f.desc(nulls_last=True) if direction == "desc" else f.asc(nulls_last=True)

    if key == "id":
        # Group by project first so cross-project lists (All Tasks)
        # keep ``AUD-1, AUD-2 … AUD-205, MYP-1, MYP-2 …`` instead of
        # interleaving identical numbers from different projects.
        # Within a single project the secondary key is the only thing
        # that matters.
        clauses = [directed(F("project__slug_prefix")), directed(F("number"))]
    elif key == "title":
        clauses = [directed(Lower("title"))]
    elif key == "status":
        clauses = [directed(_STATUS_ORDER), "-priority", "-updated_at"]
    elif key == "priority":
        clauses = [_PRIORITY_NOPRIO_LAST.asc(), directed(F("priority")), "-updated_at"]
    elif key == "size":
        clauses = [directed_nulls_last("size"), "-updated_at"]
    elif key == "assignee":
        # Compound name sort: surname-style alphabetical, unassigned last.
        if direction == "desc":
            clauses = [
                F("assignee__first_name").desc(nulls_last=True),
                F("assignee__last_name").desc(nulls_last=True),
                F("assignee__username").desc(nulls_last=True),
            ]
        else:
            clauses = [
                F("assignee__first_name").asc(nulls_last=True),
                F("assignee__last_name").asc(nulls_last=True),
                F("assignee__username").asc(nulls_last=True),
            ]
    elif key == "project":
        clauses = [directed(Lower("project__name"))]
    elif key == "epic":
        # By name, the way the column reads; rows with no epic sink.
        clauses = [
            F("epic__title").desc(nulls_last=True) if direction == "desc" else F("epic__title").asc(nulls_last=True)
        ]
    elif key == "milestone":
        # By the DATE, not the name: a milestone is a date, and a column
        # of commitments sorted alphabetically answers nothing. Rows with
        # no milestone sink either way.
        clauses = [directed_nulls_last("milestone__target_date"), "-priority"]
    elif key == "due":
        clauses = [directed_nulls_last("due_date"), "-priority"]
    else:  # "updated"
        clauses = [directed(F("updated_at"))]

    return qs.order_by(*clauses)


def filter_sidebar_context(
    request,
    *,
    available_projects=None,
    available_labels=None,
    available_assignees=None,
    hide_assignee=False,
    hide_project=False,
    hide_status=False,
    hide_priority=False,
    hide_size=False,
    hide_cycle=False,
    hide_date=False,
    hide_my_projects_toggle=False,
    show_backlog_toggle=False,
    backlog_tab_aware=True,
    project_facets=False,
    assignee_facets=False,
    facet_base_qs=None,
    facet_url=None,
    preserved_params=None,
    extra_preserved=None,
    effective_params=None,
    form_url=None,
    htmx_target=None,
):
    """Build the context dict the ``_filters_sidebar.html`` partial expects.

    Workspace is NOT a filter axis — it's the global active-workspace scope
    (see :func:`apps.web.nav.resolve_active_workspace`); the project / label
    / assignee options below are all scoped to that active workspace.

    Args:
        request: The active ``HttpRequest``.
        available_projects / labels: Optional querysets / lists. If
            ``None``, computed (scoped to the active workspace).
        hide_assignee / hide_project / hide_status / hide_priority /
        hide_size / hide_cycle / hide_date:
            Sections the dock should not render — either because the page
            already groups by that axis (status on kanban), or because the
            rows it filters have no such field. The Epics tab is the
            second case: an epic derives its status from its tasks and has
            no size, cycle or deadline of its own, so offering those would
            be a filter that lies.
        backlog_tab_aware: Whether the page has a Backlog view-mode tab.
            When ``True`` (All Tasks, project detail) the "Show backlog"
            toggle hides itself while that tab is active, since it would
            be redundant. Pages without view-mode tabs (My Work) pass
            ``False`` so the toggle always renders, immune to a stale
            ``acta_view_mode=backlog`` cookie.
        preserved_params: Names of querystring params to round-trip on
            filter submit by reading their current values from
            ``request.GET``.
        extra_preserved: Mapping of name → resolved value to inject
            into the hidden inputs unconditionally. Useful when the
            value comes from a cookie / view default rather than from
            the current URL — e.g. ``view=table`` must travel with
            every filter submit even when the URL doesn't yet carry it.
        facet_base_qs: Task queryset the project facet counts are
            computed from. Defaults to every task in the active
            workspace; pages with a narrower scope (e.g. My Work, which
            only counts the user's own tasks) inject their base here so
            the per-project counts match what the page actually lists.
        facet_url: URL the client polls for live facet refreshes
            (``data-facet-url``). Defaults to the All Tasks endpoint;
            scoped pages pass their own so counts stay in scope.
        form_url: Action URL for the filter form. Defaults to the
            current path.
        htmx_target: CSS selector for the HTMX swap target.

    Returns:
        Dict that should be merged into the view's context.
    """
    user = request.user
    # ``effective_params`` lets the caller fold in values resolved
    # from cookies (e.g. show_archived) so the sidebar's selected /
    # toggle state reflects them. Falls back to ``request.GET`` when
    # the caller doesn't provide a merged view.
    params = effective_params if effective_params is not None else request.GET
    active = resolve_active_workspace(request)

    if available_projects is None:
        available_projects = available_projects_for(active)
    # Grouped shape feeds the sidebar template; the flat list keeps the same
    # row ordering by flattening the buckets so callers that override
    # ``available_labels`` (project detail) and callers that read the flat
    # list (exports, tests) agree with the picker order. Single pair of
    # queries — flatten in Python instead of re-querying.
    available_label_groups = grouped_labels(active) if active else []
    if available_labels is None:
        available_labels = [label for entry in available_label_groups for label in entry["labels"]]
    if available_assignees is None:
        available_assignees = available_assignees_for(request, active)

    # Cycle filter options — active + upcoming cycles of the active
    # workspace, materialized on demand. Empty list when cadence is off,
    # which the sidebar reads as "hide the Cycle section".
    available_cycles = []
    if active and active.cycle_config()["enabled"]:
        from apps.cycles.models import Cycle
        from apps.cycles.services import ensure_cycles

        ensure_cycles(active)
        available_cycles = list(
            active.cycles.exclude(status=Cycle.COMPLETED).order_by("status", "start_date"),
        )

    selected_statuses = set(params.getlist("status"))
    selected_priorities = {int(p) for p in params.getlist("priority") if p.isdigit()}
    selected_sizes = {int(s) for s in params.getlist("size") if s.isdigit()}
    # Open milestones of the active workspace. Closed ones are left out
    # for the same reason the rail's picker leaves them out: committing
    # to a date someone has already closed is almost always a mistake.
    available_milestones = []
    if active:
        from apps.milestones.models import Milestone

        available_milestones = list(
            Milestone.objects.filter(workspace=active, closed_at__isnull=True).order_by("target_date", "id")[:50],
        )

    selected_cycles = set(params.getlist("cycle"))
    selected_milestones = set(params.getlist("milestone"))
    selected_projects = {int(p) for p in params.getlist("project") if p.isdigit()}
    selected_labels = {int(i) for i in params.getlist("label") if i.isdigit()}
    selected_assignees = normalise_assignee_tokens(params.getlist("assignee"), request.user)
    show_archived = "1" in params.getlist("show_archived")
    show_backlog = "1" in params.getlist("show_backlog")
    # ``show_my_projects`` is OFF by default for the sidebar toggle — a
    # missing param reads as "off" so the user sees every workspace
    # task on a fresh visit and opts into narrowing.
    show_my_projects = "1" in params.getlist("show_my_projects")
    # The Show-my-projects toggle itself only renders on multi-project
    # pages (All Tasks, My Work). Project detail passes
    # ``hide_my_projects_toggle=True`` so the sidebar doesn't surface a
    # control with nothing to filter.
    show_my_projects_toggle = not hide_my_projects_toggle

    # Excluded sets: right-click on a chip toggles a value into one of
    # these. Renders with a red strikethrough state; backend
    # ``apply_task_filters`` translates them into ``.exclude(...)``.
    excluded_statuses = set(params.getlist("xstatus"))
    excluded_priorities = {int(p) for p in params.getlist("xpriority") if p.isdigit()}
    excluded_sizes = {int(s) for s in params.getlist("xsize") if s.isdigit()}
    excluded_projects = {int(p) for p in params.getlist("xproject") if p.isdigit()}
    excluded_labels = {int(i) for i in params.getlist("xlabel") if i.isdigit()}
    excluded_assignees = normalise_assignee_tokens(params.getlist("xassignee"), request.user)

    q = params.get("q", "")
    date_field = (params.get("date_field") or DATE_FILTER_DEFAULT).strip()
    if date_field not in DATE_FILTER_COLUMNS:
        date_field = DATE_FILTER_DEFAULT
    date_after = params.get("date_after", "")
    date_before = params.get("date_before", "")
    active_cycle = next((c for c in available_cycles if c.status == "active"), None)

    active_filter_count = (
        (1 if q else 0)
        + (1 if (date_after or date_before) else 0)
        + len(selected_assignees)
        + len(selected_statuses)
        + len(selected_priorities)
        + len(selected_sizes)
        + len(selected_cycles)
        + len(selected_projects)
        + len(selected_labels)
        + len(excluded_assignees)
        + len(excluded_statuses)
        + len(excluded_priorities)
        + len(excluded_sizes)
        + len(excluded_projects)
        + len(excluded_labels)
        + (1 if show_archived else 0)
    )

    preserved_pairs = []
    consumed_keys = set()
    for key in AI_CARRIED_PARAMS:
        for value in params.getlist(key):
            preserved_pairs.append((key, value))
        consumed_keys.add(key)
    for key, value in (extra_preserved or {}).items():
        if value in (None, ""):
            continue
        preserved_pairs.append((key, value))
        consumed_keys.add(key)
    for key in preserved_params or ():
        if key in consumed_keys:
            continue
        for value in params.getlist(key):
            preserved_pairs.append((key, value))

    # Project facet: stamp each project chip with how many tasks it holds
    # under the current filters (ignoring the project axis itself) and drop
    # the chips that would be 0 — keeping only projects worth filtering by,
    # plus any already selected/excluded. One extra GROUP BY query, gated
    # behind ``project_facets``. The live endpoint re-renders the same rows
    # partial on filter change (``web:filter_project_facets``).
    if project_facets and active is not None:
        counts = project_facet_counts(
            facet_base_qs if facet_base_qs is not None else Task.objects.work().filter(project__workspace=active),
            params,
            request_user=user,
        )
        available_projects = visible_project_facets(
            available_projects,
            counts,
            selected_ids=selected_projects,
            excluded_ids=excluded_projects,
        )

    # Assignee facet: same idea for the avatar strip — a count badge per
    # member (own axis excluded) with zero-count members dropped. "You" and
    # "Unassigned" are always shown, so their counts ride separate context
    # vars. Gated behind ``assignee_facets``.
    assignee_facet_me = None
    assignee_facet_unassigned = None
    if assignee_facets and active is not None:
        a_counts = assignee_facet_counts(
            Task.objects.work().filter(project__workspace=active),
            params,
            request_user=user,
        )
        assignee_facet_me = a_counts.get(user.id, 0)
        assignee_facet_unassigned = a_counts.get(None, 0)
        available_assignees = visible_assignee_facets(
            available_assignees,
            a_counts,
            selected_ids=selected_assignees,
            excluded_ids=excluded_assignees,
        )

    # A workspace that has never planned a date is offered no Milestone
    # column, the same rule the grouping axis uses — having a milestone is
    # the switch, so there is nothing to configure.
    milestones_enabled = workspace_plans_dates(active)

    context = {
        "filter_form_url": form_url or request.path,
        "filter_htmx_target": htmx_target or "#task-list-wrapper",
        "filter_preserved_pairs": preserved_pairs,
        "filter_ai_params": AI_CARRIED_PARAMS,
        "filter_hide_assignee": hide_assignee,
        "filter_hide_project": hide_project,
        "filter_hide_status": hide_status,
        "filter_hide_priority": hide_priority,
        "filter_hide_size": hide_size,
        "filter_hide_cycle": hide_cycle,
        "filter_hide_date": hide_date,
        "project_facets": project_facets,
        "assignee_facets": assignee_facets,
        "assignee_facet_me": assignee_facet_me,
        "assignee_facet_unassigned": assignee_facet_unassigned,
        "facets_enabled": project_facets or assignee_facets,
        "filter_facet_url": facet_url or reverse("web:filter_facets"),
        "selected_statuses": selected_statuses,
        "selected_priorities": selected_priorities,
        "selected_sizes": selected_sizes,
        "selected_cycles": selected_cycles,
        "selected_milestones": selected_milestones,
        "available_cycles": available_cycles,
        "available_milestones": available_milestones,
        "selected_projects": selected_projects,
        "selected_labels": selected_labels,
        "selected_assignees": selected_assignees,
        "excluded_statuses": excluded_statuses,
        "excluded_priorities": excluded_priorities,
        "excluded_sizes": excluded_sizes,
        "excluded_projects": excluded_projects,
        "excluded_labels": excluded_labels,
        "excluded_assignees": excluded_assignees,
        "show_archived": show_archived,
        "show_backlog": show_backlog,
        "show_backlog_toggle": show_backlog_toggle,
        # The Epic column entry in the Display menu, and whether to offer
        # it at all — a workspace with epics off gets neither.
        "epics_enabled": bool(active and active.epics_enabled),
        "show_epic": bool(active and active.epics_enabled) and resolve_show_epic(request) == "1",
        "milestones_enabled": milestones_enabled,
        # The Plan tree's own columns. Resolved here rather than handed in
        # by the view, because the dock's payload is assembled in this
        # function and a view that adds them afterwards is a menu of
        # unticked boxes.
        "plan_columns": resolve_plan_columns(request),
        "plan_column_labels": PLAN_COLUMNS,
        "show_milestone": milestones_enabled and resolve_show_milestone(request) == "1",
        # Only pages that actually expose a Backlog view-mode tab (All Tasks,
        # project detail) should let the ``acta_view_mode`` cookie hide the
        # "Show backlog" toggle when that tab is active — the toggle is
        # redundant there. Pages without view-mode tabs (My Work) must render
        # the toggle unconditionally; otherwise a stale ``acta_view_mode=backlog``
        # cookie leaking in from All Tasks would silently hide it forever.
        "backlog_tab_aware": backlog_tab_aware,
        "show_my_projects": show_my_projects,
        "show_my_projects_toggle": show_my_projects_toggle,
        # CSV of project ids the user is member / lead of in the active
        # workspace. Stamped on the filter form's ``data-my-project-ids``
        # attribute so the client-side rowMatches (acta.js) can hide rows
        # whose ``data-project-id`` isn't in the set when the toggle is on.
        "my_project_ids_csv": (
            ",".join(str(pk) for pk in sorted(user_project_ids(request.user, resolve_active_workspace(request))))
            if show_my_projects_toggle
            else ""
        ),
        "q": q,
        "date_field": date_field,
        "date_after": date_after,
        "date_before": date_before,
        "active_cycle_start": active_cycle.start_date.isoformat() if active_cycle else "",
        "active_cycle_end": active_cycle.end_date.isoformat() if active_cycle else "",
        "available_projects": available_projects,
        "available_labels": available_labels,
        "available_label_groups": available_label_groups,
        "available_assignees": available_assignees,
        "active_filter_count": active_filter_count,
        "status_labels": Task.STATUS_LABELS,
        "priority_labels": dict(Task.PRIORITY_CHOICES),
        "size_values": Task.SIZE_VALUES,
        "today": timezone.localdate(),
    }
    # The floating dock renders from this; it writes back into the same
    # hidden inputs, so everything that reads the form is untouched.
    context["filter_dock"] = build_filter_dock_data(context)
    return context


#: Colour per status key for the filter dock's dots. The CSS classes in
#: ``status_dot_classes`` cannot travel through JSON, and the dock paints
#: its dots from data rather than from markup.
_DOCK_STATUS_COLORS = {
    "planned": "#71717a",
    "ready": "#06b6d4",
    "to-do": "#3b82f6",
    "in-progress": "#8b5cf6",
    "in-review": "#f59e0b",
    "done": "#10b981",
    "cancelled": "#52525b",
}

#: Colour per priority value, matching the row partials' text palette.
_DOCK_PRIORITY_COLORS = {
    1: "#f43f5e",
    2: "#f97316",
    3: "#f59e0b",
    4: "#0ea5e9",
    0: "#71717a",
}

#: Date presets, in the shape the dock's chips speak. Each one resolves to
#: the ``date_field`` / ``date_after`` / ``date_before`` triple the server
#: already understands, so the query string and every reader of it stay
#: exactly as they were. ``days`` is counted back from today except where
#: ``ahead`` says forward.
DOCK_DATE_PRESETS = [
    {"v": "overdue", "n": "Overdue", "field": "due", "days": None},
    {"v": "due-week", "n": "Due this week", "field": "due", "days": 7, "ahead": True},
    {"v": "due-14", "n": "Due in 14 days", "field": "due", "days": 14, "ahead": True},
    {"v": "updated-7", "n": "Updated last 7 days", "field": "updated", "days": 7},
    {"v": "created-7", "n": "Created last 7 days", "field": "created", "days": 7},
    {"v": "completed-30", "n": "Completed last 30 days", "field": "completed", "days": 30},
]


DOCK_DATE_FIELD_NAMES = {
    "created": "Created",
    "updated": "Updated",
    "completed": "Completed",
    "due": "Due",
}


def _preset_matches(preset, after, before, today) -> bool:
    """Tell whether a stored date range is exactly what ``preset`` writes.

    The dock writes presets with the browser's date, which can sit a day
    off the server's, so each bound is allowed one day of slack.

    Args:
        preset: One :data:`DOCK_DATE_PRESETS` entry.
        after: The parsed ``date_after`` or ``None``.
        before: The parsed ``date_before`` or ``None``.
        today: The server's local date.

    Returns:
        ``True`` when the range is the preset's own.
    """

    def near(value, expected) -> bool:
        """Return whether ``value`` is ``expected`` give or take a day."""
        return value is not None and abs((value - expected).days) <= 1

    days = preset["days"]
    if days is None:
        return after is None and near(before, today)
    if preset.get("ahead"):
        return near(after, today) and near(before, today + timedelta(days=days))
    return before is None and near(after, today - timedelta(days=days))


def dock_date_options(ctx) -> list[dict]:
    """Return the dock's date options with the active range marked.

    A range that is one of the presets ticks that preset. Any other range
    (an AI search's "not updated since", a link from project stats) gets
    an option of its own that says what it really is, instead of being
    passed off as the preset on the same field.

    Args:
        ctx: The dict :func:`build_filter_context` returned.

    Returns:
        The preset options, plus a ``custom`` one when the range is not a
        preset.
    """
    options = [{**preset, "in": False, "ex": False} for preset in DOCK_DATE_PRESETS]
    field = ctx.get("date_field") or ""
    after = _parse_date(ctx.get("date_after"))
    before = _parse_date(ctx.get("date_before"))
    if field not in DOCK_DATE_FIELD_NAMES or not (after or before):
        return options
    today = timezone.localdate()
    for option in options:
        if option["field"] == field and _preset_matches(option, after, before, today):
            option["in"] = True
            return options
    name = DOCK_DATE_FIELD_NAMES[field]
    if after and before:
        label = f"{name} {date_format(after, 'M j')} – {date_format(before, 'M j')}"
    elif after:
        label = f"{name} since {date_format(after, 'M j')}"
    else:
        label = f"{name} until {date_format(before, 'M j')}"
    options.append(
        {
            "v": "custom",
            "n": label,
            "field": field,
            "days": None,
            "custom": True,
            "in": True,
            "ex": False,
        },
    )
    return options


def build_filter_dock_data(ctx, *, request=None):
    """Shape the filter context into what the floating dock renders from.

    The dock is a presentation layer: it draws chips and popovers from
    this payload and writes the user's choices back into the same hidden
    ``#filter-form`` inputs the old sidebar used, so the query string,
    the client-side row matcher, the graph and the facet endpoint all
    keep reading exactly what they read before.

    Args:
        ctx: The dict :func:`build_filter_context` returned.
        request: Unused today; kept so callers can pass it without
            churn when a future field needs the request.

    Returns:
        A JSON-ready dict of ``fields`` (each with its options and the
        values currently included / excluded) plus the free-text query
        and the three scope toggles.
    """
    fields = []

    def field(key, name, icon, hotkey, options, *, exclude=True, single=False):
        """Append one filter axis, skipping it when it has no options."""
        if not options:
            return
        fields.append(
            {
                "key": key,
                "name": str(name),
                "icon": icon,
                "hotkey": hotkey,
                "exclude": exclude,
                "single": single,
                "options": options,
            },
        )

    if not ctx.get("filter_hide_status"):
        field(
            "status",
            "Status",
            "circle-dot",
            "s",
            [
                {
                    "v": key,
                    "n": str(label),
                    "c": _DOCK_STATUS_COLORS.get(key, "#71717a"),
                    "in": key in ctx["selected_statuses"],
                    "ex": key in ctx["excluded_statuses"],
                    "backlog": key in ("planned", "ready"),
                }
                for key, label in ctx["status_labels"].items()
            ],
        )

    if not ctx.get("filter_hide_priority"):
        field(
            "priority",
            "Priority",
            "flag",
            "p",
            [
                {
                    "v": str(value),
                    "n": str(label),
                    "c": _DOCK_PRIORITY_COLORS.get(value, "#71717a"),
                    "square": True,
                    "in": value in ctx["selected_priorities"],
                    "ex": value in ctx["excluded_priorities"],
                }
                for value, label in ctx["priority_labels"].items()
            ],
        )

    field(
        "label",
        "Label",
        "tags",
        "l",
        [
            {
                "v": str(label.id),
                "n": label.name,
                "c": label.color,
                "group": entry["group"].name if entry["group"] else "",
                "in": label.id in ctx["selected_labels"],
                "ex": label.id in ctx["excluded_labels"],
            }
            for entry in ctx.get("available_label_groups") or []
            for label in entry["labels"]
        ],
    )

    if not ctx.get("filter_hide_project"):
        field(
            "project",
            "Project",
            "folders",
            "j",
            [
                {
                    "v": str(project.id),
                    "n": project.name,
                    # Stamped by ``visible_project_facets`` when the page
                    # runs facets; absent otherwise, and the row just has
                    # no count beside it.
                    "k": getattr(project, "facet_count", None),
                    "in": project.id in ctx["selected_projects"],
                    "ex": project.id in ctx["excluded_projects"],
                }
                for project in ctx.get("available_projects") or []
            ],
        )

    cycles = [] if ctx.get("filter_hide_cycle") else (ctx.get("available_cycles") or [])
    if cycles:
        options = [{"v": "active", "n": "Active cycle", "in": "active" in ctx["selected_cycles"], "ex": False}]
        options += [
            {
                "v": str(cycle.id),
                "n": str(cycle),
                "in": str(cycle.id) in ctx["selected_cycles"],
                "ex": False,
            }
            for cycle in cycles
        ]
        options.append({"v": "backlog", "n": "Backlog", "in": "backlog" in ctx["selected_cycles"], "ex": False})
        field("cycle", "Cycle", "iteration-cw", "c", options, exclude=False)

    milestones = ctx.get("available_milestones") or []
    if milestones:
        options = [
            {
                "v": str(milestone.id),
                "n": f"{milestone.name} · {milestone.target_date:%b %-d}",
                "in": str(milestone.id) in ctx["selected_milestones"],
                "ex": False,
            }
            for milestone in milestones
        ]
        options.append(
            {
                "v": "none",
                "n": "No milestone",
                "in": "none" in ctx["selected_milestones"],
                "ex": False,
            },
        )
        field("milestone", "Milestone", "milestone", "h", options, exclude=False)

    if not ctx.get("filter_hide_size"):
        field(
            "size",
            "Size",
            "gauge",
            "z",
            [
                {
                    "v": str(value),
                    "n": str(value),
                    "in": value in ctx["selected_sizes"],
                    "ex": value in ctx["excluded_sizes"],
                }
                for value in ctx.get("size_values") or []
            ],
        )

    # The date axis is the one the design simplified: six fields with a
    # from / to pair each became a handful of presets. They still write
    # the old triple, so nothing downstream had to learn a new shape.
    if not ctx.get("filter_hide_date"):
        field(
            "date",
            "Date",
            "calendar",
            "d",
            dock_date_options(ctx),
            exclude=False,
            single=True,
        )

    return {
        "fields": fields,
        "q": ctx.get("q") or "",
        "date": {
            "field": ctx.get("date_field") or "",
            "after": ctx.get("date_after") or "",
            "before": ctx.get("date_before") or "",
        },
        "toggles": {
            "show_backlog": bool(ctx.get("show_backlog")),
            "show_archived": bool(ctx.get("show_archived")),
            "show_my_projects": bool(ctx.get("show_my_projects")),
            "show_epic": bool(ctx.get("show_epic")),
            "epic_toggle": bool(ctx.get("epics_enabled")),
            "show_milestone": bool(ctx.get("show_milestone")),
            "milestone_toggle": bool(ctx.get("milestones_enabled")),
            # The Plan tree's own columns, offered only where a plan is
            # on screen — the menu is per view, and these mean nothing on
            # a board.
            "plan_columns": dict(ctx.get("plan_columns") or {}),
            "backlog_toggle": bool(ctx.get("show_backlog_toggle")),
            "my_projects_toggle": bool(ctx.get("show_my_projects_toggle")),
        },
    }
