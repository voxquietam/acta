"""Undo everything an agent session changed, as far as the log allows.

The activity log of a session is read back to front into a plan of
inverse changes:

* a task the agent created is archived (not deleted — the person can
  restore it if the agent was right after all);
* a field the agent changed goes back to the value it had before the
  session's first change to it — but only if it still holds the value
  the session left. If someone changed it since, that later change wins
  and the field is reported as skipped;
* labels the agent added are removed and labels it removed come back,
  under the same rule;
* comments the agent posted are deleted, edits go back to the previous
  body, deleted comments are posted again;
* links the agent added are removed and links it removed come back.

What the log cannot reverse (a hard-deleted task, an epic conversion, a
project move, milestone or project edits) is listed as skipped with the
reason, so the person sees exactly what stayed. The plan is computed the
same way for the preview and for the real run, and the run writes its
own activity rows under the person who pressed Undo.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop

from apps.activity.models import ActivityLog

from .models import AgentSession
from .services import broadcast_session_changed

#: Event type → (task attribute, payload "from" key, payload "to" key, kind).
_FIELD_EVENTS = {
    "task.status_changed": ("status", "from", "to", "str"),
    "task.priority_changed": ("priority", "from", "to", "int"),
    "task.assigned": ("assignee_id", "from_user_id", "to_user_id", "fk"),
    "task.due_changed": ("due_date", "from", "to", "date"),
    "task.start_changed": ("start_date", "from", "to", "date"),
    "task.end_changed": ("end_date", "from", "to", "date"),
    "task.parent_changed": ("parent_id", "from_task_id", "to_task_id", "fk"),
    "task.epic_changed": ("epic_id", "from_task_id", "to_task_id", "fk"),
    "task.milestone_changed": ("milestone_id", "from_milestone_id", "to_milestone_id", "fk"),
    "task.cycle_changed": ("cycle_id", "from_cycle_id", "to_cycle_id", "fk"),
}

#: Events that change nothing a revert has to put back.
_INERT_EVENTS: set[str] = set()

_SKIP_REASONS = {
    "task.deleted": gettext_noop("The task was deleted; deleted tasks cannot be brought back."),
    "task.turned_into_epic": gettext_noop("Turning a task into an epic is not undone automatically."),
    "task.turned_into_task": gettext_noop("Turning an epic into a task is not undone automatically."),
    "task.project_changed": gettext_noop("Moving a task to another project is not undone automatically."),
}


@dataclass
class RevertStep:
    """One inverse change, or one change that will be left as it is.

    Attributes:
        label: What it is, for the person ("ACTA-12 status").
        description: What the revert does, or why it does not.
        apply: Callable that performs it, ``None`` for a skipped step.
    """

    label: str
    description: str
    apply: Any = None


@dataclass
class RevertPlan:
    """Everything a revert of one session would do."""

    steps: list[RevertStep] = field(default_factory=list)
    skipped: list[RevertStep] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        """Return the plan without callables, for a JSON or template context.

        Returns:
            ``{steps: [{label, description}], skipped: [...]}``.
        """
        return {
            "steps": [{"label": s.label, "description": s.description} for s in self.steps],
            "skipped": [{"label": s.label, "description": s.description} for s in self.skipped],
        }


def _coerce(kind: str, value):
    """Turn a payload value into what the task attribute holds.

    Args:
        kind: ``str``, ``int``, ``fk``, ``date`` or ``json``.
        value: The JSON value.

    Returns:
        The attribute value.
    """
    if value is None:
        return None
    if kind == "date":
        return date.fromisoformat(value)
    if kind in ("int", "fk"):
        return int(value)
    return value


def _fk_exists(attribute: str, pk) -> bool:
    """Return whether the row a foreign key would point back to still exists.

    Args:
        attribute: The task attribute (``assignee_id``, ``milestone_id``...).
        pk: The id, or ``None`` (always fine).

    Returns:
        ``True`` when it can be pointed at.
    """
    if pk is None:
        return True
    from apps.accounts.models import User
    from apps.cycles.models import Cycle
    from apps.milestones.models import Milestone
    from apps.tasks.models import Task

    model = {
        "assignee_id": User,
        "parent_id": Task,
        "epic_id": Task,
        "milestone_id": Milestone,
        "cycle_id": Cycle,
    }[attribute]
    return model.objects.filter(pk=pk).exists()


def build_plan(session: AgentSession, user) -> RevertPlan:
    """Work out what undoing ``session`` would do.

    Args:
        session: The session to undo.
        user: The person who would run it (comment deletes and edits
            check their rights when applied).

    Returns:
        The plan; nothing is changed.
    """
    from apps.tasks.models import Task

    plan = RevertPlan()
    rows = list(session.activity.order_by("created_at", "id"))
    task_ids = {row.target_id for row in rows if row.target_type == ActivityLog.TARGET_TASK}
    tasks = {
        task.id: task
        for task in Task.objects.filter(pk__in=task_ids)
        .select_related("project__workspace", "cycle", "milestone")
        .prefetch_related("labels")
    }
    created = [row.target_id for row in rows if row.event_type == "task.created"]

    for task_id in created:
        task = tasks.get(task_id)
        if task is None:
            continue
        if task.archived_at is not None:
            continue
        plan.steps.append(
            RevertStep(
                label=task.slug,
                description=_("Archive the task the agent created: %(title)s") % {"title": task.title},
                apply=lambda task=task: _archive(task, user),
            ),
        )

    per_task: dict[int, list[ActivityLog]] = {}
    for row in rows:
        if row.target_type == ActivityLog.TARGET_TASK and row.target_id not in created:
            per_task.setdefault(row.target_id, []).append(row)
    for task_id, events in per_task.items():
        task = tasks.get(task_id)
        if task is None:
            plan.skipped.append(
                RevertStep(label=f"#{task_id}", description=_("The task no longer exists.")),
            )
            continue
        _plan_task(plan, task, events, user)

    _plan_comments(plan, [row for row in rows if row.target_type == ActivityLog.TARGET_COMMENT], user)

    handled = {ActivityLog.TARGET_TASK, ActivityLog.TARGET_COMMENT}
    for row in rows:
        if row.target_type not in handled:
            plan.skipped.append(
                RevertStep(
                    label=row.event_type,
                    description=_("Changes to %(kind)s are not undone automatically.") % {"kind": row.target_type},
                ),
            )
    return plan


@dataclass
class _TaskChanges:
    """What one session did to one task, netted over its activity rows."""

    first: dict[str, Any] = field(default_factory=dict)
    last: dict[str, Any] = field(default_factory=dict)
    kinds: dict[str, str] = field(default_factory=dict)
    labels_added: set[int] = field(default_factory=set)
    labels_removed: set[int] = field(default_factory=set)
    archived_first: bool | None = None
    links: list[ActivityLog] = field(default_factory=list)

    def record(self, attribute: str, before: Any, after: Any, kind: str) -> None:
        """Note one field change: the first ``before`` and the last ``after`` win.

        Args:
            attribute: Model attribute name.
            before: Value before this change.
            after: Value after this change.
            kind: Coercion kind for :func:`_coerce`.
        """
        self.first.setdefault(attribute, before)
        self.last[attribute] = after
        self.kinds[attribute] = kind

    def net_labels(self, added: list[int], removed: list[int]) -> None:
        """Fold one labels event in, cancelling an add against a later remove.

        Args:
            added: Label ids the event added.
            removed: Label ids the event removed.
        """
        for label_id in added:
            if label_id in self.labels_removed:
                self.labels_removed.discard(label_id)
            else:
                self.labels_added.add(label_id)
        for label_id in removed:
            if label_id in self.labels_added:
                self.labels_added.discard(label_id)
            else:
                self.labels_removed.add(label_id)


def _record_task_update(plan: RevertPlan, task, changes: _TaskChanges, payload: dict) -> None:
    """Fold a ``task.updated`` row (title, size, description, spec) into ``changes``.

    Args:
        plan: The plan, for a description whose earlier text is unknown.
        task: The task.
        changes: The collector.
        payload: The row's payload.
    """
    for name, change in (payload.get("changes") or {}).items():
        if name in ("title", "size"):
            changes.record(name, change.get("old"), change.get("new"), "int" if name == "size" else "str")
        elif name in ("plan", "done_criteria"):
            changes.record(name, change.get("old") or [], change.get("new") or [], "json")
        elif name == "description":
            if "old" not in change:
                plan.skipped.append(
                    RevertStep(
                        label=f"{task.slug} {_('description')}",
                        description=_("The earlier text was not recorded."),
                    ),
                )
                continue
            changes.record("description", change["old"], change["new"], "str")


def _collect_task_changes(plan: RevertPlan, task, events: list[ActivityLog]) -> _TaskChanges:
    """Net the session's rows about one task; list what cannot be undone.

    Args:
        plan: The plan, for skipped rows.
        task: The task.
        events: The session's rows about it, oldest first.

    Returns:
        The netted changes.
    """
    changes = _TaskChanges()
    for event in events:
        payload = event.payload or {}
        event_type = event.event_type
        if event_type in _FIELD_EVENTS:
            attribute, from_key, to_key, kind = _FIELD_EVENTS[event_type]
            changes.record(attribute, payload.get(from_key), payload.get(to_key), kind)
        elif event_type == "task.updated":
            _record_task_update(plan, task, changes, payload)
        elif event_type == "task.labels_changed":
            changes.net_labels(payload.get("added_ids") or [], payload.get("removed_ids") or [])
        elif event_type in ("task.archived", "task.unarchived"):
            if changes.archived_first is None:
                changes.archived_first = event_type == "task.archived"
        elif event_type in ("task.link_added", "task.link_removed"):
            changes.links.append(event)
        elif event_type in _SKIP_REASONS:
            plan.skipped.append(RevertStep(label=task.slug, description=_(_SKIP_REASONS[event_type])))
        elif event_type not in _INERT_EVENTS and event_type != "comment.created":
            plan.skipped.append(
                RevertStep(
                    label=f"{task.slug} {event_type}",
                    description=_("This kind of change is not undone automatically."),
                ),
            )
    return changes


def _plan_task(plan: RevertPlan, task, events: list[ActivityLog], user) -> None:
    """Add the inverse changes for one existing task to ``plan``.

    Args:
        plan: The plan being built.
        task: The task, labels prefetched.
        events: The session's rows about it, oldest first.
        user: The person running the revert.
    """
    changes = _collect_task_changes(plan, task, events)
    first, last, kinds = changes.first, changes.last, changes.kinds
    labels_added, labels_removed = changes.labels_added, changes.labels_removed
    archived_first, links = changes.archived_first, changes.links

    fields: dict[str, Any] = {}
    described: list[str] = []
    for attribute, before in first.items():
        kind = kinds[attribute]
        after = _coerce(kind, last[attribute])
        current = getattr(task, attribute)
        name = attribute.removesuffix("_id")
        if current != after:
            plan.skipped.append(
                RevertStep(
                    label=f"{task.slug} {name}",
                    description=_("Changed again after the agent; the later value stays."),
                ),
            )
            continue
        target = _coerce(kind, before)
        if kind == "fk" and not _fk_exists(attribute, target):
            plan.skipped.append(
                RevertStep(label=f"{task.slug} {name}", description=_("The earlier value no longer exists.")),
            )
            continue
        fields[attribute] = target
        described.append(name)

    if archived_first is not None:
        if archived_first and task.archived_at is not None:
            fields["archived_at"] = None
            described.append(_("restore from archive"))
        elif not archived_first and task.archived_at is None:
            fields["archived_at"] = timezone.now()
            described.append(_("archive again"))

    current_labels = {label.id for label in task.labels.all()}
    remove = sorted(labels_added & current_labels)
    add = sorted(labels_removed - current_labels)
    if add:
        from apps.labels.models import Label

        add = list(Label.objects.filter(pk__in=add).values_list("pk", flat=True))
    if remove or add:
        described.append(_("labels"))

    if fields or remove or add:
        plan.steps.append(
            RevertStep(
                label=task.slug,
                description=_("Put back: %(fields)s") % {"fields": ", ".join(described)},
                apply=lambda task=task, fields=fields, add=add, remove=remove: _restore_task(
                    task,
                    user,
                    fields,
                    add,
                    remove,
                ),
            ),
        )

    for event in reversed(links):
        _plan_link(plan, task, event, user)


def _plan_link(plan: RevertPlan, task, event: ActivityLog, user) -> None:
    """Add the inverse of one link change to ``plan``.

    Args:
        plan: The plan being built.
        task: The task the link hangs off.
        event: ``task.link_added`` or ``task.link_removed``.
        user: The person running the revert.
    """
    from apps.mcp.tools import write
    from apps.tasks.models import Task

    payload = event.payload or {}
    other = None
    if payload.get("target_id"):
        other = Task.objects.filter(pk=payload["target_id"]).select_related("project").first()
    label = f"{task.slug} ↔ {payload.get('target_slug', '?')}"
    if other is None:
        plan.skipped.append(RevertStep(label=label, description=_("The other task is gone or was not recorded.")))
        return
    kind = payload.get("kind")
    if event.event_type == "task.link_added":
        handler, description = write.task_unlink, _("Remove the %(kind)s link the agent added") % {"kind": kind}
    else:
        handler, description = write.task_link, _("Restore the %(kind)s link the agent removed") % {"kind": kind}
    plan.steps.append(
        RevertStep(
            label=label,
            description=description,
            apply=lambda: handler(user, {"slug": task.slug, "target_slug": other.slug, "kind": kind}),
        ),
    )


def _plan_comments(plan: RevertPlan, rows: list[ActivityLog], user) -> None:
    """Add the inverse of the session's comment changes to ``plan``.

    Args:
        plan: The plan being built.
        rows: The session's comment rows, oldest first.
        user: The person running the revert.
    """
    from apps.comments.models import Comment
    from apps.mcp.tools import write

    created = {row.target_id for row in rows if row.event_type == "comment.created"}
    existing = {c.id: c for c in Comment.objects.filter(pk__in={row.target_id for row in rows})}
    for row in reversed(rows):
        payload = row.payload or {}
        if row.event_type == "comment.created":
            if row.target_id in existing:
                plan.steps.append(
                    RevertStep(
                        label=_("Comment #%(id)s") % {"id": row.target_id},
                        description=_("Delete the comment the agent posted"),
                        apply=lambda cid=row.target_id: write.comment_delete(user, {"id": cid}),
                    ),
                )
        elif row.event_type == "comment.edited" and row.target_id not in created:
            comment = existing.get(row.target_id)
            if comment is None or "old_body" not in payload:
                continue
            if comment.body != payload.get("new_body"):
                plan.skipped.append(
                    RevertStep(
                        label=_("Comment #%(id)s") % {"id": row.target_id},
                        description=_("Edited again after the agent; the later text stays."),
                    ),
                )
                continue
            plan.steps.append(
                RevertStep(
                    label=_("Comment #%(id)s") % {"id": row.target_id},
                    description=_("Put back the text from before the agent's edit"),
                    apply=lambda cid=row.target_id, body=payload["old_body"]: write.comment_update(
                        user,
                        {"id": cid, "body": body},
                    ),
                ),
            )
        elif row.event_type == "comment.deleted" and row.target_id not in created:
            snapshot = payload.get("deleted")
            if not snapshot:
                plan.skipped.append(
                    RevertStep(
                        label=_("Comment #%(id)s") % {"id": row.target_id},
                        description=_("The deleted text was not recorded."),
                    ),
                )
                continue
            plan.steps.append(
                RevertStep(
                    label=_("Comment #%(id)s") % {"id": row.target_id},
                    description=_("Post the deleted comment again"),
                    apply=lambda snapshot=snapshot, task_id=payload.get("task_id"): _repost_comment(
                        snapshot,
                        task_id,
                        user,
                    ),
                ),
            )


def _archive(task, user) -> None:
    """Archive a task the agent created.

    Args:
        task: The task.
        user: The person running the revert.
    """
    from apps.tasks.services import apply_task_changes

    apply_task_changes(task, actor=user, fields={"archived_at": timezone.now()})


def _restore_task(task, user, fields, add, remove) -> None:
    """Put a task's fields and labels back.

    Args:
        task: The task.
        user: The person running the revert.
        fields: Attribute → value to restore.
        add: Label ids to add back.
        remove: Label ids to take off.
    """
    from apps.tasks.services import apply_task_changes

    apply_task_changes(task, actor=user, fields=fields, labels_add=add, labels_remove=remove)


def _repost_comment(snapshot: dict, task_id, user) -> None:
    """Post a comment the agent deleted again, under its original author.

    Args:
        snapshot: ``{body, author_id, parent_id}`` from the delete event.
        task_id: The task it was on.
        user: The person running the revert, logged as the actor.
    """
    from apps.activity.services import log_event
    from apps.comments.models import Comment
    from apps.tasks.models import Task

    task = Task.objects.select_related("project__workspace").filter(pk=task_id).first()
    if task is None:
        return
    parent_id = snapshot.get("parent_id")
    if parent_id and not Comment.objects.filter(pk=parent_id).exists():
        parent_id = None
    comment = Comment.objects.create(
        task=task,
        author_id=snapshot.get("author_id") or user.id,
        parent_id=parent_id,
        body=snapshot.get("body") or "",
    )
    log_event(
        workspace=task.project.workspace,
        project=task.project,
        actor=user,
        event_type="comment.created",
        target_type=ActivityLog.TARGET_COMMENT,
        target_id=comment.id,
        payload={"task_id": task.id, "body_preview": comment.body[:120]},
    )


def can_revert(user, session: AgentSession) -> bool:
    """Return whether ``user`` may undo ``session``.

    The person the agent worked for may, and so may an admin of the
    session's workspace.

    Args:
        user: The person.
        session: The session.

    Returns:
        ``True`` when allowed.
    """
    from apps.workspaces.models import WorkspaceMember

    if session.user_id == user.id:
        return True
    if session.workspace_id is None:
        return False
    return WorkspaceMember.objects.filter(
        user=user,
        workspace_id=session.workspace_id,
        role__in=[
            WorkspaceMember.OWNER,
            WorkspaceMember.ADMIN,
        ],
    ).exists()


def revert_session(session: AgentSession, user) -> RevertPlan:
    """Undo ``session`` now, all or nothing.

    Args:
        session: The session.
        user: The person pressing Undo.

    Returns:
        The plan that was carried out.

    Raises:
        PermissionError: When ``user`` may not undo it.
        ValueError: When it was already undone or is still running.
    """
    if not can_revert(user, session):
        raise PermissionError(_("Only the person the agent worked for, or an admin, can undo this session."))
    if session.reverted_at is not None:
        raise ValueError(_("This session was already undone."))
    with transaction.atomic():
        locked = AgentSession.objects.select_for_update().get(pk=session.pk)
        if locked.reverted_at is not None:
            raise ValueError(_("This session was already undone."))
        plan = build_plan(locked, user)
        for step in plan.steps:
            step.apply()
        if locked.status == AgentSession.STATUS_RUNNING:
            locked.status = AgentSession.STATUS_CANCELLED
            locked.finished_at = timezone.now()
        locked.reverted_at = timezone.now()
        locked.reverted_by = user
        locked.save(update_fields=["status", "finished_at", "reverted_at", "reverted_by"])
        broadcast_session_changed(locked.pk)
    session.refresh_from_db()
    return plan
