"""Inline task edits and task actions (status, dates, archive, delete, ...).

Per docs/decisions/0011-activity-log.md every mutation logs through
``log_event`` with ``request.user`` as the actor.
"""

import datetime
import json

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST

from apps.activity.models import ActivityLog
from apps.cycles.models import Cycle
from apps.cycles.services import apply_cycle_policy
from apps.labels.models import Label
from apps.labels.services import add_labels_to_tasks, grouped_labels
from apps.projects.models import Project
from apps.tasks.events import broadcast_task_events, emit_task_diff_events, snapshot_task
from apps.tasks.models import Task
from apps.tasks.services import size_source_for, turn_epic_into_task, turn_task_into_epic
from apps.web.nav import resolve_active_workspace
from apps.web.url_scoping import task_path
from apps.web.views_common import (
    _get_user_task_or_404,
    _resolve_task_preferring_active,
    _user_accessible_projects,
    _user_task_qs,
)
from apps.web.views_task_detail import (
    _build_timeline,
    _inline_edit_response,
    _project_milestones,
    _task_suggestions,
    _workspace_cycles,
    _workspace_epics,
    _workspace_label_groups,
    _workspace_labels,
    task_picker_context,
)
from apps.web.views_task_links import _resolve_link_target
from apps.workspaces.models import WorkspaceMember

User = get_user_model()


# ---------------------------------------------------------------------
# HTMX inline-edit endpoints
# ---------------------------------------------------------------------


def _apply_task_field_change(task, field, value, actor, extra=None):
    """Apply a single scalar field change and emit diff events.

    Captures the pre-save state, mutates the attribute, saves, and pipes
    the resulting diff through :func:`emit_task_diff_events` so the
    activity log records the change with the proper granular event
    type. Wraps the change in a transaction so the event and the save
    commit together.

    Args:
        task: The :class:`Task` instance to mutate.
        field: The model attribute name to set.
        value: The new value to assign.
        actor: The acting :class:`User`.
        extra: Further attributes to set in the same save, for a field
            that carries a derived companion — the estimate and the note
            of where it came from have to land together or not at all.
    """

    with transaction.atomic():
        old = snapshot_task(task)
        setattr(task, field, value)
        for name, companion in (extra or {}).items():
            setattr(task, name, companion)
        task.save()
        emit_task_diff_events(old_state=old, task=task, actor=actor)


@require_POST
@login_required
def set_task_status(request, slug_prefix, number):
    """Inline status change; returns the new status badge fragment.

    Args:
        request: DRF/Django request carrying a ``status`` form field.
        slug_prefix: Project slug prefix from the URL.
        number: Task number within the project.

    Returns:
        Rendered ``_status_cell.html`` with the updated task.
    """
    from apps.tasks.transitions import format_missing_message, validate_status_transition

    task = _get_user_task_or_404(request.user, slug_prefix, number)
    new_status = request.POST.get("status", "")
    if new_status not in Task.STATUS_VALUES:
        return HttpResponseBadRequest("invalid status")
    missing = validate_status_transition(task, new_status, task.project.workspace)
    if missing:
        message = format_missing_message(missing)
        # JSON body carries the machine-readable ``missing`` list so the
        # promote-chip / DnD client paths can open the task modal and pop
        # the right inline picker — same shape the DRF rejection has so
        # both surfaces share one client handler. The HX-Trigger toast
        # stays for HTMX-driven callers (status picker dropdown) where
        # the modal-open flow doesn't apply.
        response = HttpResponse(
            json.dumps({"detail": message, "missing": missing}),
            status=422,
            content_type="application/json",
        )
        response["HX-Trigger"] = json.dumps(
            {"acta:toast": {"message": message, "level": "error"}},
        )
        return response
    with transaction.atomic():
        old = snapshot_task(task)
        task.status = new_status
        # Auto-set start_date on the first transition to in-progress so
        # the timeline view has an anchor without the user needing to set
        # it manually. Not cleared on status revert — the date reflects
        # when work actually started, not the current status.
        if new_status == Task.STATUS_IN_PROGRESS and task.start_date is None:
            task.start_date = timezone.localdate()
        # Cadence policy: planned drops to backlog (no cycle); entering
        # committed work pulls the task into the active cycle. Mutates
        # task.cycle in memory before save so the diff below also emits
        # task.cycle_changed.
        apply_cycle_policy(task)
        task.save()
        emit_task_diff_events(old_state=old, task=task, actor=request.user)
    response = _inline_edit_response(
        request,
        task,
        "web/projects/_status_cell.html",
        {
            "task": task,
            "status_labels": Task.STATUS_LABELS,
        },
    )
    # A status move can auto-stamp the date fields (start_date on in-progress,
    # end_date on done — see ``Task._sync_done_dates``). The acting tab's own
    # SSE refresh is suppressed by the self-event filter, so OOB-swap any
    # changed date cell here; the cells only exist on the rail / modal, so the
    # swap is a no-op on the board.
    extra = ""
    if old["start_date"] != task.start_date:
        extra += render_to_string("web/projects/_start_date_cell.html", {"task": task, "oob": True}, request=request)
    if old["end_date"] != task.end_date:
        extra += render_to_string("web/projects/_end_date_cell.html", {"task": task, "oob": True}, request=request)
    if extra:
        response.content = response.content + extra.encode()
    return response


