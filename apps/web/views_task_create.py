"""Create-task dialog: GET renders the form, POST creates the task."""

import datetime
import json
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.activity.models import ActivityLog
from apps.activity.services import log_event
from apps.attachments.services import create_task_attachment
from apps.cycles.models import Cycle
from apps.cycles.services import apply_cycle_policy
from apps.labels.models import Label
from apps.labels.services import grouped_labels, trim_exclusive_conflicts
from apps.notifications.services import notify_task_created
from apps.tasks import similarity
from apps.tasks.events import broadcast_link_change
from apps.tasks.models import Task
from apps.tasks.search import search_tasks
from apps.web.create_dialog import build_create_task_data
from apps.web.grouping import compute_list_section_keys
from apps.web.nav import resolve_active_workspace
from apps.web.url_scoping import task_path
from apps.web.views_common import _user_accessible_projects, _user_task_qs
from apps.web.views_task_detail import _project_milestones, _workspace_cycles
from apps.web.views_task_links import _resolve_link_target

User = get_user_model()


def _project_members_qs(project):
    """Members of ``project``'s workspace ordered by display name.

    Args:
        project: The :class:`Project` whose workspace members to fetch.

    Returns:
        A queryset of :class:`User` rows.
    """
    return project.workspace.members.order_by("first_name", "last_name", "username")


def _project_labels_qs(project):
    """Labels available in ``project``'s workspace (picker order: ``position``).

    Args:
        project: The :class:`Project` whose workspace labels to fetch.

    Returns:
        A queryset of :class:`Label` rows ordered by ``position`` then ``name``
        — the same order the management UI uses.
    """
    return Label.objects.filter(workspace=project.workspace).order_by("position", "name")


def _rail_task_row(task, *, project=None, workspace=None, epic=False):
    """Shape a task as a rail row, or ``None`` when it does not belong.

    Used for the parent and link values that ride the project-switch round
    trip: a parent must still be in the picked project and a link target
    still in its workspace, otherwise the value is dropped rather than
    carried into a submit that would fail.

    Args:
        task: The resolved task, or ``None``.
        project: When given, the project the task must be in.
        workspace: When given, the workspace the task must be in.
        epic: When true, the row is dropped unless the task is an epic.

    Returns:
        A ``{"v", "n", "cls", "sub"}`` dict, or ``None``.
    """
    from apps.web.templatetags.web_extras import status_dot_classes

    if task is None:
        return None
    if epic and task.kind != Task.KIND_EPIC:
        return None
    if project is not None and task.project_id != project.pk:
        return None
    if workspace is not None and task.project.workspace_id != workspace.pk:
        return None
    return {
        "v": task.slug,
        "n": task.title,
        "slug": task.slug,
        "cls": status_dot_classes(task.status),
        "sub": task.project.slug_prefix,
    }


@login_required
def create_task(request):
    """Render the create-task modal (GET) or persist the new task (POST).

    GET: returns the ``_create_task_modal.html`` fragment, pre-filled
    from optional querystring args (``?project=<slug_prefix>`` to
    lock the project picker, ``?status=<value>`` to pre-pick a status —
    used by the per-kanban-column ``+`` button so the new task lands in
    the column the user clicked from).

    POST: validates the form, creates the :class:`Task`, and returns a
    302 redirect to its detail page (HTMX honours the ``HX-Redirect``
    response header). Each form field is gated to values the user has
    permission to pick — project must be in a workspace the user is a
    member of, assignee must be a member of that workspace, labels must
    belong to that workspace too. Activity events ride the standard
    ``emit_task_diff_events`` path (kanban cards refresh via SSE).
    """
    if request.method == "POST":
        return _create_task_post(request)
    return _create_task_get(request)


