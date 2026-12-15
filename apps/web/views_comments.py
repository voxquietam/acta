"""Task comments, project-update comments and reactions."""

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.activity.models import ActivityLog
from apps.activity.services import log_event
from apps.attachments.services import categorize, create_comment_attachment
from apps.comments.models import Comment
from apps.notifications.services import notify_comment_created
from apps.projects.models import ProjectUpdate
from apps.reactions.services import TARGET_TYPES, attach_reactions, summarize_reactions, toggle_reaction
from apps.tasks.models import Task
from apps.web.views_common import _get_user_task_or_404, _is_workspace_admin
from apps.web.views_task_detail import (
    _build_timeline,
    _can_modify_any_comment,
    _comment_owner,
    _get_user_comment_or_404,
    _inline_edit_response,
    _render_any_comment_card,
)


@require_POST
@login_required
def post_comment(request, slug_prefix, number):
    """Create a comment (or one-level reply) on the task.

    Reads a Markdown ``body`` and an optional ``parent`` (a top-level
    comment id on the same task). Top-level comments use the inline-edit
    response (new card appended to the timeline + OOB timeline refresh);
    replies append surgically into the parent card's reply list, leaving
    other in-progress inputs untouched. Either way a ``comment.created``
    activity event fires and :func:`notify_comment_created` fans out —
    a reply notifies exactly like a top-level comment, plus the parent
    comment's author.

    Args:
        request: Django request carrying ``body`` + optional ``parent``.
        slug_prefix: Project slug prefix from the URL.
        number: Task number within the project.

    Returns:
        Rendered ``_comment.html`` (top-level, via the inline-edit
        response) or ``_comment_reply.html`` (reply), 400 on an empty
        body / bad parent, or 404 for a foreign / missing task.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    body = (request.POST.get("body") or "").strip()
    files = request.FILES.getlist("file")
    if not body and not files:
        return HttpResponseBadRequest("body or file required")
    parent = None
    parent_raw = (request.GET.get("parent") or request.POST.get("parent") or "").strip()
    if parent_raw:
        if not parent_raw.isdigit():
            return HttpResponseBadRequest("invalid parent")
        parent = task.comments.filter(parent__isnull=True, pk=int(parent_raw)).first()
        if parent is None:
            return HttpResponseBadRequest("invalid parent")
    # Validate every file up front so a bad upload never leaves a
    # half-created comment or an orphaned blob on disk.
    try:
        for upload in files:
            categorize(upload)
    except ValidationError as exc:
        return HttpResponseBadRequest("; ".join(exc.messages))
    with transaction.atomic():
        comment = Comment.objects.create(task=task, author=request.user, parent=parent, body=body)
        for upload in files:
            create_comment_attachment(comment=comment, uploader=request.user, uploaded_file=upload)
        log_event(
            workspace=task.project.workspace,
            project=task.project,
            actor=request.user,
            event_type="comment.created",
            target_type=ActivityLog.TARGET_COMMENT,
            target_id=comment.id,
            payload={"task_id": task.id, "body_preview": body[:120]},
        )
    notify_comment_created(comment=comment, actor=request.user)
    comment.reaction_summary = []
    comment.can_modify = True
    if parent is not None:
        return HttpResponse(render_to_string("web/projects/_comment_reply.html", {"comment": comment}, request=request))
    return _inline_edit_response(
        request,
        task,
        "web/projects/_comment.html",
        {"comment": comment},
    )


@login_required
def comment_reply_form(request, slug_prefix, number, comment_id):
    """Render the lazy TipTap reply composer for one task comment.

    Loaded on demand via ``hx-get`` when the user clicks "Reply", so the
    page doesn't carry a live TipTap editor per comment (they're heavy).
    The returned fragment is mounted by the editor bundle's
    ``htmx:afterSwap`` hook.

    Args:
        request: The current request.
        slug_prefix: Project slug prefix from the URL.
        number: Task number within the project.
        comment_id: PK of the top-level comment being replied to.

    Returns:
        Rendered ``_comment_reply_form.html``, or 404 for a foreign /
        missing task or a non-top-level / foreign parent comment.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    parent = get_object_or_404(task.comments, parent__isnull=True, pk=comment_id)
    return HttpResponse(
        render_to_string(
            "web/projects/_comment_reply_form.html",
            {"task": task, "parent": parent},
            request=request,
        ),
    )


@login_required
def comment_fragment(request, comment_id):
    """Re-render one comment's card (the edit Cancel path), either owner."""
    comment = _get_user_comment_or_404(request.user, comment_id)
    return _render_any_comment_card(request, comment)