@require_POST
@login_required
def set_task_priority(request, slug_prefix, number):
    """Inline priority change; returns the priority cell fragment.

    Args:
        request: Django request carrying a ``priority`` form field.
        slug_prefix: Project slug prefix from the URL.
        number: Task number within the project.

    Returns:
        Rendered ``_priority_cell.html`` with the updated task.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    raw = request.POST.get("priority", "")
    try:
        priority = int(raw)
    except (TypeError, ValueError):
        return HttpResponseBadRequest("invalid priority")
    if priority not in {Task.NO_PRIORITY, Task.URGENT, Task.HIGH, Task.MEDIUM, Task.LOW}:
        return HttpResponseBadRequest("invalid priority")
    _apply_task_field_change(task, "priority", priority, request.user)
    return _inline_edit_response(
        request,
        task,
        "web/projects/_priority_cell.html",
        {
            "task": task,
            "priority_labels": dict(Task.PRIORITY_CHOICES),
        },
    )


@require_POST
@login_required
def set_task_size(request, slug_prefix, number):
    """Inline size (story-point) change; returns the size cell fragment.

    An empty ``size`` clears the field; a non-empty value must be one of
    ``Task.SIZE_VALUES`` (the Fibonacci set). Routed through the diff path
    so the change logs activity and refreshes peer cards over SSE.

    Returns:
        Rendered ``_size_cell.html`` with the updated task, or 400 on an
        invalid value.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    raw = (request.POST.get("size") or "").strip()
    if raw == "":
        size = None
    else:
        try:
            size = int(raw)
        except (TypeError, ValueError):
            return HttpResponseBadRequest("invalid size")
        if size not in Task.SIZE_VALUES:
            return HttpResponseBadRequest("invalid size")
    _apply_task_field_change(task, "size", size, request.user, extra={"size_source": size_source_for(size)})
    return _inline_edit_response(
        request,
        task,
        "web/projects/_size_cell.html",
        {"task": task},
    )


@require_POST
@login_required
def set_task_cycle(request, slug_prefix, number):
    """Assign the task to a workspace cycle, or clear it (back to backlog).

    Reads ``cycle_id``; empty clears the cycle. A non-empty value must be
    a cycle in the task's own workspace (cross-workspace assignment is
    rejected). Routed through the diff path so the change logs a
    ``task.cycle_changed`` event and refreshes peer cards over SSE.

    Returns:
        Rendered ``_cycle_cell.html`` for the rail cell (plus the OOB
        activity refresh), or ``400`` on an invalid / foreign cycle.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    raw = (request.POST.get("cycle_id") or "").strip()
    if raw == "":
        cycle = None
    else:
        # planned / ready are the backlog — they can't hold a cycle.
        # Clearing (empty value) is always allowed; assigning is rejected.
        if task.status in (Task.STATUS_PLANNED, Task.STATUS_READY):
            return HttpResponseBadRequest("backlog tasks (planned/ready) stay cycle-free")
        try:
            cycle_pk = int(raw)
        except (TypeError, ValueError):
            return HttpResponseBadRequest("invalid cycle")
        cycle = get_object_or_404(
            Cycle.objects.filter(workspace=task.project.workspace),
            pk=cycle_pk,
        )
    _apply_task_field_change(task, "cycle", cycle, request.user)
    return _inline_edit_response(
        request,
        task,
        "web/projects/_cycle_cell.html",
        {
            "task": task,
            "workspace_cycles": _workspace_cycles(task.project.workspace),
        },
    )


@require_POST
def set_task_milestone(request, slug_prefix, number):
    """Commit the task to a milestone, or take it out of one.

    Reads ``milestone_id``; empty detaches. A non-empty value must be a
    milestone whose scope covers this task's project — that scope is the
    whole point of a shared milestone — and an epic may not join at all,
    since it derives its milestones from the tasks it collects. Routed
    through the diff path so the change logs ``task.milestone_changed``
    and refreshes peer rows over SSE.

    Returns:
        Rendered ``_milestone_cell.html``, or ``400`` on an epic or a
        milestone that does not cover the project.
    """
    from apps.milestones.models import Milestone

    task = _get_user_task_or_404(request.user, slug_prefix, number)
    raw = (request.POST.get("milestone_id") or "").strip()
    if raw == "":
        milestone = None
    else:
        if task.kind == Task.KIND_EPIC:
            return HttpResponseBadRequest("an epic takes its milestones from its tasks")
        try:
            milestone_pk = int(raw)
        except (TypeError, ValueError):
            return HttpResponseBadRequest("invalid milestone")
        milestone = get_object_or_404(
            Milestone.objects.filter(projects=task.project),
            pk=milestone_pk,
        )
    _apply_task_field_change(task, "milestone", milestone, request.user)
    return _inline_edit_response(
        request,
        task,
        "web/projects/_milestone_cell.html",
        {
            "task": task,
            "project_milestones": _project_milestones(task.project),
        },
    )


@require_POST
@login_required
def set_task_epic(request, slug_prefix, number):
    """Collect the task under an epic, or take it out of the one it is in.

    Reads ``epic`` (a ``PREFIX-NUMBER`` slug); empty clears it. The target
    must be an epic in the task's own workspace — across projects is the
    point, across workspaces is not, since labels, members and cycles stop
    being valid there. Routed through the diff path so the change logs a
    ``task.epic_changed`` event and refreshes peer cards over SSE.

    Returns:
        Rendered ``_epic_cell.html`` for the rail cell (plus the OOB
        activity refresh), or ``400`` on an invalid target.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    workspace = task.project.workspace
    if not workspace.epics_enabled:
        return HttpResponseBadRequest("epics are off for this workspace")
    if task.kind == Task.KIND_EPIC:
        return HttpResponseBadRequest("an epic cannot belong to another epic")
    raw = (request.POST.get("epic") or "").strip()
    if raw == "":
        epic = None
    else:
        epic = _resolve_link_target(request.user, raw)
        if epic is None or epic.kind != Task.KIND_EPIC:
            return HttpResponseBadRequest("epic not found")
        if epic.project.workspace_id != workspace.pk:
            return HttpResponseBadRequest("epic not in workspace")
    _apply_task_field_change(task, "epic", epic, request.user)
    return _inline_edit_response(
        request,
        task,
        "web/projects/_epic_cell.html",
        {
            "task": task,
            "workspace_epics": _workspace_epics(workspace, exclude_pk=task.pk),
        },
    )


