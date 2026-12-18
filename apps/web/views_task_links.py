"""Task links (blocks / blocked by / related), link search and mentions."""

from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.ai import switch as ai_switch
from apps.labels.models import Label
from apps.projects.models import Project
from apps.tasks import similarity
from apps.tasks.events import broadcast_link_change
from apps.tasks.models import Task
from apps.tasks.search import search_tasks
from apps.web.views_common import _get_user_project_or_404, _get_user_task_or_404, _user_task_qs
from apps.web.views_task_detail import _build_timeline
from apps.workspaces.models import WorkspaceMember

User = get_user_model()


_LINK_KINDS = {"blocks", "blocked_by", "related"}


def _resolve_link_target(user, raw_slug):
    """Resolve a ``PREFIX-NUMBER`` slug to a Task in the user's workspaces.

    Returns ``None`` when the slug is malformed or points at a task
    the user can't see — callers turn that into a 400.
    """
    raw = (raw_slug or "").strip().upper()
    try:
        prefix, num = raw.rsplit("-", 1)
        num_int = int(num)
    except (ValueError, AttributeError):
        return None
    return _user_task_qs(user).filter(project__slug_prefix=prefix, number=num_int).first()


def _links_panel_response(request, task):
    """Render the links panel partial + OOB activity timeline."""
    panel = render_to_string(
        "web/projects/_links_panel.html",
        {"task": task, "status_labels": Task.STATUS_LABELS},
        request=request,
    )
    activity = render_to_string(
        "web/projects/_activity_oob.html",
        {
            "task": task,
            "timeline": _build_timeline(task, request.user.id),
            "status_labels": Task.STATUS_LABELS,
            "priority_labels": dict(Task.PRIORITY_CHOICES),
        },
        request=request,
    )
    return HttpResponse(panel + activity)