def _create_task_get(request):
    """Render the modal form for a fresh task.

    Pre-fills:

    * ``project`` — from ``?project=<slug>`` if set, else the first
      accessible project (alphabetically per workspace then name).
    * ``status`` — from ``?status=<value>`` if a valid status; else
      ``planned`` (backlog). Kanban's per-column ``+`` always passes
      ``?status=`` so the new task lands in the column the user clicked.
    * ``assignee`` — the current user when they're a member of the
      selected project's workspace; ``None`` otherwise (the form
      offers an explicit "Unassigned" option to clear it).
    * ``size`` — from ``?size=<n>`` when it names one of
      ``Task.SIZE_VALUES``; otherwise unestimated.

    Args:
        request: The active ``HttpRequest`` carrying optional ``project``
            and ``status`` querystring keys.

    Returns:
        Rendered HTML of the modal partial.
    """
    projects = list(_user_accessible_projects(request.user, resolve_active_workspace(request)))
    requested_slug = request.GET.get("project") or ""
    selected_project = None
    for project in projects:
        if project.slug_prefix == requested_slug:
            selected_project = project
            break
    if selected_project is None and projects:
        selected_project = projects[0]
    members = list(_project_members_qs(selected_project)) if selected_project else []
    labels = list(_project_labels_qs(selected_project)) if selected_project else []
    label_groups = grouped_labels(selected_project.workspace) if selected_project else []
    pre_status = request.GET.get("status") or Task.STATUS_PLANNED
    if pre_status not in Task.STATUS_VALUES:
        pre_status = Task.STATUS_PLANNED
    # Preserve user-entered fields across project-change re-renders. The
    # project ``<select>`` fires ``hx-get`` with ``hx-include="closest
    # form"`` so every typed value lands here as a querystring param;
    # we feed it back into the template as ``pre_*`` so the input keeps
    # its value when the modal HTML returns. Assignee / labels reset
    # when they're not members of the newly-picked workspace — those
    # values would 400 on submit otherwise.
    pre_title = request.GET.get("title") or ""
    pre_description = request.GET.get("description") or ""
    try:
        pre_priority = int(request.GET.get("priority") or 0)
    except (TypeError, ValueError):
        pre_priority = 0
    # ``None`` means "No size" — the only value outside SIZE_VALUES the
    # select offers, and the default for a task nobody has estimated.
    try:
        pre_size = int(request.GET.get("size") or 0) or None
    except (TypeError, ValueError):
        pre_size = None
    if pre_size not in Task.SIZE_VALUES:
        pre_size = None
    pre_due_date = request.GET.get("due_date") or ""
    requested_assignee = request.GET.get("assignee") or ""
    pre_assignee_id = None
    try:
        requested_assignee_id = int(requested_assignee)
    except (TypeError, ValueError):
        requested_assignee_id = None
    if requested_assignee_id and any(m.pk == requested_assignee_id for m in members):
        pre_assignee_id = requested_assignee_id
    elif not requested_assignee and selected_project and any(m.pk == request.user.pk for m in members):
        # First open (no assignee querystring) — default to "me" when
        # the user is a member of the selected workspace.
        pre_assignee_id = request.user.pk
    requested_label_ids = set()
    for raw in request.GET.getlist("labels"):
        try:
            requested_label_ids.add(int(raw))
        except (TypeError, ValueError):
            continue
    pre_label_ids = {label.id for label in labels if label.id in requested_label_ids}
    # ``link_related`` (a PREFIX-NUMBER slug) opts the new task into being
    # linked as a related task to an origin — set by "Create task from
    # comment" / "Create task from selection". Resolve it now so the modal
    # can show which task it'll link to (and skip silently if it doesn't
    # resolve to a task the user can see).
    link_related_task = _resolve_link_target(request.user, request.GET.get("link_related") or "")
    # Relations and context survive a project switch like every other
    # field, but they are resolved rather than echoed: a parent or a link
    # that belongs to the project we just left would 400 on submit, and a
    # meeting from the old workspace is not offered any more.
    pre_parent = _rail_task_row(
        _resolve_link_target(request.user, request.GET.get("parent") or ""), project=selected_project
    )
    workspace = getattr(selected_project, "workspace", None)
    pre_epic = _rail_task_row(
        _resolve_link_target(request.user, request.GET.get("epic") or ""), workspace=workspace, epic=True
    )
    pre_links = []
    for kind in LINK_KINDS:
        for raw in request.GET.getlist(kind):
            row = _rail_task_row(
                _resolve_link_target(request.user, raw), workspace=getattr(selected_project, "workspace", None)
            )
            if row is not None:
                pre_links.append({**row, "kind": kind})
    meetings = []
    if selected_project is not None:
        from apps.meetings.models import Meeting

        meetings = list(
            Meeting.objects.filter(workspace=selected_project.workspace).order_by("-happened_at")[:20],
        )
    requested_meeting = request.GET.get("meeting") or ""
    pre_meeting_id = requested_meeting if any(str(m.id) == requested_meeting for m in meetings) else ""
    from apps.recurring import services as recurring_services

    # "New epic" opens the same dialog with the kind pre-picked. An epic
    # takes none of the fields it derives from its tasks, so the rail
    # drops those rows rather than offering picks the POST would refuse.
    pre_kind = Task.KIND_EPIC if request.GET.get("kind") == Task.KIND_EPIC else Task.KIND_TASK
    if pre_kind == Task.KIND_EPIC and not (selected_project and selected_project.workspace.epics_enabled):
        pre_kind = Task.KIND_TASK
    pre_repeat = request.GET.get("repeat") or ""
    if pre_repeat not in recurring_services.CREATE_PRESETS:
        pre_repeat = ""
    # Empty when the project's workspace has cadence disabled, which is the
    # whole gate for the cycle picker — no config flag to check twice.
    workspace_cycles = _workspace_cycles(selected_project.workspace) if selected_project else []
    # The cycle survives a project switch the same way every other field
    # does; on a first open it starts on the active one, which is what
    # ``apply_cycle_policy`` would pick anyway for committed work.
    active_cycle_id = next((c.id for c in workspace_cycles if c.is_active), "")
    requested_cycle = request.GET.get("cycle")
    if requested_cycle is None:
        pre_cycle_id = active_cycle_id
    else:
        pre_cycle_id = requested_cycle if any(str(c.id) == requested_cycle for c in workspace_cycles) else ""
    project_milestones, pre_milestone_id = _create_dialog_milestone(request, selected_project)
    return HttpResponse(
        render_to_string(
            "web/_create_task_modal.html",
            {
                "projects": projects,
                "selected_project": selected_project,
                "members": members,
                "labels": labels,
                "label_groups": label_groups,
                "pre_status": pre_status,
                "pre_priority": pre_priority,
                "pre_size": pre_size,
                "pre_assignee_id": pre_assignee_id,
                "pre_title": pre_title,
                "pre_description": pre_description,
                "pre_due_date": pre_due_date,
                "pre_label_ids": pre_label_ids,
                "link_related_task": link_related_task,
                "pre_kind": pre_kind,
                "status_labels": Task.STATUS_LABELS,
                "priority_labels": dict(Task.PRIORITY_CHOICES),
                "size_values": Task.SIZE_VALUES,
                "workspace_cycles": workspace_cycles,
                "active_cycle_id": active_cycle_id,
                "create_task_data": build_create_task_data(
                    projects=projects,
                    selected_project=selected_project,
                    members=members,
                    label_groups=label_groups,
                    workspace_cycles=workspace_cycles,
                    project_milestones=project_milestones,
                    pre_status=pre_status,
                    pre_priority=pre_priority,
                    pre_size=pre_size,
                    pre_assignee_id=pre_assignee_id,
                    pre_label_ids=pre_label_ids,
                    pre_due_date=pre_due_date,
                    pre_cycle_id=pre_cycle_id,
                    pre_milestone_id=pre_milestone_id,
                    meetings=meetings,
                    pre_parent=pre_parent,
                    pre_epic=pre_epic,
                    pre_links=pre_links,
                    pre_meeting_id=pre_meeting_id,
                    pre_repeat=pre_repeat,
                    kind=pre_kind,
                ),
            },
            request=request,
        ),
    )