def _turn_into_epic_blockers(task):
    """Return why this task cannot become an epic, or an empty list.

    The rules are the model's, stated as sentences a person can act on
    rather than as a 400.

    Args:
        task: The candidate :class:`~apps.tasks.models.Task`.

    Returns:
        A list of human-readable reasons; empty when the change is legal.
    """
    reasons = []
    if task.kind == Task.KIND_EPIC:
        reasons.append(_("This is already an epic."))
    if not task.project.workspace.epics_enabled:
        reasons.append(_("Epics are turned off for this workspace."))
    if task.parent_id is not None:
        # An epic is never a subtask, and silently promoting it would
        # change the parent's board behind someone's back.
        reasons.append(_("It is a subtask — promote it to a top-level task first."))
    return reasons


def _turn_into_task_blockers(task):
    """Return why this epic cannot go back to being a task.

    The design calls the conversion "reversible while the epic has no
    tasks from other projects", and that rule has two halves once it is
    written as something the code can check. Its tasks become subtasks
    again, so each of them has to be able to *be* a subtask of it: in the
    same project (ADR 0007) and without subtasks of its own, which the
    depth-1 rule forbids from gaining a grandparent.

    Args:
        task: The candidate :class:`~apps.tasks.models.Task`.

    Returns:
        A list of human-readable reasons; empty when the change is legal.
    """
    reasons = []
    if task.kind != Task.KIND_EPIC:
        reasons.append(_("This is not an epic."))
        return reasons
    members = list(task.epic_members().select_related("project").prefetch_related("subtasks"))
    foreign = sorted({m.project.name for m in members if m.project_id != task.project_id})
    if foreign:
        reasons.append(
            _(
                "It collects work from %(projects)s — a subtask lives in its parent's project, so that work "
                "would be orphaned."
            )
            % {"projects": ", ".join(foreign)},
        )
    deep = sorted(m.slug for m in members if m.subtasks.exists())
    if deep:
        reasons.append(
            _("%(tasks)s have subtasks of their own, and a subtask cannot have one.") % {"tasks": ", ".join(deep)},
        )
    return reasons


@login_required
def turn_into_task(request, slug_prefix, number):
    """Turn an epic back into a plain task — confirmation (GET) or the change.

    The way back, while there is one: the tasks it collected become its
    subtasks again. What the conversion dropped — deadline, size, cycle —
    does not come back, because nothing kept it; the dialog says so
    rather than pretending otherwise. The status it lands on is the one
    the epic was showing, since that is what its work actually adds up to.

    Returns:
        The confirmation modal (GET), or ``204`` with ``HX-Redirect``
        (POST).
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    blockers = _turn_into_task_blockers(task)
    members = list(task.epic_members().order_by("number")) if task.kind == Task.KIND_EPIC else []
    if request.method != "POST":
        return HttpResponse(
            render_to_string(
                "web/projects/_turn_into_task_modal.html",
                {
                    "task": task,
                    "blockers": blockers,
                    "members": members,
                    "epic_status": task.epic_status if task.kind == Task.KIND_EPIC else None,
                },
                request=request,
            ),
        )
    if blockers:
        return HttpResponseBadRequest("; ".join(str(reason) for reason in blockers))
    turn_epic_into_task(task, actor=request.user)
    response = HttpResponse(status=204)
    response["HX-Redirect"] = task_path(task)
    return response


@login_required
def turn_into_epic(request, slug_prefix, number):
    """Turn a task into an epic — confirmation (GET) or the change (POST).

    A task that outgrew itself becomes the umbrella over the work it
    spawned. This is not a flag flip, which is why it asks first: its
    subtasks become the epic's first tasks, the fields an epic derives
    are dropped, and it leaves the board for the Epics tab. The dialog
    names all three before anything happens.

    Returns:
        The confirmation modal (GET), or ``204`` with
        ``HX-Redirect`` to the new epic's page (POST).
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    blockers = _turn_into_epic_blockers(task)
    subtasks = list(task.subtasks.select_related("project").order_by("number"))
    if request.method != "POST":
        return HttpResponse(
            render_to_string(
                "web/projects/_turn_into_epic_modal.html",
                {
                    "task": task,
                    "blockers": blockers,
                    "subtasks": subtasks,
                    "comment_count": task.comments.count(),
                    "attachment_count": task.attachments.count(),
                    "loses_epic": task.epic,
                },
                request=request,
            ),
        )
    if blockers:
        return HttpResponseBadRequest("; ".join(str(reason) for reason in blockers))
    turn_task_into_epic(task, actor=request.user)
    response = HttpResponse(status=204)
    response["HX-Redirect"] = task_path(task)
    return response