@login_required
def task_links_fragment(request, slug_prefix, number):
    """Re-render the links panel for a live refresh.

    Used when a link changes outside the panel's own add / remove forms —
    e.g. "Create task from comment" links the new task server-side, then
    fires ``acta:link-changed`` so the panel (which listens for it)
    refetches and shows the freshly linked task without a page reload.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    return _links_panel_response(request, task)


@login_required
@login_required
def similar_tasks_hint(request):
    """Answer the create dialog's "does this already exist?" as a fragment.

    Driven by the title field on every pause in typing, so it is a GET,
    it is cheap, and it fails quietly: an unreachable embedding host or a
    deployment with none configured both render nothing, which is also
    the empty state. Nothing here can block a create — the model ranks,
    the person decides.

    Scoped to the whole workspace rather than the chosen project,
    because a duplicate is most often filed in the project next door.
    """
    title = (request.GET.get("title") or "").strip()
    if len(title) < 4:
        return HttpResponse("")

    project = (
        Project.objects.filter(
            slug_prefix=(request.GET.get("project") or "").strip(),
            workspace__memberships__user=request.user,
        )
        .select_related("workspace")
        .first()
    )
    if project is None:
        return HttpResponse("")

    # One lookup serves both answers: the three closest tasks to show, and
    # — from the closer end of the same list — who usually takes work like
    # this. Asking twice would mean two trips to the embedding host on
    # every pause in typing.
    found = similarity.neighbours_of_text(
        title,
        workspace_id=project.workspace_id,
        limit=12,
        min_score=similarity.HINT_MIN_SCORE,
    )
    by_id = {
        task.pk: task
        for task in _user_task_qs(request.user)
        .filter(pk__in=[task_id for task_id, _ in found])
        .select_related("project__workspace")
    }
    matches = [{"task": by_id[task_id], "score": score} for task_id, score in found if task_id in by_id][:3]
    people = User.objects.filter(
        pk__in=[user_id for user_id, _ in similarity.assignees_of(found)],
        workspace_memberships__workspace_id=project.workspace_id,
    ).distinct()
    # Scoped to the workspace for the same reason the people are: the
    # picker below only offers this workspace's labels, so suggesting
    # another's would be an unusable chip.
    labels = Label.objects.filter(
        pk__in=[label_id for label_id, _ in similarity.labels_of(found)],
        workspace_id=project.workspace_id,
    )
    ai_on = ai_switch.enabled_for(project.workspace) and ai_switch.feature_on(request.user, "create")
    return render(
        request,
        "web/_similar_tasks_hint.html",
        {
            "matches": matches,
            "suggested_assignees": list(people),
            "suggested_labels": list(labels),
            "ai_on": ai_on,
            "ai_query": urlencode([("m", match["task"].slug) for match in matches]) if ai_on else "",
        },
    )


def task_link_search(request, slug_prefix, number):
    """Typeahead search for the link-target picker.

    Returns workspace tasks (excluding this task and already-linked ones),
    ranked by relevance then recency. Matching rules live in
    :mod:`apps.tasks.search` and are shared with the meeting task picker.

    With an empty query the picker used to show nothing at all, which
    left the person to guess what might be worth linking. It now answers
    with the tasks that read like this one — the same semantic search the
    create dialog uses — flagged ``suggested`` so the dropdown can label
    them. Typing anything goes back to ordinary matching, and a
    deployment without an embedding host simply sees the old emptiness.

    Optional ``status`` filter narrows by task status. JSON payload feeds
    the Alpine autocomplete in the links panel.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    q = (request.GET.get("q") or "").strip()
    status = (request.GET.get("status") or "").strip()

    # Already-linked tasks shouldn't show up as add candidates.
    linked_ids = set(task.blocks.values_list("id", flat=True))
    linked_ids |= set(task.blocked_by.values_list("id", flat=True))
    linked_ids |= set(task.related.values_list("id", flat=True))
    linked_ids.add(task.pk)

    # Epics are not offered as link targets: membership has its own
    # field, and two ways to say one relationship is how a graph becomes
    # unreadable. See ADR 0036.
    qs = (
        _user_task_qs(request.user)
        .work()
        .filter(project__workspace_id=task.project.workspace_id)
        .exclude(pk__in=linked_ids)
        .select_related("project", "assignee")
    )
    if status in Task.STATUS_VALUES:
        qs = qs.filter(status=status)

    suggested = False
    if q:
        found = search_tasks(qs, q)
    else:
        neighbours = similarity.neighbours_of_task(task, limit=6)
        by_id = {row.pk: row for row in qs.filter(pk__in=[task_id for task_id, _ in neighbours])}
        found = [by_id[task_id] for task_id, _ in neighbours if task_id in by_id]
        suggested = bool(found)

    results = []
    for t in found:
        assignee = None
        if t.assignee_id:
            assignee = {
                "username": t.assignee.username,
                "initial": t.assignee.display_name[:1].upper(),
                "avatar_color": t.assignee.avatar_color,
                "avatar_url": (
                    reverse("accounts:serve_avatar", kwargs={"user_id": t.assignee_id})
                    + f"?v={t.assignee.avatar_version}"
                    if t.assignee.avatar
                    else None
                ),
            }
        results.append(
            {
                "slug": t.slug,
                "title": t.title,
                "status": t.status,
                "project": t.project.name,
                "assignee": assignee,
            }
        )
    return JsonResponse({"results": results, "suggested": suggested})


