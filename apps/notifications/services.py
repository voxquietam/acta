from __future__ import annotations

import logging
import re
from typing import Any, Iterable

from django.db import transaction
from django.utils import timezone

from .models import Notification

logger = logging.getLogger(__name__)

_COMMENT_PREVIEW_CHARS = 280


def _truncate_preview(body: str | None) -> str:
    """Cap a comment/update body for the stored preview, flagging truncation.

    Appends an ellipsis when the body exceeds :data:`_COMMENT_PREVIEW_CHARS`
    so every surface (inbox, Telegram) shows that the snippet was cut rather
    than ending mid-sentence with no signal.

    ``Notification.preview`` is **write-once**: this snippet is captured at
    notification creation (the task title / description or the comment body
    at that moment) and never re-denormalised. A later edit to the source
    leaves the inbox row's preview stale by design — re-denormalising would
    require an extra event listener and a polling mechanism, and the user
    interaction model (inbox is a record, not a live view) makes the drift
    acceptable. Wave 2 C7 §F1.

    Args:
        body: The raw comment / update markdown body.

    Returns:
        The body unchanged when short enough, else the capped body plus ``…``.
    """
    body = body or ""
    if len(body) <= _COMMENT_PREVIEW_CHARS:
        return body
    return body[:_COMMENT_PREVIEW_CHARS].rstrip() + "…"


# Mention tokens are stored in Markdown as ``[@username](mention:<id>)``.
# Fan-out reads the user id straight from the token — no HTML parse.
_MENTION_TOKEN_RE = re.compile(r"\(mention:(\d+)\)")

_TASK_EVENT_KINDS = {
    "task.assigned": Notification.Kind.ASSIGNED,
    "task.status_changed": Notification.Kind.STATUS_CHANGE,
    "task.priority_changed": Notification.Kind.PRIORITY_CHANGE,
    "task.due_changed": Notification.Kind.DUE,
}


def notify(
    *,
    recipient_id: int | None,
    actor,
    kind: str,
    workspace_id: int,
    task=None,
    comment=None,
    activity=None,
    project_update=None,
    meeting=None,
    preview: str = "",
    payload: dict[str, Any] | None = None,
    include_actor: bool = False,
) -> Notification | None:
    """Create one inbox notification, suppressing self-notifications.

    The single writer for :class:`apps.notifications.models.Notification`,
    mirroring the role :func:`apps.activity.services.log_event` plays for
    the activity log. Never notifies the actor about their own action —
    the same self-exclusion the SSE stream applies (ADR 0015/0017).

    Args:
        recipient_id: User id to deliver to. ``None`` is a no-op.
        actor: The :class:`User` who triggered the event, or ``None`` for
            system events.
        kind: One of :class:`Notification.Kind`.
        workspace_id: Workspace the notification is scoped to.
        task: The target :class:`Task`, if any.
        comment: The triggering :class:`Comment`, if any.
        activity: The source :class:`ActivityLog` row, if any.
        project_update: The target :class:`ProjectUpdate`, if any.
        preview: Denormalized snippet for the inbox list.
        payload: Event-specific JSON details (status diff, tint, etc.).
        include_actor: When True, deliver even if the recipient is the actor
            (broadcasts like announcements want the sender to keep a copy).

    Returns:
        The created :class:`Notification`, or ``None`` when the row was
        suppressed (no recipient, or recipient is the actor).
    """
    if recipient_id is None:
        return None
    actor_id = actor.id if actor is not None else None
    if not include_actor and actor_id is not None and recipient_id == actor_id:
        return None
    notification = Notification.objects.create(
        recipient_id=recipient_id,
        actor=actor,
        workspace_id=workspace_id,
        kind=kind,
        task=task,
        comment=comment,
        activity=activity,
        project_update=project_update,
        meeting=meeting,
        preview=preview or "",
        payload=payload or {},
    )
    _broadcast_notification(notification)
    _mirror_to_telegram(notification)
    return notification