@login_required
def comment_edit_form(request, comment_id):
    """Render the inline TipTap edit composer for one comment (either owner).

    Loaded via ``hx-get`` when the author / a workspace admin clicks Edit;
    it replaces the comment's body region in place. Owner-aware mention +
    image-upload endpoints and the card id are passed to the template.

    Returns:
        Rendered ``_comment_edit_form.html``, 403 if not permitted, or 404
        for a foreign / missing comment.
    """
    comment = _get_user_comment_or_404(request.user, comment_id)
    if not _can_modify_any_comment(request.user, comment):
        raise PermissionDenied()
    _workspace, project, kind = _comment_owner(comment)
    if kind == "meeting":
        # Same TipTap edit form as task / update comments, minus the
        # project-scoped mention / inline-image data attrs (a meeting may
        # have no project). ``scope`` namespaces the card id (page vs the
        # edit modal) and rides along on save / cancel so the refreshed card
        # lands in the right thread copy.
        scope = "m" if request.GET.get("scope") == "m" else "page"
        return HttpResponse(
            render_to_string(
                "web/projects/_comment_edit_form.html",
                {"comment": comment, "card_id": f"meeting-comment-{scope}-{comment.id}", "scope": scope},
                request=request,
            ),
        )
    mention_url = reverse("web:mention_search", kwargs={"slug_prefix": project.slug_prefix})
    if kind == "task":
        image_url = reverse(
            "web:upload_task_inline_image",
            kwargs={"slug_prefix": project.slug_prefix, "number": comment.task.number},
        )
        card_id = f"comment-{comment.id}"
    else:
        image_url = reverse("web:upload_project_inline_image", kwargs={"slug_prefix": project.slug_prefix})
        card_id = f"update-comment-{comment.id}"
    return HttpResponse(
        render_to_string(
            "web/projects/_comment_edit_form.html",
            {"comment": comment, "mention_url": mention_url, "image_url": image_url, "card_id": card_id},
            request=request,
        ),
    )


@require_POST
@login_required
def edit_comment(request, comment_id):
    """Save an edit to a comment and return its refreshed card (either owner).

    Allowed for the author or a workspace admin/owner. Task comments emit a
    ``comment.edited`` activity event (kept in the audit log, filtered from
    the visible timeline); project-update comments don't (updates are off
    the activity log). Body required.

    Returns:
        The refreshed comment card, 400 on empty body, 403 if not
        permitted, or 404 for a foreign / missing comment.
    """
    comment = _get_user_comment_or_404(request.user, comment_id)
    if not _can_modify_any_comment(request.user, comment):
        raise PermissionDenied()
    body = (request.POST.get("body") or "").strip()
    if not body:
        return HttpResponseBadRequest("body required")
    comment.body = body
    comment.save(update_fields=["body", "updated_at"])
    workspace, project, kind = _comment_owner(comment)
    if kind == "task":
        log_event(
            workspace=workspace,
            project=project,
            actor=request.user,
            event_type="comment.edited",
            target_type=ActivityLog.TARGET_COMMENT,
            target_id=comment.id,
            payload={"task_id": comment.task_id},
        )
    return _render_any_comment_card(request, comment)


@require_POST
@login_required
def delete_comment(request, comment_id):
    """Delete a comment (either owner); allowed for the author or a ws admin.

    Task comments emit ``comment.deleted`` and return the OOB timeline
    refresh (the card vanishes from the re-rendered timeline + a deleted
    marker appears). Project-update comments are off the activity log, so
    deletion just removes the card (an empty response swapped into it).
    Replies cascade with their parent.

    Returns:
        The OOB timeline fragment (task) or an empty response (update),
        403 if not permitted, or 404 for a foreign / missing comment.
    """
    comment = _get_user_comment_or_404(request.user, comment_id)
    if not _can_modify_any_comment(request.user, comment):
        raise PermissionDenied()
    workspace, project, kind = _comment_owner(comment)
    if kind == "task":
        task = comment.task
        deleted_id = comment.id
        # Keep the original post time so the timeline can slot the "deleted
        # a comment" marker where the comment used to sit, not at "now".
        original_created_at = comment.created_at.isoformat()
        comment.delete()
        log_event(
            workspace=workspace,
            project=project,
            actor=request.user,
            event_type="comment.deleted",
            target_type=ActivityLog.TARGET_COMMENT,
            target_id=deleted_id,
            payload={"task_id": task.id, "comment_created_at": original_created_at},
        )
        return HttpResponse(
            render_to_string(
                "web/projects/_activity_oob.html",
                {
                    "task": task,
                    "timeline": _build_timeline(task, request.user.id),
                    "status_labels": Task.STATUS_LABELS,
                    "priority_labels": dict(Task.PRIORITY_CHOICES),
                },
                request=request,
            ),
        )
    comment.delete()
    return HttpResponse("")