def _create_dialog_milestone(request, selected_project):
    """Return the milestone rows the create dialog offers, and its default.

    Prefilled only when the project aims at exactly one open date — a
    default from the project, not a rule. Two candidates and the form
    guesses nothing: membership is chosen, never inferred (ADR 0037).
    Picking a project re-renders the whole dialog, so a default can never
    survive into a project its milestone does not cover.

    Args:
        request: The ``GET`` request, which may name a ``milestone``.
        selected_project: The project in the dialog, or ``None``.

    Returns:
        A ``(milestones, pre_milestone_id)`` pair.
    """
    milestones = _project_milestones(selected_project) if selected_project else []
    requested = request.GET.get("milestone")
    if requested is not None:
        return milestones, (requested if any(str(m.id) == requested for m in milestones) else "")
    if len(milestones) == 1:
        return milestones, str(milestones[0].id)
    return milestones, ""


def _parse_create_task_fields(request, project):
    """Validate the scalar fields of the create-task form.

    Every value is checked against what the form was allowed to offer:
    the status and priority must name real choices, the size must be one
    of the Fibonacci values (empty means unestimated, same rule as
    ``set_task_size``), the cycle must belong to the project's workspace,
    and the assignee must be a member of it. The cycle is only a request:
    ``apply_cycle_policy`` has the final word once the status is known.

    Args:
        request: ``HttpRequest`` whose POST body carries the form.
        project: The resolved :class:`~apps.projects.models.Project` the
            task will live in; the assignee is checked against its
            workspace.

    Returns:
        An ``(fields, error)`` pair. On success ``fields`` is a dict of
        :class:`~apps.tasks.models.Task` keyword arguments and ``error``
        is ``None``; on failure ``fields`` is ``None`` and ``error`` is
        the ``400`` response to return unchanged.
    """
    status = request.POST.get("status") or Task.STATUS_PLANNED
    if status not in Task.STATUS_VALUES:
        return None, HttpResponseBadRequest("invalid status")
    try:
        priority = int(request.POST.get("priority") or str(Task.NO_PRIORITY))
    except (TypeError, ValueError):
        return None, HttpResponseBadRequest("invalid priority")
    if priority not in {p[0] for p in Task.PRIORITY_CHOICES}:
        return None, HttpResponseBadRequest("invalid priority")
    raw_size = (request.POST.get("size") or "").strip()
    size = None
    if raw_size:
        try:
            size = int(raw_size)
        except (TypeError, ValueError):
            return None, HttpResponseBadRequest("invalid size")
        if size not in Task.SIZE_VALUES:
            return None, HttpResponseBadRequest("invalid size")
    due_date_raw = (request.POST.get("due_date") or "").strip()
    due_date = None
    if due_date_raw:
        try:
            due_date = datetime.date.fromisoformat(due_date_raw)
        except ValueError:
            return None, HttpResponseBadRequest("invalid due_date")
    cycle = None
    raw_cycle = (request.POST.get("cycle") or "").strip()
    if raw_cycle:
        try:
            cycle_id = int(raw_cycle)
        except (TypeError, ValueError):
            return None, HttpResponseBadRequest("invalid cycle")
        cycle = Cycle.objects.filter(pk=cycle_id, workspace=project.workspace).first()
        if cycle is None:
            return None, HttpResponseBadRequest("cycle not in workspace")
    milestone = None
    raw_milestone = (request.POST.get("milestone") or "").strip()
    if raw_milestone:
        from apps.milestones.models import Milestone

        try:
            milestone_id = int(raw_milestone)
        except (TypeError, ValueError):
            return None, HttpResponseBadRequest("invalid milestone")
        # Scope, not workspace: a milestone may only take work from the
        # projects it covers, and that is the whole meaning of its scope.
        milestone = Milestone.objects.filter(pk=milestone_id, projects=project).first()
        if milestone is None:
            return None, HttpResponseBadRequest("milestone does not cover this project")
    assignee = None
    assignee_id_raw = request.POST.get("assignee") or ""
    if assignee_id_raw:
        try:
            assignee_id = int(assignee_id_raw)
        except ValueError:
            return None, HttpResponseBadRequest("invalid assignee")
        # ``filter(...).first()`` returns None when the user is not in
        # the project workspace — we treat that as a 400 rather than a
        # 404 because the form sent a malformed value, not a missing
        # resource.
        assignee = (
            User.objects.filter(
                pk=assignee_id,
                workspace_memberships__workspace=project.workspace,
            )
            .distinct()
            .first()
        )
        if assignee is None:
            return None, HttpResponseBadRequest("assignee not in workspace")
    return {
        "description": request.POST.get("description") or "",
        "status": status,
        "priority": priority,
        "size": size,
        "due_date": due_date,
        "assignee": assignee,
        "cycle": cycle,
        "milestone": milestone,
    }, None