def _mirror_to_telegram(notification) -> None:
    """Fan a notification out to the recipient's Telegram chat, on commit.

    Hand-off to the django-q worker via :func:`django_q.tasks.async_task`
    so the network round-trip to ``api.telegram.org`` (synchronous, up to
    5 s per send in :mod:`apps.telegram.client`) never blocks the web
    request that triggered it. Without this, a project-level write that
    fans out to N recipients on a slow Telegram link stalled the HTTP
    response for N × 5 s — the activity log committed instantly but the
    browser sat with the loading spinner running until the last DM
    settled.

    Deferred to ``transaction.on_commit`` so a rolled-back transaction
    never enqueues a phantom DM. The worker re-loads the notification
    by id (avoids pickling stale model state) and runs the delivery
    under its own DB connection.
    """

    def _enqueue():
        from django_q.tasks import async_task

        async_task(
            "apps.notifications.services._deliver_telegram",
            notification.id,
        )

    transaction.on_commit(_enqueue)


def _deliver_telegram(notification_id: int) -> None:
    """django-q worker entry — re-loads + delivers a single notification.

    Top-level (not a closure) so django-q can resolve the dotted path.
    Best-effort: if the notification or its account has gone away
    between enqueue and pickup (rare — workspace member removal, account
    unlink), the lookup raises and the worker logs it; the web request
    that scheduled the send has long since returned.
    """
    from apps.notifications.models import Notification
    from apps.telegram.services import notify_via_telegram

    try:
        notification = Notification.objects.get(pk=notification_id)
    except Notification.DoesNotExist:
        return
    notify_via_telegram(notification)


def _unread_count(recipient_id: int) -> int:
    """Return the recipient's active unread count for their active workspace.

    Scoped to the recipient's ``active_workspace`` and excludes
    ``PROJECT_UPDATE`` — matching the Notifications tab and the sidebar
    badge (see ``apps.web.views_inbox._inbox_base_qs`` /
    ``apps.web.context.workspace_nav``) so the live SSE badge stays
    consistent with a page reload. A notification for a workspace the
    recipient isn't currently in won't bump their badge.

    Args:
        recipient_id: The recipient user id.

    Returns:
        Count of non-archived, unread notifications in the recipient's
        active workspace (excluding project updates).
    """
    from django.contrib.auth import get_user_model

    active_id = get_user_model().objects.filter(pk=recipient_id).values_list("active_workspace_id", flat=True).first()
    return (
        Notification.objects.filter(
            recipient_id=recipient_id,
            archived_at__isnull=True,
            is_read=False,
            workspace_id=active_id,
        )
        .exclude(kind=Notification.Kind.PROJECT_UPDATE)
        .count()
    )


def _broadcast_notification(notification: Notification) -> None:
    """Push a ``notification.created`` event to the recipient's SSE channel.

    Queued on ``transaction.on_commit`` so a rolled-back request never
    emits a phantom notification. The payload carries pre-rendered row +
    badge HTML so the browser updates the inbox and the sidebar badge
    with no extra round-trips (mirrors ``broadcast_task_events``). The
    per-user ``user-<id>`` channel is private — only the recipient may
    read it (see ``apps.workspaces.sse.WorkspaceChannelManager``), so no
    self-filter is needed: notifications never reach their own actor.

    Args:
        notification: The freshly created :class:`Notification`.
    """
    recipient_id = notification.recipient_id
    pk = notification.pk

    def _send() -> None:
        from django.template.loader import render_to_string

        import django_eventstream

        row = (
            Notification.objects.select_related("task__project", "actor", "comment", "project_update__project")
            .filter(pk=pk)
            .first()
        )
        if row is None:
            # Notification was deleted between persistence and the post-commit
            # callback (e.g. test teardown or a concurrent admin action).
            # Silent skip is correct — there is no recipient to broadcast to —
            # but the log line surfaces the path so it stays distinguishable
            # from a normal no-broadcast outcome in operational logs.
            logger.debug(
                "notification.broadcast.skip pk=%s recipient=%s row deleted before broadcast", pk, recipient_id
            )
            return
        unread = _unread_count(recipient_id)
        payload = {
            "kind": row.kind,
            "workspace_id": row.workspace_id,
            "unread": unread,
            "row_html": render_to_string("web/_notification_row.html", {"n": row}),
            "badge_html": render_to_string("web/_inbox_badge.html", {"inbox_unread": unread}),
        }
        django_eventstream.send_event(f"user-{recipient_id}", "notification.created", payload)

    transaction.on_commit(_send)