@require_POST
@login_required
def post_update_comment(request, pk):
    """Create a comment (or one-level reply) on a project update.

    Reads a Markdown ``body`` and an optional ``parent`` (a top-level
    comment id). Returns just the new node so HTMX appends it without
    disturbing other in-progress inputs: a whole thread card for a
    top-level comment, or a single reply block for a reply. Posted from
    both the inbox Updates preview and the project overview.

    Args:
        request: Django request carrying ``body`` + optional ``parent``.
        pk: Project update primary key.

    Returns:
        Rendered ``_update_comment.html`` (new card) or
        ``_update_comment_reply.html`` (new reply), 400 on an empty body
        / bad parent, or 404 for a foreign / missing update.
    """
    update = get_object_or_404(
        ProjectUpdate.objects.filter(project__workspace__memberships__user=request.user).select_related("project"),
        pk=pk,
    )
    body = (request.POST.get("body") or "").strip()
    if not body:
        return HttpResponseBadRequest("body required")
    parent = None
    parent_raw = (request.GET.get("parent") or request.POST.get("parent") or "").strip()
    if parent_raw:
        if not parent_raw.isdigit():
            return HttpResponseBadRequest("invalid parent")
        parent = Comment.objects.filter(project_update=update, parent__isnull=True, pk=int(parent_raw)).first()
        if parent is None:
            return HttpResponseBadRequest("invalid parent")
    comment = Comment.objects.create(project_update=update, author=request.user, parent=parent, body=body)
    comment.reaction_summary = []
    comment.can_modify = True
    template = "web/projects/_update_comment_reply.html" if parent else "web/projects/_update_comment.html"
    return HttpResponse(render_to_string(template, {"comment": comment}, request=request))


def _get_reaction_target_or_404(user, target_type, target_id):
    """Resolve a reaction target, scoped to the user's workspaces.

    Args:
        user: The acting :class:`User`.
        target_type: One of ``task`` / ``comment`` / ``update``.
        target_id: Primary key of the target.

    Returns:
        The target model instance — a :class:`Task`, :class:`Comment`, or
        :class:`ProjectUpdate` the user can see.

    Raises:
        Http404: If the target is missing or lives in another workspace.
    """
    if target_type == "task":
        qs = Task.objects.filter(project__workspace__memberships__user=user)
    elif target_type == "comment":
        qs = Comment.objects.filter(
            Q(task__project__workspace__memberships__user=user)
            | Q(project_update__project__workspace__memberships__user=user)
            | Q(meeting__workspace__memberships__user=user),
        )
    else:
        qs = ProjectUpdate.objects.filter(project__workspace__memberships__user=user)
    return get_object_or_404(qs, pk=target_id)


@require_POST
@login_required
def toggle_reaction_view(request, target_type, target_id):
    """Toggle the current user's emoji reaction on a task / comment / update.

    Reads an ``emoji`` form field and flips the reaction (add if absent,
    remove if present). Returns the freshly rendered reaction bar for the
    target so HTMX can swap it in place.

    Args:
        request: Django request carrying the ``emoji`` form field.
        target_type: One of ``task`` / ``comment`` / ``update``.
        target_id: Primary key of the target.

    Returns:
        Rendered ``web/_reaction_bar.html`` for the target, 400 on an
        unknown target type or empty / oversized emoji, or 404 for a
        foreign / missing target.
    """
    target_field = TARGET_TYPES.get(target_type)
    if target_field is None:
        return HttpResponseBadRequest("invalid target type")
    emoji = (request.POST.get("emoji") or "").strip()
    if not emoji or len(emoji) > 64:
        return HttpResponseBadRequest("invalid emoji")
    target = _get_reaction_target_or_404(request.user, target_type, target_id)
    toggle_reaction(user=request.user, target_field=target_field, target=target, emoji=emoji)
    reactions = summarize_reactions(
        target_field=target_field,
        ids=[target.id],
        user_id=request.user.id,
    ).get(target.id, [])
    return HttpResponse(
        render_to_string(
            "web/_reaction_bar.html",
            {
                "target_type": target_type,
                "target_id": target.id,
                "reactions": reactions,
                "can_react": True,
            },
            request=request,
        ),
    )


def _attach_update_reactions(updates, user_id):
    """Attach update-level ``reaction_summary`` to each project update.

    One query for the whole batch. Use for any list of updates whose own
    reaction bar will render (the inbox preview card, the overview card).

    Args:
        updates: Iterable of :class:`ProjectUpdate`.
        user_id: The viewer's id (highlights their own reactions).

    Returns:
        The materialized list of updates, each carrying ``reaction_summary``.
    """
    return attach_reactions(objs=updates, target_field="project_update", user_id=user_id)


def _attach_update_thread_reactions(update, user_id):
    """Decorate one update's comment thread with reactions + ``can_modify``.

    Attaches ``reaction_summary`` (one reaction query for the whole thread)
    and ``can_modify`` (author or workspace admin — drives the edit/delete
    affordances) to every top-level comment and reply the thread renders.
    Relies on ``ProjectUpdate.top_level_comments`` being cached +
    reply-prefetched so the decorated objects are the exact ones the
    template re-reads.

    Args:
        update: The :class:`ProjectUpdate` whose thread is being shown.
        user_id: The viewer's id.
    """
    comments = []
    for comment in update.top_level_comments:
        comments.append(comment)
        comments.extend(comment.replies.all())
    user_is_admin = _is_workspace_admin(user_id, update.project.workspace_id)
    for comment in comments:
        comment.can_modify = user_is_admin or comment.author_id == user_id
    attach_reactions(objs=comments, target_field="comment", user_id=user_id)