def _parse_create_task_labels(request, project):
    """Validate that every submitted label id lives in the project's workspace.

    Args:
        request: ``HttpRequest`` whose POST body carries the form.
        project: The resolved :class:`~apps.projects.models.Project`.

    Returns:
        An ``(label_ids, error)`` pair. On success ``label_ids`` holds the
        ids in submission order (possibly empty) and ``error`` is ``None``;
        on failure ``label_ids`` is ``None`` and ``error`` is the ``400``
        response to return unchanged.
    """
    label_ids: list[int] = []
    for raw in request.POST.getlist("labels"):
        try:
            label_ids.append(int(raw))
        except ValueError:
            return None, HttpResponseBadRequest("invalid label id")
    if label_ids:
        valid_ids = set(
            Label.objects.filter(id__in=label_ids, workspace=project.workspace).values_list("id", flat=True),
        )
        if valid_ids != set(label_ids):
            return None, HttpResponseBadRequest("labels not in workspace")
    return label_ids, None


LINK_KINDS = (
    "blocked_by",
    "blocks",
    "related",
)


def _parse_create_task_relations(request, project):
    """Validate the parent and the links picked in the create dialog.

    Everything is checked against what the picker was allowed to offer: a
    parent must live in the same project and must not be a subtask itself
    (``Task.clean`` caps the depth at one), and a link target must be a
    task the user can see in the same workspace.

    Args:
        request: ``HttpRequest`` whose POST body carries the form.
        project: The resolved :class:`~apps.projects.models.Project`.

    Returns:
        A ``(relations, error)`` pair. On success ``relations`` maps
        ``parent`` and ``epic`` to a :class:`~apps.tasks.models.Task` or
        ``None`` and each kind in :data:`LINK_KINDS` to a list of tasks; on failure
        ``relations`` is ``None`` and ``error`` is the ``400`` to return.
    """
    relations = {"parent": None}
    raw_parent = (request.POST.get("parent") or "").strip()
    if raw_parent:
        parent = _resolve_link_target(request.user, raw_parent)
        if parent is None:
            return None, HttpResponseBadRequest("parent not found")
        if parent.project_id != project.pk:
            return None, HttpResponseBadRequest("parent not in project")
        if parent.parent_id is not None:
            return None, HttpResponseBadRequest("parent is already a subtask")
        relations["parent"] = parent
    raw_epic = (request.POST.get("epic") or "").strip()
    if raw_epic:
        epic = _resolve_link_target(request.user, raw_epic)
        if epic is None or epic.kind != Task.KIND_EPIC:
            return None, HttpResponseBadRequest("epic not found")
        if epic.project.workspace_id != project.workspace_id:
            return None, HttpResponseBadRequest("epic not in workspace")
        if not project.workspace.epics_enabled:
            return None, HttpResponseBadRequest("epics are off for this workspace")
        relations["epic"] = epic
    else:
        relations["epic"] = None
    seen = set()
    for kind in LINK_KINDS:
        targets = []
        for raw in request.POST.getlist(kind):
            target = _resolve_link_target(request.user, raw)
            if target is None:
                return None, HttpResponseBadRequest("link target not found")
            if target.project.workspace_id != project.workspace_id:
                return None, HttpResponseBadRequest("link target not in workspace")
            # One task, one relationship: the picker already drops a task
            # it has, and two kinds at once is a contradiction waiting to
            # be read off the graph.
            if target.pk in seen:
                return None, HttpResponseBadRequest("task linked twice")
            seen.add(target.pk)
            targets.append(target)
        relations[kind] = targets
    return relations, None