def notify_for_task_diff(*, events: Iterable, task, actor) -> None:
    """Fan a task's diff events out to per-user inbox notifications.

    Called from :func:`apps.tasks.events.emit_task_diff_events`, the one
    path every single-task edit (web inline edit, DRF viewset, MCP
    tools) funnels through. Only the watched kinds in
    ``_TASK_EVENT_KINDS`` produce notifications; the rest (labels, due,
    parent, text edits) are intentionally skipped — see ADR 0021.

    Recipients:
        * ``task.assigned`` → both the new assignee (``to_user_id``) and
          the previous one (``from_user_id``) — the latter so a person
          learns a task was taken off their plate. The actor is still
          dropped by :func:`notify`'s self-suppression.
        * ``task.status_changed`` / ``task.priority_changed`` /
          ``task.due_changed`` → the task's current assignee and reporter.

    Args:
        events: The persisted :class:`ActivityLog` rows for this diff.
        task: The :class:`Task` after mutation. ``assignee_id`` /
            ``reporter_id`` are read without extra queries.
        actor: The :class:`User` who made the change.
    """
    involved = {task.assignee_id, task.reporter_id}
    involved.discard(None)
    for event in events:
        kind = _TASK_EVENT_KINDS.get(event.event_type)
        if kind is None:
            continue
        if event.event_type == "task.assigned":
            payload = event.payload or {}
            recipients = {payload.get("to_user_id"), payload.get("from_user_id")}
            recipients.discard(None)
            # The new assignee benefits from the task's description, not its
            # title (the title is already shown next to the task link).
            preview = _truncate_preview(task.description)
        else:
            recipients = set(involved)
            preview = task.title
        for recipient_id in recipients:
            notify(
                recipient_id=recipient_id,
                actor=actor,
                kind=kind,
                workspace_id=event.workspace_id,
                task=task,
                activity=event,
                preview=preview,
                payload=event.payload or {},
            )


def notify_task_created(*, task, actor) -> None:
    """Notify the assignee when a task is created already assigned to them.

    Task creation only emits a ``task.created`` activity event, which is
    not a watched diff kind — so a task spun up with an assignee in the
    create modal never reached :func:`notify_for_task_diff`. This closes
    that gap: the new assignee gets the same ``ASSIGNED`` notification a
    re-assignment would produce. The creator assigning the task to
    themselves is self-suppressed by :func:`notify` as usual.

    Args:
        task: The freshly created :class:`Task` (``assignee_id`` /
            ``project`` read without extra queries).
        actor: The :class:`User` who created the task.
    """
    if not task.assignee_id:
        return
    notify(
        recipient_id=task.assignee_id,
        actor=actor,
        kind=Notification.Kind.ASSIGNED,
        workspace_id=task.project.workspace_id,
        task=task,
        preview=_truncate_preview(task.description),
    )


def parse_mentioned_user_ids(text: str | None) -> set[int]:
    """Return the user ids referenced by ``mention:`` tokens in Markdown.

    Args:
        text: Markdown source (comment body / task description).

    Returns:
        A set of user ids. Empty for falsy input. Membership is *not*
        validated here — :func:`notify_mentions` does that.
    """
    if not text:
        return set()
    return {int(m) for m in _MENTION_TOKEN_RE.findall(text)}