@login_required
def mention_search(request, slug_prefix):
    """Combined ``@``-mention typeahead: workspace members + tasks.

    Feeds the editor's ``@``-picker with two sections — **Users** (matched
    by username / first / last name) and **Issues** (by title or
    ``PREFIX-NUMBER`` slug). With ``?id=<n>`` it returns a single member
    card for the chip hover popover; with ``?task_id=<n>`` it returns a
    task card (status / priority / assignee / due / labels). All results
    are scoped to the project's workspace.
    """
    from django.db.models import Q

    project = _get_user_project_or_404(request.user, slug_prefix)
    workspace_id = project.workspace_id

    card_id = (request.GET.get("id") or "").strip()
    if card_id:
        member = (
            WorkspaceMember.objects.filter(workspace_id=workspace_id, user_id=card_id).select_related("user").first()
        )
        if member is None:
            return JsonResponse({"user": None}, status=404)
        u = member.user
        return JsonResponse(
            {"user": {"id": u.id, "username": u.username, "name": u.display_name, "avatar_color": u.avatar_color}}
        )

    task_card_id = (request.GET.get("task_id") or "").strip()
    if task_card_id:
        t = (
            Task.objects.filter(project__workspace_id=workspace_id, id=task_card_id)
            .select_related("project", "assignee")
            .prefetch_related("labels")
            .first()
        )
        if t is None:
            return JsonResponse({"task": None}, status=404)
        assignee = None
        if t.assignee_id:
            assignee = {
                "name": t.assignee.display_name,
                "initial": t.assignee.display_name[:1].upper(),
                "avatar_color": t.assignee.avatar_color,
            }
        return JsonResponse(
            {
                "task": {
                    "slug": t.slug,
                    "title": t.title,
                    "status": t.status,
                    "status_label": str(Task.STATUS_LABELS.get(t.status, t.status)),
                    "priority": t.priority,
                    "priority_label": str(dict(Task.PRIORITY_CHOICES).get(t.priority, "")),
                    "assignee": assignee,
                    "due_date": t.due_date.isoformat() if t.due_date else None,
                    "labels": [{"name": label.name, "color": label.color} for label in t.labels.all()],
                }
            }
        )

    q = (request.GET.get("q") or "").strip()

    members = WorkspaceMember.objects.filter(workspace_id=workspace_id).select_related("user")
    if q:
        members = members.filter(
            Q(user__username__icontains=q) | Q(user__first_name__icontains=q) | Q(user__last_name__icontains=q)
        )
    users = [
        {
            "id": m.user_id,
            "username": m.user.username,
            "name": m.user.display_name,
            "avatar_color": m.user.avatar_color,
        }
        for m in members.order_by("user__username")[:6]
    ]

    task_qs = Task.objects.filter(
        project__workspace_id=workspace_id,
        project__workspace__memberships__user=request.user,
        archived_at__isnull=True,
    ).select_related("project")
    if q:
        match = Q(title__icontains=q)
        upper = q.upper()
        if "-" in upper:
            prefix, _, num = upper.rpartition("-")
            if num.isdigit():
                match |= Q(project__slug_prefix=prefix, number=int(num))
        elif q.isdigit():
            match |= Q(number=int(q))
        task_qs = task_qs.filter(match)
    tasks = [
        {"id": t.id, "slug": t.slug, "title": t.title, "status": t.status} for t in task_qs.order_by("-updated_at")[:6]
    ]

    return JsonResponse({"users": users, "tasks": tasks})


def _apply_one_link(task, kind, target, actor):
    """Apply one ``kind`` link from ``task`` to ``target`` + broadcast it.

    Returns ``(True, None)`` on success or ``(False, error_message)`` when
    the target is missing / self / cross-workspace / would create a direct
    reciprocal block. Caller decides whether to surface the error (single
    add) or skip it (batch add).
    """
    if target is None:
        return False, "target not found"
    if target.pk == task.pk:
        return False, "a task cannot link to itself"
    if target.project.workspace_id != task.project.workspace_id:
        return False, "target is in a different workspace"
    if kind == "related":
        task.related.add(target)
    elif kind == "blocks":
        # Reject direct reciprocal: if target already blocks task, adding
        # task-blocks-target makes a 2-cycle.
        if task.blocked_by.filter(pk=target.pk).exists():
            return False, "that would create a circular block"
        task.blocks.add(target)
    else:  # blocked_by — the reverse direction
        if task.blocks.filter(pk=target.pk).exists():
            return False, "that would create a circular block"
        target.blocks.add(task)
    broadcast_link_change(
        task=task,
        target=target,
        event_type="task.link_added",
        payload={"kind": kind, "target_slug": target.slug, "target_title": target.title},
        actor=actor,
    )
    return True, None


