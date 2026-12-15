"""Shared helpers for the server-rendered web views.

Task, project and workspace lookups scoped to what the requesting user may
see, plus small request helpers every ``views_*`` module leans on. Nothing
here renders a page on its own.
"""

from django.contrib.auth import get_user_model
from django.db.models import Prefetch
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from apps.labels.models import Label
from apps.projects.models import Project
from apps.tasks.models import Task
from apps.workspaces.models import Workspace, WorkspaceMember

User = get_user_model()

_OPEN_STATUSES = [
    Task.STATUS_PLANNED,
    Task.STATUS_TODO,
    Task.STATUS_IN_PROGRESS,
    Task.STATUS_IN_REVIEW,
]


# My Work foregrounds in-flight work — the "what should I do now" list.
_MY_WORK_ACTIVE_STATUSES = [
    Task.STATUS_TODO,
    Task.STATUS_IN_PROGRESS,
    Task.STATUS_IN_REVIEW,
]


# The not-started backlog (planned / ready). Kept in the My Work queryset
# but hidden in the DOM by default — the client-side ``rowMatches`` (acta.js)
# drops planned/ready rows unless the Show-backlog toggle is on, mirroring
# Project detail (see ``_params_with_all_tasks_cookies``). Excluding them
# from the query instead would leave the toggle with nothing to reveal.
_MY_WORK_BACKLOG_STATUSES = [
    Task.STATUS_PLANNED,
    Task.STATUS_READY,
]


def _is_htmx_partial(request):
    """True when the response should be the *inner* partial.

    HTMX sends ``HX-Request: true`` on every AJAX swap. We narrow that
    down: when ``HX-Boosted: true`` is also set, the request comes from
    an ``hx-boost``-driven anchor (sidebar navigation), and we need the
    **full** template so HTMX can ``hx-select`` the ``#app-content``
    fragment from a shell-aware response. Only un-boosted HTMX requests
    (filter form submit, kanban sort, panel refresh on ``acta:*``
    events) want the inner-only partial.

    History restores also carry ``HX-Request: true`` but set
    ``HX-History-Restore-Request: true``: HTMX is rebuilding the whole
    history element (``<body>``) from a cache miss, so it needs the
    **full** page. Serving the partial there drops the body to just the
    swapped fragment — the page renders as the bare panel with no shell
    (the "timeline goes fullscreen, sidebar disappears on Back" bug).
    """
    if request.headers.get("HX-Request") != "true":
        return False
    if request.headers.get("HX-Boosted") == "true":
        return False
    if request.headers.get("HX-History-Restore-Request") == "true":
        return False
    return True


def _user_task_qs(user):
    """Return the base queryset of tasks the request user can access.

    All web endpoints scoped to a single task funnel through this so the
    membership check and select/prefetch are consistent.

    Only fields needed by the *common* surfaces (table rows, kanban
    cards, list view, inline edits, activity log) are eager-loaded:
    ``project__workspace``, ``assignee``, labels. ``reporter`` and
    ``parent`` are deliberately NOT joined here — they only appear on
    the task-detail page (the rail's "reporter" line and the
    "subtask of …" breadcrumb), which adds its own ``select_related``
    after this base queryset. Skipping them shaves a join on the
    high-traffic table render path.

    Args:
        user: The acting :class:`User`.

    Returns:
        A queryset filtered to the user's workspaces, eager-loading
        project/workspace, assignee, and labels (via prefetch).
    """
    return (
        Task.objects.filter(project__workspace__memberships__user=user).select_related(
            "project__workspace",
            "assignee",
            "cycle",
            # Grouping by epic and the Epic column both read the epic's
            # title off every row; without the join that is one query per
            # task on a thousand-row list. The plan chip reads the
            # milestone's name the same way, so it joins on the same terms.
            # ``epic__project__workspace`` because the cell links to the
            # epic, and the canonical task URL reads the project's slug AND
            # its workspace. The column renders on every row now, so each
            # missing hop was a query per row.
            "epic__project__workspace",
            "milestone",
        )
        # ``Prefetch("labels", queryset=...select_related("group"))`` rather
        # than the bare ``"labels"`` string: the task-detail rail's chip
        # trigger groups labels by ``label.group`` (the ``labels_grouped``
        # filter), so without the join each chip row would re-query the
        # group FK. One JOIN in the labels prefetch query costs nothing on
        # the high-traffic list / kanban surfaces and saves the N+1 for
        # task detail / modal.
        .prefetch_related(
            Prefetch("labels", queryset=Label.objects.select_related("group")),
            "blocks",
            "blocked_by",
        )
    )