@require_POST
@login_required
def set_task_project(request, slug_prefix, number):
    """Move a task (and its subtasks) to another project in the workspace.

    Reassigns ``task.project`` and allocates a fresh per-project
    ``number`` for the task and each of its subtasks — the
    ``subtask.project == parent.project`` invariant (ADR 0007) forces the
    cascade — so the user-facing slug renumbers (e.g. AUD-167 → HRW-89).
    Each moved task emits a ``task.project_changed`` activity event via
    the standard diff path, so the timeline reads the move and peer
    kanban / table surfaces refresh over SSE.

    Only top-level tasks carry a project picker; a subtask rides along
    with its parent. The target must be a project in the **task's own**
    workspace, so labels and assignee stay valid (the move never crosses
    a workspace boundary).

    Scoping to the task's workspace rather than the viewer's active one is
    load-bearing: the picker is populated from ``_workspace_projects``,
    which reads the task's workspace. Validating against the active
    workspace instead made every option in that picker fail with a bare
    404 whenever the two had drifted apart — opening a task from a
    workspace other than the active one, which All Tasks and direct links
    both do routinely.

    Returns:
        ``204`` with an ``HX-Location`` pointing at the task's new detail
        URL (its slug changed, so the page re-resolves), or ``400`` on an
        invalid / cross-workspace / subtask target.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    if task.parent_id is not None:
        return HttpResponseBadRequest("subtasks move with their parent")
    try:
        target_pk = int((request.POST.get("project_id") or "").strip())
    except (TypeError, ValueError):
        return HttpResponseBadRequest("invalid project")
    # A plain 400 rather than ``get_object_or_404``: the toast surfaces the
    # response body, and a 404 page dumped a wall of raw HTML at the user.
    target = _user_accessible_projects(request.user, task.project.workspace).filter(pk=target_pk).first()
    if target is None:
        return HttpResponseBadRequest(_("Project not available in this workspace"))
    if target.id != task.project_id:
        with transaction.atomic():
            subtasks = list(task.subtasks.select_related("project__workspace").all())
            # Reserve numbers for the parent + every subtask in one locked
            # counter step; the parent takes the lowest number so the slug
            # sequence stays readable (parent below its subtasks).
            movers = [task, *subtasks]
            numbers = target.allocate_task_numbers(len(movers))
            for mover, new_number in zip(movers, numbers):
                old = snapshot_task(mover)
                mover.project = target
                mover.number = new_number
                mover.save(update_fields=["project", "number", "updated_at"])
                emit_task_diff_events(old_state=old, task=mover, actor=request.user)
    detail_url = task_path(task)
    response = HttpResponse(status=204)
    if request.POST.get("modal") == "1":
        # Moved from the modal overlay: reload the modal body at the new
        # slug (the task's URL changed) and tell the board behind it to
        # refetch so the moved card lands in the right place.
        response["HX-Location"] = json.dumps(
            {
                "path": f"{detail_url}?modal=1",
                "target": "#modal-root",
                "swap": "innerHTML",
            },
        )
        response["HX-Trigger"] = "acta:task-moved"
    else:
        response["HX-Location"] = json.dumps(
            {
                "path": detail_url,
                "target": "#app-content",
                "select": "#app-content",
                "swap": "outerHTML show:top",
                "headers": {"HX-Boosted": "true"},
            },
        )
    return response


@require_POST
@login_required
def set_task_description(request, slug_prefix, number):
    """Inline description change; returns only the OOB activity list.

    Description is optional — an empty string is allowed (clears the
    description). No length cap beyond the model's ``TextField``. The
    delta is captured by the ``task.updated`` event under
    ``payload.changes.description`` (handled by
    :func:`build_diff_events`, which only stores the old/new lengths
    — not the full text — to keep activity payloads bounded).

    Unlike other inline edits this endpoint **does not** re-render the
    description cell. The editor (TipTap) holds the canonical text in
    the browser already — re-swapping the cell would unmount the
    editor, briefly collapse the wrapper height, and visibly scroll
    the page. The template pairs this with ``hx-swap="none"`` so the
    only swap that actually happens is the OOB-mounted activity list.
    The client-side editor JS updates its baseline after a successful
    save so a second blur with the same value doesn't re-submit.

    Args:
        request: Django request carrying a ``description`` form field.
        slug_prefix: Project slug prefix from the URL.
        number: Task number within the project.

    Returns:
        A response containing **only** the OOB-swapped activity list.
        The form's ``hx-swap="none"`` means the activity is merged in
        and the description cell DOM stays intact.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    # Empty string is valid (clears the description). No strip — the
    # editor produces canonical markdown and trailing whitespace can
    # be meaningful inside code blocks.
    new_description = request.POST.get("description", "")
    _apply_task_field_change(task, "description", new_description, request.user)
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
    return HttpResponse(activity_html)