def notify_mentions(*, user_ids, actor, task, workspace_id, preview, comment=None) -> set[int]:
    """Send ``MENTION`` notifications to workspace members among ``user_ids``.

    Non-members are dropped (a mention can only reach someone who can see
    the task) and the actor is dropped by :func:`notify`'s self-rule.

    Args:
        user_ids: Candidate recipient ids parsed from the text.
        actor: The :class:`User` who wrote the mention.
        task: The :class:`Task` the mention lives on.
        workspace_id: Workspace the task belongs to.
        preview: Denormalized snippet for the inbox row.
        comment: The :class:`Comment` carrying the mention, if any.

    Returns:
        The set of user ids actually notified (validated members), so the
        comment fan-out can avoid sending them a duplicate ``COMMENT``.
    """
    if not user_ids:
        return set()
    from apps.workspaces.models import WorkspaceMember

    valid = set(
        WorkspaceMember.objects.filter(workspace_id=workspace_id, user_id__in=user_ids).values_list(
            "user_id", flat=True
        )
    )
    for recipient_id in valid:
        notify(
            recipient_id=recipient_id,
            actor=actor,
            kind=Notification.Kind.MENTION,
            workspace_id=workspace_id,
            task=task,
            comment=comment,
            preview=preview,
        )
    return valid


def notify_description_mentions(*, old_text, new_text, task, actor) -> None:
    """Notify users newly @-mentioned in a task description edit.

    Diffs the mention tokens so re-saving a description (or editing an
    unrelated field) never re-pings someone already mentioned.

    Args:
        old_text: Description Markdown before the edit.
        new_text: Description Markdown after the edit.
        task: The :class:`Task` (``project.workspace_id`` read without a
            query when ``project__workspace`` is select-related).
        actor: The :class:`User` who edited the description.
    """
    added = parse_mentioned_user_ids(new_text) - parse_mentioned_user_ids(old_text)
    if not added:
        return
    notify_mentions(
        user_ids=added,
        actor=actor,
        task=task,
        workspace_id=task.project.workspace_id,
        preview=task.title,
    )


def notify_comment_created(*, comment, actor) -> None:
    """Fan a new comment out to mentions, then assignee + reporter (+ parent author).

    Called right after the ``comment.created`` activity event at every
    surface that posts comments (web, DRF, MCP). ``@``-mentions in the
    body get a ``MENTION`` notification first; the assignee / reporter —
    and, when the comment is a reply, the parent comment's author — get a
    ``COMMENT`` notification, minus anyone already mentioned (so a
    mentioned recipient gets the higher-signal mention, not a duplicate).

    Args:
        comment: The freshly created :class:`Comment`.
        actor: The :class:`User` who wrote the comment.
    """
    task = comment.task
    workspace_id = task.project.workspace_id
    preview = _truncate_preview(comment.body)

    mentioned = notify_mentions(
        user_ids=parse_mentioned_user_ids(comment.body),
        actor=actor,
        task=task,
        workspace_id=workspace_id,
        preview=preview,
        comment=comment,
    )

    involved = {task.assignee_id, task.reporter_id}
    if comment.parent_id is not None:
        involved.add(comment.parent.author_id)
    involved.discard(None)
    involved -= mentioned
    for recipient_id in involved:
        notify(
            recipient_id=recipient_id,
            actor=actor,
            kind=Notification.Kind.COMMENT,
            workspace_id=workspace_id,
            task=task,
            comment=comment,
            preview=preview,
        )