def _canonical_redirect(request, canonical_path):
    """Return a 301 to ``canonical_path`` when the request came in legacy.

    Task and project pages can't be redirected by the middleware, because
    their canonical workspace comes from the record itself rather than from
    whoever is looking — resolving that needs the object in hand, which is
    the view's job (ADR 0031).

    Skips the modal fetch and any other HTMX request: those expect a
    partial for a specific target, and a redirect would swap a whole page
    into a cell.

    Args:
        request: The active ``HttpRequest``.
        canonical_path: Where this record actually lives.

    Returns:
        A permanent redirect, or ``None`` when already canonical.
    """
    match = request.resolver_match
    if match is None or match.namespace != "web":
        return None
    if request.headers.get("HX-Request") or request.GET.get("modal") == "1":
        return None
    query = request.META.get("QUERY_STRING")
    return redirect(f"{canonical_path}?{query}" if query else canonical_path, permanent=True)


def _render_disambiguation(request, *, slug, options):
    """Render the "which one did you mean" chooser.

    ``300 Multiple Choices`` rather than ``200``: the request did name a
    resource, there just isn't one answer, and the status keeps caches and
    crawlers from treating the chooser as the page itself.

    Args:
        request: The active ``HttpRequest``.
        slug: What the user typed, for the heading.
        options: Dicts of ``workspace`` / ``project`` / ``title`` / ``url``.

    Returns:
        The rendered chooser response.
    """
    return render(
        request,
        "web/projects/task_disambiguate.html",
        {
            "slug": slug,
            "options": options,
        },
        status=300,
    )


class AmbiguousSlug(Exception):
    """Raised when a slug URL names more than one thing the viewer can see.

    Project prefixes are unique per workspace, so both ``/projects/SER/``
    and ``/projects/SER/2/`` can be ambiguous for someone in two
    workspaces. Carries the candidates so the caller can offer a choice
    instead of picking one.
    """

    def __init__(self, matches):
        self.matches = matches
        super().__init__("Task slug matches more than one workspace.")


def _resolve_task_or_404(qs, user, slug_prefix, number, workspace_slug=None):
    """Resolve one task from a ``<slug_prefix>/<number>`` URL.

    A slug prefix is unique **per workspace**, not globally — the
    ``projects_unique_workspace_slug_prefix`` constraint scopes it that
    way — but the URL carries no workspace. So a user who belongs to two
    workspaces that each have, say, a ``SER`` project matches two rows
    for ``/projects/SER/2/``, and ``get_object_or_404`` turned that into
    ``MultipleObjectsReturned``: a 500 on an ordinary click, hit only by
    people in more than one workspace.

    ``qs`` is already scoped to what the user may see, so a collision in
    a workspace they have no access to never reaches this function —
    only genuinely reachable candidates can be ambiguous.

    Resolution order:

    1. ``workspace_slug`` when given. Links generated inside the app
       carry it (see the ``task_url`` template tag), so ordinary clicks
       resolve straight through, including from cross-workspace boards
       like All Tasks.
    2. A single match — nothing to disambiguate.
    3. Otherwise :class:`AmbiguousSlug`, for the caller to turn into
       a choice. Silently preferring the active workspace would send a
       shared link to the wrong task without a hint that it happened.

    Args:
        qs: Base queryset, already scoped to what the user may see and
            carrying whatever ``select_related`` the caller needs.
        user: Acting :class:`User`.
        slug_prefix: Project slug prefix from the URL.
        number: Task number within the project.
        workspace_slug: Optional workspace hint from the querystring.

    Returns:
        The :class:`Task` instance.

    Raises:
        Http404: If no visible task matches.
        AmbiguousSlug: If several match and no hint narrows them.
    """
    matches = qs.filter(project__slug_prefix=slug_prefix, number=number)
    if workspace_slug:
        hinted = matches.filter(project__workspace__slug=workspace_slug).first()
        if hinted is not None:
            return hinted
        # A stale or wrong hint shouldn't 404 a task the user can see —
        # fall through and treat the request as unhinted.
    candidates = list(matches.select_related("project__workspace")[:5])
    if not candidates:
        raise Http404("No Task matches the given query.")
    if len(candidates) == 1:
        return candidates[0]
    raise AmbiguousSlug(candidates)