def _parse_create_task_context(request, project):
    """Validate the meeting and the repeat preset picked in the dialog.

    Args:
        request: ``HttpRequest`` whose POST body carries the form.
        project: The resolved :class:`~apps.projects.models.Project`; the
            meeting is checked against its workspace.

    Returns:
        A ``(context, error)`` pair. On success ``context`` holds
        ``meeting`` (a :class:`~apps.meetings.models.Meeting` or ``None``)
        and ``repeat`` (a preset key or ``""``).
    """
    from apps.meetings.models import Meeting
    from apps.recurring import services as recurring_services

    meeting = None
    raw_meeting = (request.POST.get("meeting") or "").strip()
    if raw_meeting:
        try:
            meeting_id = int(raw_meeting)
        except ValueError:
            return None, HttpResponseBadRequest("invalid meeting")
        meeting = Meeting.objects.filter(pk=meeting_id, workspace=project.workspace).first()
        if meeting is None:
            return None, HttpResponseBadRequest("meeting not in workspace")
    repeat = (request.POST.get("repeat") or "").strip()
    if repeat and repeat not in recurring_services.CREATE_PRESETS:
        return None, HttpResponseBadRequest("invalid repeat")
    return {"meeting": meeting, "repeat": repeat}, None


def _apply_create_task_links(task, relations, actor):
    """Attach the picked links and tell each counterpart it gained one.

    The link rows themselves are plain M2M writes; the broadcast is what
    makes the other task's links panel and timeline notice, and it is the
    same call the links panel makes when a link is added from a task page.

    Args:
        task: The freshly created task.
        relations: The ``_parse_create_task_relations`` payload.
        actor: The user filing the task.

    Returns:
        ``True`` when at least one link was written.
    """
    wrote = False
    for kind in LINK_KINDS:
        targets = relations.get(kind) or []
        if not targets:
            continue
        getattr(task, kind).add(*targets)
        wrote = True
        for target in targets:
            # Stated from the counterpart's side: "blocked by X" on the new
            # task is "blocks this" on X.
            mirrored = {"blocked_by": "blocks", "blocks": "blocked_by", "related": "related"}[kind]
            broadcast_link_change(
                task=target,
                target=task,
                event_type="task.link_added",
                payload={"kind": mirrored, "target_slug": task.slug, "target_title": task.title},
                actor=actor,
            )
    return wrote


@login_required
def create_task_search(request):
    """Typeahead for the create dialog's parent and link pickers.

    ``task_link_search`` cannot serve this: it is keyed on an existing
    task, and the one being filed here does not exist yet. Scope comes
    from the picked project instead — the whole workspace for a link, the
    project alone for a parent, since ``Task.clean`` requires a subtask and
    its parent to share one.

    An empty query answers with the tasks that read like the title being
    typed, the same semantic search the similar-task hint uses, so the
    picker opens with candidates rather than with nothing. A deployment
    with no embedding host sees the old emptiness.

    Returns:
        ``{"results": [...], "suggested": bool}`` in the option shape the
        rail's popover already renders.
    """
    project = next(
        (
            p
            for p in _user_accessible_projects(request.user, resolve_active_workspace(request))
            if p.slug_prefix == (request.GET.get("project") or "")
        ),
        None,
    )
    if project is None:
        return JsonResponse({"results": [], "suggested": False})
    from apps.web.templatetags.web_extras import status_dot_classes

    kind = request.GET.get("kind") or "links"
    if kind == "epic":
        # The one axis that wants epics and nothing else. Workspace-wide
        # on purpose: an epic collects across projects.
        qs = (
            _user_task_qs(request.user)
            .epics()
            .filter(project__workspace_id=project.workspace_id)
            .select_related("project")
        )
    else:
        # Neither other axis takes an epic: ``Task.clean`` forbids an epic
        # as a parent, and epic membership is its own field, not a link.
        qs = _user_task_qs(request.user).work().select_related("project")
        if kind == "parent":
            # Depth is capped at one, so a task that is already a subtask
            # cannot become a parent.
            qs = qs.filter(project=project, parent__isnull=True)
        else:
            qs = qs.filter(project__workspace_id=project.workspace_id)
    q = (request.GET.get("q") or "").strip()
    suggested = False
    if q:
        found = search_tasks(qs, q)
    else:
        title = (request.GET.get("title") or "").strip()
        neighbours = similarity.neighbours_of_text(title, workspace_id=project.workspace_id, limit=8) if title else []
        by_id = {row.pk: row for row in qs.filter(pk__in=[task_id for task_id, _ in neighbours])}
        found = [by_id[task_id] for task_id, _ in neighbours if task_id in by_id]
        suggested = bool(found)
    return JsonResponse(
        {
            "results": [
                {
                    "v": task.slug,
                    "n": task.title,
                    "slug": task.slug,
                    "cls": status_dot_classes(task.status),
                    "sub": task.project.slug_prefix,
                }
                for task in found[:8]
            ],
            "suggested": suggested,
        },
    )