@require_POST
@login_required
def set_task_title(request, slug_prefix, number):
    """Inline title change; returns the title-cell fragment.

    Title is required and must not exceed the model's ``max_length``
    (200). Empty / whitespace-only / overlong values 400. The title
    change is captured by the ``task.updated`` event under
    ``payload.changes.title`` (handled by :func:`build_diff_events`).

    Args:
        request: Django request carrying a ``title`` form field.
        slug_prefix: Project slug prefix from the URL.
        number: Task number within the project.

    Returns:
        Rendered ``_title_cell.html`` with the updated task.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    new_title = (request.POST.get("title") or "").strip()
    if not new_title:
        return HttpResponseBadRequest("title required")
    if len(new_title) > 200:
        return HttpResponseBadRequest("title too long")
    _apply_task_field_change(task, "title", new_title, request.user)
    response = _inline_edit_response(
        request,
        task,
        "web/projects/_title_cell.html",
        {"task": task},
    )
    topbar_html = render_to_string(
        "web/projects/_topbar_task_title.html",
        {"task": task, "hx_oob": True},
        request=request,
    )
    response.content += topbar_html.encode()
    return response


@require_POST
@login_required
def toggle_task_label(request, slug_prefix, number):
    """Atomically attach or detach a single label on the task.

    The label must belong to the task's workspace — cross-workspace
    ids are rejected with 400. The operation is run inside a
    transaction so the resulting ``task.labels_changed`` activity
    event commits together with the M2M write.

    Args:
        request: Django request carrying a ``label_id`` form field.
        slug_prefix: Project slug prefix from the URL.
        number: Task number within the project.

    Returns:
        Rendered ``_labels_cell.html`` with the updated task.
    """

    task = _get_user_task_or_404(request.user, slug_prefix, number)
    raw = (request.POST.get("label_id") or "").strip()
    try:
        label_id = int(raw)
    except (TypeError, ValueError):
        return HttpResponseBadRequest("invalid label_id")
    label = Label.objects.filter(
        workspace=task.project.workspace,
        id=label_id,
    ).first()
    if label is None:
        return HttpResponseBadRequest("label not in this workspace")
    with transaction.atomic():
        old = snapshot_task(task)
        if task.labels.filter(id=label.id).exists():
            task.labels.remove(label)
        else:
            # ``add_labels_to_tasks`` enforces exclusive-group semantics:
            # if ``label.group.is_exclusive``, sibling labels from the same
            # group are detached from this task before the attach. The
            # helper writes the M2M through table directly, which doesn't
            # invalidate Django's prefetch cache — bust it so the diff
            # below sees the fresh label set.
            add_labels_to_tasks([task.id], [label.id])
            if hasattr(task, "_prefetched_objects_cache"):
                task._prefetched_objects_cache.pop("labels", None)
        emit_task_diff_events(old_state=old, task=task, actor=request.user)
    # ``trigger_layout`` is round-tripped via a hidden input in
    # ``_labels_dropdown_inner.html``: rail uses ``"column"``, modal uses
    # ``"row"``. Without echoing it back here, every toggle would reset
    # the trigger to the default layout, jerking the chip arrangement on
    # one surface or the other.
    trigger_layout = request.POST.get("trigger_layout") or "row"
    # ``attached_label_ids`` reads from the prefetched ``task.labels.all()``
    # cache loaded by ``_user_task_qs``; ``values_list`` would bypass the
    # prefetch and issue a fresh M2M query. See Wave 2 PR-2 sweep.
    attached_label_ids = {label.id for label in task.labels.all()}
    ctx = {
        "task": task,
        "workspace_labels": _workspace_labels(task),
        "workspace_label_groups": _workspace_label_groups(task),
        "attached_label_ids": attached_label_ids,
        "trigger_layout": trigger_layout,
        # The dropdown comes back OOB on every toggle, so the suggestions
        # have to be rebuilt here too — otherwise a label just attached
        # would keep being offered.
        **_task_suggestions(task, [], attached_label_ids),
    }
    # Primary swap: the trigger contents (chips or placeholder). Keeping
    # the outer #labels-cell intact preserves the Alpine state — the
    # dropdown stays open, the search box stays focused with its query,
    # so consecutive label toggles work without reopening the picker.
    trigger_html = render_to_string(
        "web/projects/_labels_trigger.html",
        ctx,
        request=request,
    )
    # OOB: dropdown rows, so the ✓ marks update alongside the chips.
    dropdown_html = render_to_string(
        "web/projects/_labels_dropdown_inner.html",
        {**ctx, "oob": True},
        request=request,
    )
    # OOB: activity timeline.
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
    return HttpResponse(trigger_html + dropdown_html + activity_html)


@require_POST
@login_required
def set_task_assignee(request, slug_prefix, number):
    """Inline assignee change; returns the assignee cell fragment.

    Accepts an integer ``assignee_id`` form field, or an empty value to
    unassign. The user must be a member of the task's workspace —
    non-member ids return 400 rather than 404, since the request is
    against an existing task but with malformed input.

    Args:
        request: Django request carrying an ``assignee_id`` form field.
        slug_prefix: Project slug prefix from the URL.
        number: Task number within the project.

    Returns:
        Rendered ``_assignee_cell.html`` with the updated task.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    raw = (request.POST.get("assignee_id") or "").strip()
    if raw == "":
        new_assignee = None
    else:
        try:
            user_id = int(raw)
        except (TypeError, ValueError):
            return HttpResponseBadRequest("invalid assignee_id")
        new_assignee = User.objects.filter(
            workspace_memberships__workspace=task.project.workspace,
            id=user_id,
        ).first()
        if new_assignee is None:
            return HttpResponseBadRequest("user not a workspace member")
    _apply_task_field_change(task, "assignee", new_assignee, request.user)
    return _inline_edit_response(
        request,
        task,
        "web/projects/_assignee_cell.html",
        {
            "task": task,
            **task_picker_context(task),
        },
    )