def _resolve_task_preferring_active(qs, user, slug_prefix, number, workspace_slug=None):
    """Same lookup, but never raises :class:`AmbiguousSlug`.

    For fragment and action endpoints, which are always fired from an
    already-open task rather than from a link someone pasted: there is no
    page to render a choice into, so a collision falls back to the active
    workspace, then to the lowest id for a stable answer.
    """
    try:
        return _resolve_task_or_404(qs, user, slug_prefix, number, workspace_slug)
    except AmbiguousSlug as exc:
        for task in exc.matches:
            if task.project.workspace_id == user.active_workspace_id:
                return task
        return min(exc.matches, key=lambda t: t.pk)


def _get_user_task_or_404(user, slug_prefix, number):
    """Look up a task by slug+number, 404 when foreign or missing.

    Args:
        user: Acting :class:`User`.
        slug_prefix: Project slug prefix from the URL.
        number: Task number within the project.

    Returns:
        The :class:`Task` instance.
    """
    return _resolve_task_preferring_active(_user_task_qs(user), user, slug_prefix, number)


def _is_workspace_admin(user_id, workspace_id):
    """Return True if the user is an owner/admin of the workspace.

    Args:
        user_id: The acting user's id.
        workspace_id: The workspace to check membership role in.

    Returns:
        True iff the user has the OWNER or ADMIN role in that workspace.
    """
    return WorkspaceMember.objects.filter(
        workspace_id=workspace_id,
        user_id=user_id,
        role__in=[
            WorkspaceMember.OWNER,
            WorkspaceMember.ADMIN,
        ],
    ).exists()


def _get_user_project_or_404(user, slug_prefix):
    """Look up a project by slug_prefix, 404 when foreign / missing.

    Args:
        user: Acting :class:`User`.
        slug_prefix: Project slug prefix from the URL.

    Returns:
        The :class:`Project` instance with ``workspace`` + ``lead``
        pre-fetched.
    """
    return get_object_or_404(
        Project.objects.filter(
            slug_prefix=slug_prefix,
            workspace__memberships__user=user,
        ).select_related("workspace", "lead"),
    )


def _user_accessible_projects(user, workspace=None):
    """Return projects the user can post tasks to, with workspace eager-loaded.

    When ``workspace`` is given, scoped to it — the active-workspace
    boundary (the sidebar switcher): once a workspace is active, project
    pickers and the create-task path must never offer projects from another
    workspace. ``None`` spans all the user's workspaces (used only when
    there's no active workspace to scope to).

    Args:
        user: The acting :class:`User`.
        workspace: Optional :class:`Workspace` to scope to.

    Returns:
        A queryset of :class:`Project` rows ordered by workspace name,
        then project name. Empty workspaces don't surface (no projects).
    """
    qs = Project.objects.filter(workspace__memberships__user=user)
    if workspace is not None:
        qs = qs.filter(workspace=workspace)
    return qs.select_related("workspace").order_by("workspace__name", "name").distinct()


def _get_user_workspace_or_404(user, slug):
    """Return the workspace if ``user`` is a member, otherwise 404.

    Mirrors the per-project / per-task ``_get_user_*_or_404`` helpers.
    Non-members get a flat 404 rather than 403 so the workspace's
    existence is not leaked.

    Args:
        user: The current authenticated :class:`User`.
        slug: URL slug of the workspace.

    Returns:
        The :class:`Workspace` instance.

    Raises:
        Http404: When the workspace does not exist OR the user has no
            membership in it.
    """
    return get_object_or_404(
        Workspace.objects.filter(memberships__user=user),
        slug=slug,
    )


def _workspace_member_or_none(user, workspace):
    """Return the :class:`WorkspaceMember` row for ``user`` in ``workspace``."""
    return WorkspaceMember.objects.filter(user=user, workspace=workspace).first()


def _user_is_workspace_admin(user, workspace):
    """True when the user is owner or admin of the workspace.

    Used by web views to gate mutations on the settings page. Mirrors
    ``IsWorkspaceAdmin`` from the DRF layer but in a plain-function
    shape so view code can branch on it.
    """
    m = _workspace_member_or_none(user, workspace)
    return m is not None and m.role in (WorkspaceMember.OWNER, WorkspaceMember.ADMIN)


def _user_is_workspace_owner(user, workspace):
    """True only when the user is the workspace owner.

    Owner-only actions (transfer ownership, delete workspace) gate on this,
    not :func:`_user_is_workspace_admin` — admins manage members/projects
    but can't hand off ownership or destroy the workspace (ADR 0010).
    """
    return workspace.owner_id == user.id