def _create_task_post(request):
    """Persist a new task and tell HTMX to navigate to its detail page.

    All access checks: the project must belong to a workspace the user
    is a member of, the assignee (if set) must be a member of that
    workspace, and any labels must live in that workspace. Anything
    else returns ``400`` — the modal stays open, the user can fix the
    field. The activity log gets a ``task.created`` event with
    ``actor=request.user``; per-watched-field diff events do not fire
    because there is no prior state.

    Files picked in the modal arrive as multipart ``file`` entries and
    are stored against the new task inside the same transaction, each
    with its own ``attachment.created`` event. A file the validators
    reject rolls the whole create back rather than producing a task
    that quietly lost an attachment.

    Args:
        request: ``HttpRequest`` whose POST body carries the form.

    Returns:
        ``204 No Content`` with an ``HX-Redirect`` header pointing at
        the new task's detail page on success; ``400`` on validation
        failure.
    """
    project_slug = (request.POST.get("project") or "").strip()
    title = (request.POST.get("title") or "").strip()
    if not project_slug:
        return HttpResponseBadRequest("project required")
    if not title:
        return HttpResponseBadRequest("title required")
    if len(title) > 200:
        return HttpResponseBadRequest("title too long")
    project = get_object_or_404(
        _user_accessible_projects(request.user, resolve_active_workspace(request)),
        slug_prefix=project_slug,
    )
    kind = Task.KIND_EPIC if request.POST.get("kind") == Task.KIND_EPIC else Task.KIND_TASK
    if kind == Task.KIND_EPIC and not project.workspace.epics_enabled:
        return HttpResponseBadRequest("epics are off for this workspace")
    fields, error = _parse_create_task_fields(request, project)
    if error is not None:
        return error
    if kind == Task.KIND_EPIC:
        # Everything an epic derives is dropped rather than rejected: the
        # dialog does not offer these rows, so a value here came from a
        # stale form, not from a person.
        fields["due_date"] = None
        fields["size"] = None
        fields["cycle"] = None
        # An epic derives its milestones from the tasks it collects and
        # stores none of its own (ADR 0037).
        fields["milestone"] = None
    label_ids, error = _parse_create_task_labels(request, project)
    if error is not None:
        return error
    relations, error = _parse_create_task_relations(request, project)
    if error is not None:
        return error
    context, error = _parse_create_task_context(request, project)
    if error is not None:
        return error
    status = fields["status"]
    with transaction.atomic():
        task = Task(
            project=project,
            title=title,
            reporter=request.user,
            # Parent and epic are columns on the task, so they are set
            # before the insert rather than attached after it like the
            # links are.
            kind=kind,
            parent=None if kind == Task.KIND_EPIC else relations["parent"],
            epic=None if kind == Task.KIND_EPIC else relations["epic"],
            **fields,
        )
        # Mirror ``set_task_status``: a task that's born in-progress gets its
        # start_date stamped now, so the timeline knows when it began (a task
        # created straight into in-progress never passes through the status
        # transition that would otherwise set it). A done-on-create task gets
        # its end_date stamped by ``Task.save`` → ``_sync_done_dates``.
        if status == Task.STATUS_IN_PROGRESS:
            task.start_date = timezone.localdate()
        # The cadence policy has the last word on the cycle: a task born in
        # the backlog (planned / ready) carries none whatever the form sent,
        # and one born in committed work joins the active cycle when the
        # user didn't pick one. Same rule the status transitions enforce —
        # see apps/cycles/services.apply_cycle_policy.
        apply_cycle_policy(task)
        task.save()
        if label_ids:
            # Drop duplicates within an exclusive group (form lets the user
            # tick more than one; only the first survives, see
            # ``trim_exclusive_conflicts``).
            task.labels.set(trim_exclusive_conflicts(label_ids))
        linked_from_rail = _apply_create_task_links(task, relations, request.user)
        if context["meeting"] is not None:
            context["meeting"].tasks.add(task)
        if context["repeat"]:
            # Labels are copied onto the rule, so this runs after they are
            # set; the task becomes occurrence one of the new series.
            from apps.recurring import services as recurring_services

            recurring_services.rule_from_task(task, context["repeat"], actor=request.user)
        # Files picked in the modal ride the create POST as multipart, so
        # the task they belong to already exists here — no draft ownership
        # needed (which is what still keeps inline images out of this
        # modal, see ADR 0025). Stored before the row/card pre-render below
        # so peers receive markup that already knows about them.
        try:
            attachments = [
                create_task_attachment(task=task, uploader=request.user, uploaded_file=upload)
                for upload in request.FILES.getlist("file")
            ]
        except ValidationError as exc:
            # All-or-nothing: a task created while silently dropping a file
            # the user picked is worse than a 400 they can correct with the
            # modal still open and every other field intact.
            transaction.set_rollback(True)
            return HttpResponseBadRequest("; ".join(exc.messages))
        # Pre-render the kanban card once: feeds the local ``acta:card-insert``
        # payload below AND rides the SSE broadcast (``broadcast_extras``) so
        # peers on the kanban view can live-insert it without a round-trip.
        kanban_card_html = _render_kanban_card_html(task, request)
        # Table + list rows ride the broadcast too, so peers on those views
        # also live-insert. The table row carries the full column set
        # (``show_project=True``); the client strips columns its own table
        # doesn't show. Section keys are viewer-agnostic (no axis personalises
        # its bucket by viewer — see compute_list_section_keys).
        log_event(
            workspace=project.workspace,
            project=project,
            actor=request.user,
            event_type="task.created",
            target_type=ActivityLog.TARGET_TASK,
            target_id=task.id,
            payload={"title": task.title, "status": task.status},
            broadcast_extras={
                "html_kanban": kanban_card_html,
                "row_html_table": _render_table_row_html(task, request, show_project=True),
                "row_html_list": _render_task_row_html(task, request),
                "section_keys_list": compute_list_section_keys(task),
            },
        )
        # Logged after ``task.created`` so the task's timeline reads in the
        # order things happened; the payload shape matches
        # ``upload_task_attachment`` so ``_task_activity`` picks these up
        # through the same ``payload__task_id`` clause.
        for attachment in attachments:
            log_event(
                workspace=project.workspace,
                project=project,
                actor=request.user,
                event_type="attachment.created",
                target_type=ActivityLog.TARGET_ATTACHMENT,
                target_id=attachment.id,
                payload={
                    "task_id": task.id,
                    "filename": attachment.original_name,
                    "size": attachment.size,
                },
            )
        notify_task_created(task=task, actor=request.user)
        # "Create task from comment / selection" passes ``link_related``;
        # link the fresh task to the origin as a related (symmetric) task,
        # recording the link on the origin's timeline. Skipped when the
        # slug doesn't resolve to a visible task or points at itself.
        origin = _resolve_link_target(request.user, (request.POST.get("link_related") or "").strip())
        linked = origin is not None and origin.pk != task.pk
        if linked:
            task.related.add(origin)
            broadcast_link_change(
                task=origin,
                target=task,
                event_type="task.link_added",
                payload={"kind": "related", "target_slug": task.slug, "target_title": task.title},
                actor=request.user,
            )
    detail_url = task_path(task)
    # ``acta:link-changed`` makes the origin's links panel + activity log
    # refetch live (they have no SSE subscription; the modal returns 204).
    # Fire it FIRST and via JSON: the modal closes on ``acta:task-created``
    # by emptying ``#modal-root`` (detaching the form HTMX dispatches these
    # events on), so anything after that no longer bubbles to ``body``.
    # JSON also avoids the ambiguous comma-separated parse.
    if linked or linked_from_rail:
        created_trigger = json.dumps({"acta:link-changed": True, "acta:task-created": True})
    else:
        created_trigger = "acta:task-created"
    response = HttpResponse(status=204)
    open_after = request.POST.get("open_after_create") == "1"
    if open_after:
        # Boosted client-side navigation (``HX-Location``) instead of a
        # full-page ``HX-Redirect`` — the new task opens by swapping
        # ``#app-content`` only, no reload / loader flash. ``acta:task-created``
        # closes the modal; the panel-refetch it also triggers on the
        # current page is harmless here since ``#app-content`` (panels
        # included) is being replaced wholesale by the swap.
        response["HX-Trigger"] = created_trigger
        response["HX-Location"] = json.dumps(
            {
                "path": detail_url,
                "target": "#app-content",
                "select": "#app-content",
                "swap": "outerHTML show:top",
                "headers": {"HX-Boosted": "true"},
            }
        )
    else:
        response = _task_card_insert_response(request, task, linked=linked, kanban_html=kanban_card_html)
    return response