def _can_edit_task_dates(user, task):
    """Whether ``user`` may change the task's start / end dates.

    Scheduling a task's timeline (start / end) is the assignee's call:
    only the current assignee may move those dates. An **unassigned** task
    is open to any workspace member (someone has to be able to plan it
    before it's picked up). The hard ``due_date`` deadline is intentionally
    not restricted — anyone can set a deadline. See the timeline / rail
    date cells.

    Args:
        user: The acting request user.
        task: The :class:`Task` being edited.

    Returns:
        ``True`` when the edit is allowed.
    """
    return task.assignee_id is None or task.assignee_id == user.id


@require_POST
@login_required
def set_task_due_date(request, slug_prefix, number):
    """Inline due-date change; returns the due-date cell fragment.

    Accepts an ISO-8601 date string (``YYYY-MM-DD``) in the ``due_date``
    form field, or an empty value to clear the deadline. Invalid formats
    are rejected with 400 — the picker only ever submits ISO dates, so
    anything else is a hand-rolled request and not worth tolerating.

    Args:
        request: Django request carrying a ``due_date`` form field.
        slug_prefix: Project slug prefix from the URL.
        number: Task number within the project.

    Returns:
        Rendered ``_due_date_cell.html`` with the updated task.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    raw = (request.POST.get("due_date") or "").strip()
    if raw == "":
        new_due_date = None
    else:
        try:
            new_due_date = datetime.date.fromisoformat(raw)
        except ValueError:
            return HttpResponseBadRequest("invalid due_date")
    _apply_task_field_change(task, "due_date", new_due_date, request.user)
    response = _inline_edit_response(
        request,
        task,
        "web/projects/_due_date_cell.html",
        {"task": task},
    )
    # Refetch the active view panel so date-driven surfaces (the timeline
    # Gantt, date-sorted / date-filtered lists) reflect the new deadline
    # without a reload — e.g. editing the deadline in the task modal redraws
    # the Gantt bar underneath it. The timeline's drag-resize hits this same
    # endpoint via raw ``fetch`` (not HTMX), so it ignores the header and
    # won't trigger a refetch loop (it redraws its bar locally instead).
    response["HX-Trigger"] = "acta:task-changed"
    return response


@require_POST
@login_required
def set_task_start_date(request, slug_prefix, number):
    """Inline start-date change; rail cell editor + timeline drag.

    Accepts ``start_date`` as an ISO-8601 date string or empty string
    (clears the field). Returns the ``_start_date_cell.html`` fragment so
    the rail picker swaps in place; the timeline drag posts the same form
    via raw ``fetch`` and simply ignores the response body.

    Args:
        request: Django request with a ``start_date`` POST field.
        slug_prefix: Project slug prefix from the URL.
        number: Task number within the project.

    Returns:
        Rendered ``_start_date_cell.html`` plus the panel-refetch trigger.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    if not _can_edit_task_dates(request.user, task):
        return HttpResponseForbidden("Only the assignee can change the start/end date.")
    raw = (request.POST.get("start_date") or "").strip()
    if raw == "":
        new_start_date = None
    else:
        try:
            new_start_date = datetime.date.fromisoformat(raw)
        except ValueError:
            return HttpResponseBadRequest("invalid start_date")
    _apply_task_field_change(task, "start_date", new_start_date, request.user)
    response = _inline_edit_response(
        request,
        task,
        "web/projects/_start_date_cell.html",
        {"task": task, "compact": request.POST.get("compact") == "1"},
    )
    # See ``set_task_due_date``: refetch date-driven panels on an HTMX edit.
    # The timeline drag posts here via raw ``fetch`` and ignores this header.
    response["HX-Trigger"] = "acta:task-changed"
    return response