def notify_project_update_created(*, update, actor, members_only: bool = False) -> None:
    """Fan a new project status update out to its audience.

    Called right after a :class:`apps.projects.models.ProjectUpdate` is
    created. Audience defaults to every workspace member (the same set
    that sees the update in the inbox Updates tab); when the project
    has ``notify_members_only=True`` the fan-out narrows to its
    ``members`` M2M plus the ``lead``. The author is dropped by
    :func:`notify`'s self-suppression either way.

    Args:
        update: The freshly created ``ProjectUpdate``.
        actor: The :class:`User` who posted it, or ``None`` when Acta's AI
            wrote it.
        members_only: Narrow the audience to members and lead whatever the
            project says. The AI round-ups pass it: every active project
            posts on the same Friday, and the whole workspace getting one
            ping per project would bury the inbox.
    """
    from apps.workspaces.models import WorkspaceMember

    project = update.project
    workspace_id = project.workspace_id
    preview = _truncate_preview(update.body)
    if project.notify_members_only or members_only:
        # Project-scoped: members + lead. ``set`` collapses overlap (lead
        # is often also in members) so we don't double-notify.
        recipient_ids = set(project.members.values_list("pk", flat=True))
        if project.lead_id:
            recipient_ids.add(project.lead_id)
    else:
        recipient_ids = set(
            WorkspaceMember.objects.filter(workspace_id=workspace_id).values_list("user_id", flat=True),
        )
    for recipient_id in recipient_ids:
        notify(
            recipient_id=recipient_id,
            actor=actor,
            kind=Notification.Kind.PROJECT_UPDATE,
            workspace_id=workspace_id,
            project_update=update,
            preview=preview,
        )


def notify_meeting_created(*, meeting, actor, recipient_ids=None) -> None:
    """Notify a meeting's participants that a call was logged.

    Delivers a ``MEETING`` notification (and its Telegram fan-out) to each
    participant; the actor is dropped by :func:`notify`'s self-suppression.
    ``recipient_ids`` narrows the audience — used on edit to notify only the
    participants newly added since the last save. When omitted, every current
    participant is notified (the create path).

    Args:
        meeting: The :class:`apps.meetings.models.Meeting`.
        actor: The :class:`User` who logged / edited it.
        recipient_ids: Optional explicit set of participant user ids to
            notify; defaults to all current participants.
    """
    if recipient_ids is None:
        recipient_ids = set(meeting.participants.values_list("pk", flat=True))
    preview = _truncate_preview(meeting.title)
    for recipient_id in recipient_ids:
        notify(
            recipient_id=recipient_id,
            actor=actor,
            kind=Notification.Kind.MEETING,
            workspace_id=meeting.workspace_id,
            meeting=meeting,
            preview=preview,
            payload={"happened_at": meeting.happened_at.isoformat()},
        )


def notify_announcement(*, workspace_id, actor, title, body) -> int:
    """Broadcast an announcement to every member of a workspace.

    Creates one ``ANNOUNCEMENT`` notification per member; the author is
    dropped by :func:`notify`'s self-suppression. Announcements are always
    force-mirrored to Telegram for linked members (no sender opt-out and not
    mutable per-kind) — see :func:`apps.telegram.services.notify_via_telegram`.

    Args:
        workspace_id: Target workspace whose members receive the broadcast.
        actor: The user sending the announcement.
        title: Short subject line, shown bold / as the Telegram headline.
        body: Markdown body of the announcement.

    Returns:
        Count of notifications created (members minus the author).
    """
    from apps.workspaces.models import WorkspaceMember

    payload = {"title": title}
    preview = _truncate_preview(body)
    member_ids = WorkspaceMember.objects.filter(workspace_id=workspace_id).values_list("user_id", flat=True)
    count = 0
    for recipient_id in member_ids:
        notification = notify(
            recipient_id=recipient_id,
            actor=actor,
            kind=Notification.Kind.ANNOUNCEMENT,
            workspace_id=workspace_id,
            preview=preview,
            payload=payload,
            include_actor=True,
        )
        if notification is None:
            continue
        count += 1
        if recipient_id == actor.id:
            # The sender keeps a copy as a record, but it's not an alert for
            # them — pre-read it so it doesn't sit in their unread badge.
            Notification.objects.filter(pk=notification.pk).update(is_read=True, read_at=timezone.now())
    return count