def _render_kanban_card_html(task, request):
    """Render the kanban card fragment for one task (re-used by SSE peers)."""
    return render_to_string(
        "web/projects/_task_card.html",
        {
            "task": task,
            "status_labels": Task.STATUS_LABELS,
            "priority_labels": dict(Task.PRIORITY_CHOICES),
            "today": timezone.localdate(),
        },
        request=request,
    )


def _render_table_row_html(task, request, *, show_project):
    """Render one ``<tr>`` for the table view (column count tracks ``show_project``)."""
    return render_to_string(
        "web/projects/_table_row.html",
        {
            "task": task,
            "status_labels": Task.STATUS_LABELS,
            "priority_labels": dict(Task.PRIORITY_CHOICES),
            "today": timezone.localdate(),
            "show_labels": True,
            "show_project": show_project,
        },
        request=request,
    )


def _render_task_row_html(task, request):
    """Render the generic ``web/_task_row.html`` partial used by the list view."""
    return render_to_string(
        "web/_task_row.html",
        {
            "task": task,
            "status_labels": Task.STATUS_LABELS,
            "priority_labels": dict(Task.PRIORITY_CHOICES),
            "today": timezone.localdate(),
        },
        request=request,
    )


def _current_view_from_htmx(request):
    """Return ``(view, show_project)`` derived from htmx's ``HX-Current-URL``.

    htmx sends ``HX-Current-URL`` with every request so the server knows the
    URL the click came from. The active surface is the lazy-loaded *panel*
    (``?panel=``), which wins over ``?view=``: the backlog / timeline tab can
    render with ``?view=table`` set, but its insert target (``#task-table-body``)
    only exists on the real table panel — keying off ``view`` there would render
    a fragment aimed at a DOM node that isn't on screen. The insert is now a
    best-effort client-side ``acta:card-insert`` (a missing target is a silent
    no-op, see ``_task_card_insert_response``), so a wrong surface no longer
    hangs the modal — but picking the panel that's actually rendered still gets
    the card placed instead of silently dropped. ``panel`` reflects what's
    rendered; fall back to ``view`` only when it's absent. The path decides
    ``show_project`` (AllTasks needs the project column, project-scoped pages
    don't).
    """
    current_url = (request.headers.get("HX-Current-URL") or "").strip()
    if not current_url:
        return "none", True
    try:
        parsed = urlparse(current_url)
    except ValueError:
        return "none", True
    show_project = not parsed.path.startswith("/projects/")
    # Insert targets (kanban columns, table body, list axes) only exist on
    # the board pages: All Tasks (``/tasks/``) and a project detail
    # (``/projects/<slug>/``). On the dashboard, inbox, settings, etc. there
    # is no card to insert into — return the ``"none"`` surface so the create
    # response stays toast-only (the modal still closes regardless).
    board_path = parsed.path.startswith("/tasks/") or parsed.path.startswith("/projects/")
    if not board_path:
        return "none", show_project
    qs = parse_qs(parsed.query)
    panel = (qs.get("panel") or [""])[0]
    surface = panel or (qs.get("view") or ["kanban"])[0]
    return surface, show_project