@require_POST
@login_required
def add_task_link(request, slug_prefix, number):
    """Add one or more dependency / relation links from this task to others.

    Form fields: ``kind`` (blocks / blocked_by / related) + one or more
    ``target`` slugs (the picker submits several for a multi-select add).
    Each target is validated (same workspace, not self, no direct reciprocal
    block) and emits a ``task.link_added`` event. A single invalid target
    returns 400 with the reason (backwards compatible); in a batch the
    invalid ones are skipped and the valid links still land.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    kind = (request.POST.get("kind") or "").strip()
    if kind not in _LINK_KINDS:
        return HttpResponseBadRequest("invalid kind")
    targets = [t for t in request.POST.getlist("target") if t and t.strip()]
    if not targets:
        return HttpResponseBadRequest("target not found")

    with transaction.atomic():
        if len(targets) == 1:
            ok, error = _apply_one_link(
                task,
                kind,
                _resolve_link_target(request.user, targets[0]),
                request.user,
            )
            if not ok:
                return HttpResponseBadRequest(error)
        else:
            for raw in targets:
                _apply_one_link(task, kind, _resolve_link_target(request.user, raw), request.user)
    return _links_panel_response(request, task)


@require_POST
@login_required
def remove_task_link(request, slug_prefix, number):
    """Remove a dependency / relation link.

    Form fields: ``kind`` + ``target_id`` (the linked task's pk). The
    inverse of :func:`add_task_link` — symmetric for ``related``,
    directional for ``blocks`` / ``blocked_by``.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    kind = (request.POST.get("kind") or "").strip()
    if kind not in _LINK_KINDS:
        return HttpResponseBadRequest("invalid kind")
    try:
        target_id = int(request.POST.get("target_id") or "")
    except (TypeError, ValueError):
        return HttpResponseBadRequest("invalid target_id")
    target = _user_task_qs(request.user).filter(pk=target_id).first()
    if target is None:
        return HttpResponseBadRequest("target not found")

    with transaction.atomic():
        if kind == "related":
            task.related.remove(target)
        elif kind == "blocks":
            task.blocks.remove(target)
        else:  # blocked_by
            target.blocks.remove(task)
        broadcast_link_change(
            task=task,
            target=target,
            event_type="task.link_removed",
            payload={"kind": kind, "target_slug": target.slug, "target_title": target.title},
            actor=request.user,
        )
    return _links_panel_response(request, task)


@require_POST
@login_required
def graph_add_link(request):
    """Link two tasks from the relationship graph, answering in JSON.

    The board speaks task ids rather than slugs (its payload carries them),
    and it needs the new edge back as data so it can redraw without
    refetching the whole panel — which is why this is not
    :func:`add_task_link`, whose answer is the task detail's links panel.

    Form fields: ``source`` and ``target`` task ids plus ``kind``
    (blocks / blocked_by / related). Validation, the activity event and the
    SSE broadcast are all :func:`_apply_one_link`'s, so a link made here is
    indistinguishable from one made on a task page.

    Returns:
        ``{"ok": true, "edge": {...}}`` with the edge in the payload's own
        shape — source above target, ``blocked_by`` already flipped — or
        400 with ``{"ok": false, "error": "..."}``.
    """
    kind = (request.POST.get("kind") or "").strip()
    if kind not in _LINK_KINDS:
        return HttpResponseBadRequest("invalid kind")

    def _task(field):
        """Resolve one id field to a task the user may see."""
        try:
            pk = int(request.POST.get(field) or "")
        except (TypeError, ValueError):
            return None
        return _user_task_qs(request.user).filter(pk=pk).first()

    source = _task("source")
    if source is None:
        return JsonResponse({"ok": False, "error": "source not found"}, status=400)

    with transaction.atomic():
        ok, error = _apply_one_link(source, kind, _task("target"), request.user)
    if not ok:
        return JsonResponse({"ok": False, "error": error}, status=400)

    target_id = int(request.POST["target"])
    edge = (
        {"source": target_id, "target": source.pk, "kind": "blocks"}
        if kind == "blocked_by"
        else {"source": source.pk, "target": target_id, "kind": kind}
    )
    return JsonResponse({"ok": True, "edge": edge})