@require_POST
@login_required
def set_task_end_date(request, slug_prefix, number):
    """Inline planned-finish ("End") change; rail cell editor + timeline drag.

    Accepts ``end_date`` as an ISO-8601 date string or empty string
    (clears the field). ``end_date`` drives the right edge of the timeline
    bar and is separate from the hard ``due_date`` deadline. Returns the
    ``_end_date_cell.html`` fragment; the timeline drag posts via raw
    ``fetch`` and ignores the body.

    Args:
        request: Django request with an ``end_date`` POST field.
        slug_prefix: Project slug prefix from the URL.
        number: Task number within the project.

    Returns:
        Rendered ``_end_date_cell.html`` plus the panel-refetch trigger.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    if not _can_edit_task_dates(request.user, task):
        return HttpResponseForbidden("Only the assignee can change the start/end date.")
    raw = (request.POST.get("end_date") or "").strip()
    if raw == "":
        new_end_date = None
    else:
        try:
            new_end_date = datetime.date.fromisoformat(raw)
        except ValueError:
            return HttpResponseBadRequest("invalid end_date")
    _apply_task_field_change(task, "end_date", new_end_date, request.user)
    response = _inline_edit_response(
        request,
        task,
        "web/projects/_end_date_cell.html",
        {"task": task, "compact": request.POST.get("compact") == "1"},
    )
    response["HX-Trigger"] = "acta:task-changed"
    return response


@require_POST
@login_required
def toggle_task_favourite(request, slug_prefix, number):
    """Star / unstar a task from the user's favourites.

    Mirror of ``toggle_project_favourite``: same pattern, scoped to a
    single task. Response is the freshly-rendered star button (icon
    flips in place via outerHTML OOB) plus an OOB swap of the sidebar
    favourites list so the new entry appears / disappears live in the
    rail (nested under its project, or in the Issues section when the
    project itself isn't starred).
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    user = request.user
    if user.favourite_tasks.filter(pk=task.pk).exists():
        user.favourite_tasks.remove(task)
        is_favourite = False
    else:
        user.favourite_tasks.add(task)
        is_favourite = True
    star_html = render_to_string(
        "web/projects/_task_favourite_star.html",
        {"task": task, "is_favourite": is_favourite, "oob": True},
        request=request,
    )
    sidebar_oob = render_to_string(
        "web/_sidebar_favourites_oob.html",
        {},
        request=request,
    )
    return HttpResponse(star_html + sidebar_oob)


@require_POST
@login_required
def archive_task(request, slug_prefix, number):
    """Archive (or unarchive) a task — orthogonal to status.

    Sets ``Task.archived_at`` to ``now()`` to archive, or ``None`` to
    unarchive. The task's status is untouched so unarchive restores
    the prior state. The activity event (``task.archived`` /
    ``task.unarchived``) and SSE broadcast both ride the standard diff
    path so the kanban card refresh is consistent with every other
    inline edit — see :func:`apps.tasks.events.emit_task_diff_events`.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    unarchive = request.POST.get("unarchive") == "1"
    with transaction.atomic():
        if unarchive and task.archived_at is None:
            return HttpResponseBadRequest("task is not archived")
        if not unarchive and task.archived_at is not None:
            return HttpResponseBadRequest("task is already archived")
        old_state = snapshot_task(task)
        task.archived_at = None if unarchive else timezone.now()
        task.save(update_fields=["archived_at", "updated_at"])
        emit_task_diff_events(old_state=old_state, task=task, actor=request.user)
    response = _inline_edit_response(
        request,
        task,
        "web/projects/_task_meta.html",
        {
            "task": task,
            "status_labels": Task.STATUS_LABELS,
            "priority_labels": dict(Task.PRIORITY_CHOICES),
            **task_picker_context(task),
        },
    )
    # Fire ``acta:task-changed`` so the Archive / All Tasks / project view
    # panels (whose root carries ``hx-trigger="acta:task-changed from:body"``)
    # refetch their inner — the row needs to disappear from the archive list
    # the moment it returns to active, or appear in it when archived.
    response["HX-Trigger"] = "acta:task-changed"
    return response


@require_POST
@login_required
def cancel_task(request, slug_prefix, number):
    """Cancel a task (terminal "won't do") or reopen a cancelled one.

    A discoverable one-click affordance over the status picker: cancel
    sets ``status`` to ``cancelled``; reopen (``reopen=1``) sets it back
    to ``to-do``. The change rides the standard diff path
    (:func:`emit_task_diff_events`), so it emits the same
    ``task.status_changed`` event, SSE broadcast, and notifications as
    picking the status manually — no new status semantics. Re-renders
    the whole rail so the Cancel/Reopen button flips alongside the
    status cell.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    reopen = request.POST.get("reopen") == "1"
    if reopen and task.status != Task.STATUS_CANCELLED:
        return HttpResponseBadRequest("task is not cancelled")
    if not reopen and task.status == Task.STATUS_CANCELLED:
        return HttpResponseBadRequest("task is already cancelled")
    new_status = Task.STATUS_TODO if reopen else Task.STATUS_CANCELLED
    _apply_task_field_change(task, "status", new_status, request.user)
    return _inline_edit_response(
        request,
        task,
        "web/projects/_task_meta.html",
        {
            "task": task,
            "status_labels": Task.STATUS_LABELS,
            "priority_labels": dict(Task.PRIORITY_CHOICES),
            **task_picker_context(task),
        },
    )


@require_POST
@login_required
def delete_task(request, slug_prefix, number):
    """Hard-delete a task and its subtasks, emitting ``task.deleted``.

    Mirrors the bulk-delete path (``apps.tasks.bulk._run_bulk_delete``):
    one ``task.deleted`` activity row per removed task (parent +
    cascaded subtasks), each carrying a snapshot so the timeline / audit
    survives the row deletion, then a single SSE broadcast with no
    ``card_html`` so connected boards drop the matching cards.

    The acting client's own board refetches via the ``acta:task-changed``
    event the context menu fires after this returns (SSE self-events are
    filtered out for the originator). Used by the right-click context
    menu; irreversible, so the menu gates it behind an inline confirm.

    Returns:
        ``204 No Content`` — the caller removes the row / refetches.
    """
    task = _resolve_task_preferring_active(
        _user_task_qs(request.user).prefetch_related("subtasks"), request.user, slug_prefix, number
    )
    with transaction.atomic():
        workspace = task.project.workspace
        project = task.project
        targets = [task, *task.subtasks.all()]
        events = [
            ActivityLog(
                workspace=workspace,
                project=project,
                actor=request.user,
                event_type="task.deleted",
                target_type=ActivityLog.TARGET_TASK,
                target_id=t.id,
                payload={
                    "snapshot": {
                        "title": t.title,
                        "project_id": t.project_id,
                        "number": t.number,
                        "status": t.status,
                    },
                },
            )
            for t in targets
        ]
        # Cascade delete (parent FK is on_delete=CASCADE) removes the
        # subtasks; activity rows survive since target_id is a plain int.
        Task.objects.filter(pk=task.pk).delete()
        ActivityLog.objects.bulk_create(events)
        broadcast_task_events(events, {}, request.user)
    return HttpResponse(status=204)


@login_required
def task_context_menu(request, slug_prefix, number):
    """Render the right-click context menu fragment for one task.

    Server-renders the whole menu (with every submenu's options
    pre-populated — statuses, priorities, the workspace's members /
    projects / labels) so the client just positions it at the cursor.
    Each action posts to the existing ``set_task_*`` / ``cancel_task`` /
    ``archive_task`` / ``delete_task`` endpoints; the menu fires
    ``acta:task-changed`` afterwards so the board refetches.
    """
    task = _resolve_task_preferring_active(
        _user_task_qs(request.user).select_related("reporter").prefetch_related("labels"),
        request.user,
        slug_prefix,
        number,
    )
    return HttpResponse(
        render_to_string(
            "web/projects/_task_context_menu.html",
            {
                "task": task,
                "status_labels": Task.STATUS_LABELS,
                "priority_labels": dict(Task.PRIORITY_CHOICES),
                "size_values": Task.SIZE_VALUES,
                **task_picker_context(task),
            },
            request=request,
        ),
    )


@login_required
def bulk_context_menu(request):
    """Render the bulk context-menu fragment for the current selection.

    Selection-aware right-click (and the bulk bar's Actions button) open
    this when 2+ tasks are selected. Unlike the per-task menu it isn't
    scoped to one task — its pickers come from the **active workspace**
    (members / projects / labels), and its actions post to the bulk
    endpoint (``actaBulkPatch`` / ``actaBulkDelete``) against the ids in
    the client-side selection store. The "N tasks" count is filled in
    client-side from that store.
    """
    workspace = resolve_active_workspace(request)
    members, projects, labels = [], [], []
    cycles = []
    epics = []
    milestones = []
    if workspace:
        members = list(
            WorkspaceMember.objects.filter(workspace=workspace).select_related("user").order_by("user__username"),
        )
        projects = list(Project.objects.filter(workspace=workspace).order_by("name"))
        labels = list(Label.objects.filter(workspace=workspace).order_by("position", "name"))
        label_groups_ctx = grouped_labels(workspace)
        cycles = _workspace_cycles(workspace)
        epics = _workspace_epics(workspace) if workspace.epics_enabled else []
        milestones = _workspace_milestones(workspace)
    return HttpResponse(
        render_to_string(
            "web/projects/_bulk_context_menu.html",
            {
                "epics_enabled": bool(workspace and workspace.epics_enabled),
                "workspace_epics": epics,
                "status_labels": Task.STATUS_LABELS,
                "priority_labels": dict(Task.PRIORITY_CHOICES),
                "size_values": Task.SIZE_VALUES,
                "workspace_members": members,
                "workspace_projects": projects,
                "workspace_labels": labels,
                "workspace_label_groups": label_groups_ctx,
                "workspace_cycles": cycles,
                "workspace_milestones": milestones,
            },
            request=request,
        ),
    )


def _workspace_milestones(workspace):
    """Return the open milestones a bulk action may commit work to.

    Closed ones are left out for the same reason the task rail leaves
    them out: joining a milestone someone has already closed is almost
    always a mistake. Each row carries the project ids its scope covers,
    because the menu has to say which of them can take the selection —
    a task may only join a milestone that covers its project, and a bulk
    update is all-or-nothing.

    Args:
        workspace: The active :class:`Workspace`.

    Returns:
        A list of milestones, soonest date first, each with a
        ``project_ids`` list attached.
    """
    from apps.milestones.models import Milestone

    milestones = list(
        Milestone.objects.filter(workspace=workspace, closed_at__isnull=True)
        .prefetch_related("projects")
        .order_by(
            "target_date",
            "id",
        )[:20],
    )
    for milestone in milestones:
        milestone.project_ids = [project.id for project in milestone.projects.all()]
    return milestones