def _task_card_insert_response(request, task, *, linked, kanban_html):
    """Build the in-page create response that drops the new card into the active view.

    Always a ``204`` carrying everything on the immediate ``HX-Trigger`` —
    the form posts with ``hx-swap="none"`` and the server never retargets
    its request. The new card is inserted client-side from event payloads
    instead, which decouples three things that used to be fatally coupled
    when the response drove the swap via ``HX-Retarget`` + an after-settle
    modal-close: (1) the swap target may not be in the current DOM (wrong
    lazy panel, a status column hidden by a filter) → htmx couldn't settle
    → the after-settle ``acta:task-created`` dropped → modal hung with the
    spinner; (2) closing the modal detaches the form mid-swap → htmx errors
    out, indicator class never cleared. With a ``204`` there is no swap to
    settle and nothing to detach, so the modal always closes and the loader
    always clears; the card insert is best-effort. Active view comes from
    ``HX-Current-URL``:

    * ``kanban`` — ``acta:card-insert`` with the card HTML + target
      ``#kanban-col-<status>``; ``acta.js`` appends it (no-op if absent).
    * ``table`` — ``acta:card-insert`` with the ``<tr>`` HTML + target
      ``#task-table-body`` (``show_project`` flag tracks AllTasks vs
      ProjectDetail so the column count matches).
    * ``list`` — ``acta:list-insert-row`` with the row HTML + per-axis
      section keys; ``acta.js`` finds each matching
      ``[data-list-axis] section[data-section-key]`` wrapper and appends.
    * ``timeline`` / ``backlog`` / ``none`` — toast-only; gantt positioning
      and the backlog's own grouping aren't covered yet. Modal still closes.

    Trigger ordering matters: ``acta:task-created`` empties ``#modal-root``
    (detaching the form htmx dispatches these events on), so it MUST come
    last — anything after it would fire on a detached node and never bubble
    to ``window`` / ``body``. The insert + ``acta:link-changed`` therefore
    precede it.
    """
    view, show_project = _current_view_from_htmx(request)
    card_insert = None
    list_insert = None
    if view == "table":
        card_insert = {
            "html": _render_table_row_html(task, request, show_project=show_project),
            "target": "#task-table-body",
            "position": "beforeend",
        }
    elif view == "list":
        list_insert = {
            "task_id": task.id,
            "row_html": _render_task_row_html(task, request),
            "section_keys": compute_list_section_keys(task, request_user=request.user),
        }
    elif view == "kanban":
        card_insert = {
            "html": kanban_html,
            "target": f"#kanban-col-{task.status}",
            "position": "beforeend",
        }
    toast = {
        "message": str(_("Created %(slug)s") % {"slug": task.slug}),
        "level": "success",
    }
    triggers = {"acta:toast": toast}
    if card_insert is not None:
        triggers["acta:card-insert"] = card_insert
    if list_insert is not None:
        triggers["acta:list-insert-row"] = list_insert
    if linked:
        triggers["acta:link-changed"] = True
    triggers["acta:task-created"] = True
    response = HttpResponse(status=204)
    response["HX-Trigger"] = json.dumps(triggers, default=str)
    return response
