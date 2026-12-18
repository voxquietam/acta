"""Write MCP tools for Acta — create / update / archive / comment.

Every mutation routes through Django models (and :class:`TaskSerializer`
where applicable) so MCP-driven writes obey the exact same validation
gates the web UI does — workspace membership, assignee-must-be-an-active-
member, subtask-depth-1. The one deliberate divergence: missing labels
in ``label_names`` are auto-created (workspace-scoped, deterministic
palette colour) instead of rejected, so the LLM doesn't get stuck in a
"call acta_label_create then retry" loop.
"""

from __future__ import annotations

import datetime
from typing import Any, Callable

from mcp.types import Tool

from apps.accounts.models import User
from apps.mcp.tools._shared import (
    FakeRequest,
    as_cleared,
    is_workspace_admin,
    resolve_milestone,
    resolve_project,
    resolve_task,
    resolve_user_reference,
    serialize_milestone,
    serialize_task_summary,
    user_workspace_ids,
)

# Palette LLM-driven label auto-creation picks from. Hash-of-name keeps
# the same name landing on the same colour across runs (deterministic
# colouring beats a random walk that varies per call). Sourced from the
# design tokens but kept inline so labels stay visually distinct from
# the status/priority dot palette.
_LABEL_AUTO_PALETTE = [
    "#a855f7",
    "#3b82f6",
    "#10b981",
    "#f59e0b",
    "#ef4444",
    "#ec4899",
    "#06b6d4",
    "#84cc16",
]


# Sentinel for "argument absent" — distinct from ``None`` which means an
# explicit clear (move the task to the backlog).
_UNSET: Any = object()


def _resolve_cycle_arg(workspace, value):
    """Resolve a ``cycle`` MCP argument to a Cycle row or ``None``.

    Accepts a cycle **number** (1-based, within the task's workspace),
    the strings ``"current"`` / ``"active"`` for the workspace's active
    cycle, or ``None`` / ``"backlog"`` / ``"none"`` to clear the cycle
    (move to backlog). Materializes the rolling windows first so the
    current + next cycle resolve.

    Args:
        workspace: The task's :class:`Workspace`.
        value: The raw ``cycle`` argument from the LLM.

    Returns:
        The matching :class:`~apps.cycles.models.Cycle`, or ``None`` to
        clear.

    Raises:
        ValueError: If cadence is off, the number is unknown, or the
            value is otherwise unparseable.
    """
    from apps.cycles.models import Cycle
    from apps.cycles.services import current_cycle, ensure_cycles

    if value is None or (isinstance(value, str) and value.strip().lower() in ("", "backlog", "none", "null")):
        return None
    if not workspace.cycle_config()["enabled"]:
        raise ValueError("Cycles are not enabled for this workspace.")
    ensure_cycles(workspace)
    if isinstance(value, str) and value.strip().lower() in ("current", "active"):
        active = current_cycle(workspace)
        if active is None:
            raise ValueError("This workspace has no active cycle right now.")
        return active
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("cycle must be a cycle number, 'current', or null.") from exc
    try:
        return workspace.cycles.get(number=number)
    except Cycle.DoesNotExist as exc:
        raise ValueError(f"No cycle #{number} in this workspace.") from exc


def _auto_label_color(name: str) -> str:
    """Pick a stable palette colour for an auto-created label.

    ``hash(name) % len(palette)`` would do, but Python's ``hash()`` is
    randomised between processes — labels created in one server run
    would change colour after a restart. ``sum(ord(c))`` is stable
    across processes and cheap.
    """
    return _LABEL_AUTO_PALETTE[sum(ord(c) for c in name) % len(_LABEL_AUTO_PALETTE)]


def _resolve_or_create_labels(workspace, names):
    """Find labels by name in ``workspace``; create any that don't exist.

    Returns the list of ``Label`` rows (existing + newly minted). Uses
    ``get_or_create`` so two concurrent MCP calls naming the same new
    label can't race past the ``UniqueConstraint(workspace, name)``.

    Args:
        workspace: The :class:`Workspace` that owns the labels.
        names: A list of label name strings as given by the LLM.

    Returns:
        list[Label]: All resolved labels, in the order ``names`` was given.
    """
    from apps.labels.models import Label

    resolved: list = []
    for raw in names:
        name = (raw or "").strip()
        if not name:
            continue
        label, _created = Label.objects.get_or_create(
            workspace=workspace,
            name=name,
            defaults={"color": _auto_label_color(name)},
        )
        resolved.append(label)
    return resolved


def task_create(user: User, arguments: dict[str, Any]) -> Any:
    """Create a new task in one of the user's projects.

    Validation flows through :class:`TaskSerializer` so MCP-driven
    creates obey every rule the web UI does — workspace membership,
    assignee-must-be-member, subtask-depth-1. Unlike the UI, missing
    labels in ``label_names`` are auto-created in the project's
    workspace with a deterministic palette colour (use
    :func:`acta_label_create` first to pin a specific hex).

    Emits the same ``task.created`` activity event as the web's DRF
    ``perform_create`` so the audit log records who created what,
    regardless of which client surface (web UI or MCP) triggered it.
    """
    from django.db import transaction

    from apps.activity.models import ActivityLog
    from apps.activity.services import log_event
    from apps.tasks.bulk import _run_bulk_update
    from apps.tasks.serializers import TaskSerializer

    args = arguments or {}
    project_slug = args.get("project")
    title = (args.get("title") or "").strip()
    if not project_slug or not title:
        raise ValueError("Arguments 'project' (slug prefix) and 'title' are required.")
    project = resolve_project(user, project_slug)
    milestone_id = args.get("milestone_id")
    if milestone_id:
        # Resolved before anything is written: a bad id should fail
        # outright rather than leave a task behind for someone to find.
        resolve_milestone(user, milestone_id)

    data: dict[str, Any] = {
        "project": project.id,
        "title": title,
    }
    for field in ("description", "status", "size"):
        if args.get(field) is not None:
            data[field] = args[field]
    if args.get("priority") is not None:
        data["priority"] = args["priority"]
    if args.get("start_date"):
        data["start_date"] = args["start_date"]
    if args.get("end_date"):
        data["end_date"] = args["end_date"]
    if args.get("due_date"):
        data["due_date"] = args["due_date"]

    assignee = args.get("assignee_username")
    if assignee:
        data["assignee"] = resolve_user_reference(user, assignee).id
    parent_slug = args.get("parent_slug")
    if parent_slug:
        data["parent"] = resolve_task(user, parent_slug).id
    if args.get("kind"):
        data["kind"] = args["kind"]
    epic_slug = args.get("epic_slug")
    if epic_slug:
        # Unlike a parent, an epic may live in another project — it
        # collects across the whole workspace. The serializer checks the
        # rest (it must be an epic, and in this workspace).
        data["epic"] = resolve_task(user, epic_slug).id

    label_names = args.get("label_names") or []
    if label_names:
        labels = _resolve_or_create_labels(project.workspace, label_names)
        data["labels"] = [lab.id for lab in labels]

    serializer = TaskSerializer(
        data=data,
        context={"request": FakeRequest(user), "size_from_user": args.get("size_from_user")},
    )
    if not serializer.is_valid():
        raise ValueError(f"Task validation failed: {serializer.errors}")
    with transaction.atomic():
        task = serializer.save(reporter=user)
        log_event(
            workspace=task.project.workspace,
            project=task.project,
            actor=user,
            event_type="task.created",
            target_type=ActivityLog.TARGET_TASK,
            target_id=task.id,
            payload={
                "title": task.title,
                "project_id": task.project_id,
                "parent_id": task.parent_id,
            },
        )
        if milestone_id:
            # Membership is not a serializer field: a milestone's scope is
            # checked against the task's project, which only exists once
            # the task does. Writing it through the bulk path reuses that
            # check and emits ``task.milestone_changed`` the way every
            # other surface does — and inside the transaction, so a
            # milestone that does not cover this project rolls the task
            # back instead of leaving it unattached.
            _run_bulk_update(user=user, ids=[task.id], updates={"milestone": milestone_id})
            task.refresh_from_db()

    from apps.notifications.services import notify_task_created

    notify_task_created(task=task, actor=user)
    return serialize_task_summary(task)


def task_update(user: User, arguments: dict[str, Any]) -> Any:
    """Patch an existing task — title, status, priority, assignee, labels, etc.

    Same validation gates as create. Only the fields present in
    ``arguments`` are written; everything else is preserved. To clear
    an optional value (e.g. drop the assignee) pass it as ``null``.

    Snapshots the task before saving and walks the diff via
    :func:`emit_task_diff_events` so every watched field that changed
    produces its own ``ActivityLog`` row — matches the granular event
    emission the web UI's DRF ``perform_update`` does.
    """
    from django.db import transaction

    from apps.cycles.services import apply_cycle_policy
    from apps.tasks.events import emit_task_diff_events, snapshot_task
    from apps.tasks.serializers import TaskSerializer

    args = arguments or {}
    slug = args.get("slug")
    if not slug:
        raise ValueError("Argument 'slug' is required.")
    task = resolve_task(user, slug)

    data: dict[str, Any] = {}
    for field in ("title", "description", "status", "size"):
        if field in args:
            data[field] = args[field]
    if "priority" in args:
        data["priority"] = args["priority"]
    if "start_date" in args:
        data["start_date"] = args["start_date"]
    if "end_date" in args:
        data["end_date"] = args["end_date"]
    if "due_date" in args:
        data["due_date"] = args["due_date"]

    if "assignee_username" in args:
        assignee_value = args["assignee_username"]
        data["assignee"] = None if assignee_value is None else resolve_user_reference(user, assignee_value).id

    if "label_names" in args:
        names = args["label_names"] or []
        labels = _resolve_or_create_labels(task.project.workspace, names)
        data["labels"] = [lab.id for lab in labels]

    # Re-parenting. ``null`` promotes a subtask back to a top-level task.
    # The depth-1 rule has two sides and the serializer only guards one of
    # them: it refuses a parent that is itself a subtask, but nothing stops
    # a task that already HAS subtasks from being handed a parent — which
    # is only reachable on update, since a task is created childless.
    if "parent_slug" in args:
        parent_value = None if as_cleared(args["parent_slug"]) else args["parent_slug"]
        if parent_value is None:
            data["parent"] = None
        else:
            parent = resolve_task(user, parent_value)
            if parent.pk == task.pk:
                raise ValueError("A task cannot be its own parent.")
            if task.subtasks.exists():
                raise ValueError(
                    "This task has subtasks of its own, and subtasks cannot have subtasks (depth limit 1). "
                    "Re-parent its subtasks first.",
                )
            data["parent"] = parent.id

    # Moving a task between epics, or out of one. Separate from
    # ``parent_slug`` on purpose: a subtask keeps its parent and may
    # still belong to an epic. See docs/decisions/0036-epics.md.
    if "epic_slug" in args:
        epic_value = None if as_cleared(args["epic_slug"]) else args["epic_slug"]
        if epic_value is None:
            data["epic"] = None
        else:
            epic = resolve_task(user, epic_value)
            if epic.pk == task.pk:
                raise ValueError("A task cannot be its own epic.")
            data["epic"] = epic.id

    # Resolve a project move up front so an invalid target fails before we
    # touch anything. Workspace-only for now (cross-workspace moves would
    # orphan labels / assignee — see the move-task ADR note).
    move_target = None
    if args.get("project"):
        move_target = resolve_project(user, args["project"])
        if move_target.workspace_id != task.project.workspace_id:
            raise ValueError("Cross-workspace moves are not supported; pick a project in the same workspace.")
        if task.parent_id is not None:
            raise ValueError("A subtask moves with its parent — move the parent task instead.")

    # Resolve a cycle assignment up front (by number / "current" / null).
    # ``_UNSET`` means "argument absent, leave cycle untouched"; ``None``
    # means "clear to backlog".
    cycle_target: Any = _UNSET
    if "cycle" in args:
        cycle_target = _resolve_cycle_arg(task.project.workspace, args["cycle"])

    with transaction.atomic():
        old_state = snapshot_task(task)
        serializer = TaskSerializer(
            instance=task,
            data=data,
            partial=True,
            context={"request": FakeRequest(user), "size_from_user": args.get("size_from_user")},
        )
        if not serializer.is_valid():
            raise ValueError(f"Task validation failed: {serializer.errors}")
        task = serializer.save()
        if move_target is not None and move_target.id != task.project_id:
            _move_task_to_project(task, move_target, actor=user)
        if cycle_target is not _UNSET and getattr(task, "cycle_id", None) != (
            cycle_target.id if cycle_target else None
        ):
            task.cycle = cycle_target
            task.save(update_fields=["cycle", "updated_at"])
        # Cadence policy reconciles cycle from the (possibly changed)
        # status: clears it for planned, pulls committed work into the
        # active cycle when none was set explicitly above.
        if apply_cycle_policy(task):
            task.save(update_fields=["cycle", "updated_at"])
        emit_task_diff_events(old_state=old_state, task=task, actor=user)
    return serialize_task_summary(task)


def _move_task_to_project(task, target, *, actor) -> None:
    """Move ``task`` and its subtasks to ``target``, renumbering each.

    Mirrors the web ``set_task_project`` view: reserves a fresh
    per-project ``number`` for the task and every subtask in one locked
    counter step (the ``subtask.project == parent.project`` invariant
    forces the cascade), then renumbers them. The caller emits the
    parent's diff (folding the project change into a single event); this
    helper emits each subtask's diff itself.

    Must run inside ``transaction.atomic()`` — ``allocate_task_numbers``
    holds a row lock until commit.

    Args:
        task: The top-level :class:`Task` being moved (already saved with
            any other field updates applied).
        target: The destination :class:`Project`.
        actor: The :class:`User` performing the move.
    """
    from apps.tasks.events import emit_task_diff_events, snapshot_task

    subtasks = list(task.subtasks.select_related("project__workspace").all())
    movers = [task, *subtasks]
    numbers = target.allocate_task_numbers(len(movers))
    for mover, new_number in zip(movers, numbers):
        mover.project = target
        mover.number = new_number
        if mover is task:
            mover.save(update_fields=["project", "number", "updated_at"])
            continue
        sub_old = snapshot_task(mover)
        mover.save(update_fields=["project", "number", "updated_at"])
        emit_task_diff_events(old_state=sub_old, task=mover, actor=actor)


def task_archive(user: User, arguments: dict[str, Any]) -> Any:
    """Archive a task (soft delete — sets ``archived_at``).

    Goes through ``snapshot_task`` + ``emit_task_diff_events`` so the
    activity log gets a proper ``task.archived`` event with the actor
    set to the MCP-authenticated user. Idempotent: re-archiving an
    already-archived task is a no-op.
    """
    from django.utils import timezone

    from apps.tasks.events import emit_task_diff_events, snapshot_task

    args = arguments or {}
    slug = args.get("slug")
    if not slug:
        raise ValueError("Argument 'slug' is required.")
    task = resolve_task(user, slug)
    if task.archived_at is None:
        old_state = snapshot_task(task)
        task.archived_at = timezone.now()
        task.save(update_fields=["archived_at", "updated_at"])
        emit_task_diff_events(old_state=old_state, task=task, actor=user)
    return serialize_task_summary(task)


def task_turn_into_epic(user: User, arguments: dict[str, Any]) -> Any:
    """Turn an existing task into an epic.

    Not a flag flip, which is why it asks: the task's subtasks become
    the epic's first tasks, the fields an epic derives from its tasks
    (deadline, size, cycle) are dropped and not kept anywhere, and the
    task leaves the board for the Epics tab. Without ``confirm`` the
    call changes nothing and answers with exactly what it would do —
    the dialog the web has, in the only form a tool call can take.

    The rules are :mod:`apps.web.views_task_edits`', not a second copy: a check
    that drifts from the one the UI enforces is worse than no check.

    Returns:
        ``{"would": {...}}`` without ``confirm``, or the task summary
        after the change.

    Raises:
        ValueError: When the task cannot become an epic.
    """
    from apps.tasks.models import Task
    from apps.tasks.services import turn_task_into_epic
    from apps.web.views_task_edits import _turn_into_epic_blockers

    args = arguments or {}
    slug = args.get("slug")
    if not slug:
        raise ValueError("Argument 'slug' is required.")
    task = resolve_task(user, slug)
    blockers = [str(reason) for reason in _turn_into_epic_blockers(task)]
    if blockers:
        raise ValueError(" ".join(blockers))
    subtasks = list(task.subtasks.order_by("number"))
    if not args.get("confirm"):
        return {
            "would": {
                "slug": task.slug,
                "become": "epic",
                "tasks_from_subtasks": [t.slug for t in subtasks],
                "dropped": [f for f in ("due_date", "size", "cycle") if getattr(task, f, None)],
                "status_becomes": Task.STATUS_PLANNED,
                "note": "Nothing changed. Call again with confirm=true to apply.",
            },
        }
    turn_task_into_epic(task, actor=user)
    return serialize_task_summary(task)


def task_turn_into_task(user: User, arguments: dict[str, Any]) -> Any:
    """Turn an epic back into a plain task, while there is a way back.

    Its tasks become its subtasks again, so each has to be able to be
    one: in the epic's own project and without subtasks of its own. It
    is a conversion back, not an undo — what the first conversion
    dropped was not kept and does not return.

    Returns:
        ``{"would": {...}}`` without ``confirm``, or the task summary
        after the change.

    Raises:
        ValueError: When the epic cannot go back.
    """
    from apps.tasks.services import turn_epic_into_task
    from apps.web.views_task_edits import _turn_into_task_blockers

    args = arguments or {}
    slug = args.get("slug")
    if not slug:
        raise ValueError("Argument 'slug' is required.")
    task = resolve_task(user, slug)
    blockers = [str(reason) for reason in _turn_into_task_blockers(task)]
    if blockers:
        raise ValueError(" ".join(blockers))
    members = list(task.epic_members().order_by("number"))
    if not args.get("confirm"):
        return {
            "would": {
                "slug": task.slug,
                "become": "task",
                "subtasks_from_tasks": [t.slug for t in members],
                "status_becomes": task.epic_status,
                "not_restored": ["due_date", "size", "cycle"],
                "note": "Nothing changed. Call again with confirm=true to apply.",
            },
        }
    turn_epic_into_task(task, actor=user)
    return serialize_task_summary(task)


_LINK_KINDS = ("blocks", "blocked_by", "related")


def task_link(user: User, arguments: dict[str, Any]) -> Any:
    """Link two tasks: ``blocks`` / ``blocked_by`` / ``related``.

    Same validation as the web UI: target must be in the same
    workspace, can't be the task itself, and a blocks/blocked_by link
    can't create a direct circular block. Emits ``task.link_added`` and
    pushes a fresh card over SSE for BOTH tasks (so the blocked badge
    appears live). Returns the acting task's summary.
    """
    from django.db import transaction

    from apps.tasks.events import broadcast_link_change

    args = arguments or {}
    slug = args.get("slug")
    target_slug = args.get("target_slug")
    kind = (args.get("kind") or "").strip()
    if not slug or not target_slug:
        raise ValueError("Arguments 'slug' and 'target_slug' are required.")
    if kind not in _LINK_KINDS:
        raise ValueError("'kind' must be one of: blocks, blocked_by, related.")
    task = resolve_task(user, slug)
    target = resolve_task(user, target_slug)
    if target.pk == task.pk:
        raise ValueError("A task cannot link to itself.")
    if target.project.workspace_id != task.project.workspace_id:
        raise ValueError("Target task is in a different workspace.")

    with transaction.atomic():
        if kind == "related":
            task.related.add(target)
        elif kind == "blocks":
            if task.blocked_by.filter(pk=target.pk).exists():
                raise ValueError("That would create a circular block.")
            task.blocks.add(target)
        else:  # blocked_by
            if task.blocks.filter(pk=target.pk).exists():
                raise ValueError("That would create a circular block.")
            target.blocks.add(task)
        broadcast_link_change(
            task=task,
            target=target,
            event_type="task.link_added",
            payload={
                "kind": kind,
                "target_id": target.id,
                "target_slug": target.slug,
                "target_title": target.title,
            },
            actor=user,
        )
    return serialize_task_summary(task)


def task_unlink(user: User, arguments: dict[str, Any]) -> Any:
    """Remove a link between two tasks (inverse of ``acta_task_link``)."""
    from django.db import transaction

    from apps.tasks.events import broadcast_link_change

    args = arguments or {}
    slug = args.get("slug")
    target_slug = args.get("target_slug")
    kind = (args.get("kind") or "").strip()
    if not slug or not target_slug:
        raise ValueError("Arguments 'slug' and 'target_slug' are required.")
    if kind not in _LINK_KINDS:
        raise ValueError("'kind' must be one of: blocks, blocked_by, related.")
    task = resolve_task(user, slug)
    target = resolve_task(user, target_slug)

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
            payload={
                "kind": kind,
                "target_id": target.id,
                "target_slug": target.slug,
                "target_title": target.title,
            },
            actor=user,
        )
    return serialize_task_summary(task)


def comment_create(user: User, arguments: dict[str, Any]) -> Any:
    """Post a comment on a task.

    Emits a ``comment.created`` activity event with the MCP user as
    the actor — same payload shape the web's DRF comment view uses
    (``{task_id, body_preview}``) so the activity feed reads the
    same regardless of origin surface.
    """
    from apps.activity.models import ActivityLog
    from apps.activity.services import log_event
    from apps.comments.models import Comment
    from apps.notifications.services import notify_comment_created

    args = arguments or {}
    slug = args.get("task")
    body = (args.get("body") or "").strip()
    if not slug or not body:
        raise ValueError("Arguments 'task' (slug) and 'body' (non-empty) are required.")
    task = resolve_task(user, slug)
    comment = Comment.objects.create(task=task, author=user, body=body)
    log_event(
        workspace=task.project.workspace,
        project=task.project,
        actor=user,
        event_type="comment.created",
        target_type=ActivityLog.TARGET_COMMENT,
        target_id=comment.id,
        payload={
            "task_id": comment.task_id,
            "body_preview": comment.body[:120],
        },
    )
    notify_comment_created(comment=comment, actor=user)
    return {
        "id": comment.id,
        "task_slug": task.slug,
        "author_username": user.username,
        "body": comment.body,
        "created_at": comment.created_at.isoformat(),
    }


def project_update(user: User, arguments: dict[str, Any]) -> Any:
    """Edit a project's fields — description, icon, name, lead, archived, etc.

    Field-level gating mirrors the web UI:
        * ``description`` / ``icon`` / ``icon_color`` — any workspace member.
        * ``name`` / ``lead_username`` / ``archived`` / ``notify_members_only``
          — workspace admin or owner only.

    Only fields present in ``arguments`` are written; everything else is
    preserved. Pass ``lead_username`` as ``null`` to clear the lead.
    Returns the updated project meta (same core shape as ``acta_project_get``).
    """
    from apps.projects.icons import is_curated, is_curated_color

    args = arguments or {}
    slug_prefix = args.get("slug_prefix")
    if not slug_prefix:
        raise ValueError("Argument 'slug_prefix' is required (e.g. 'ACTA').")
    project = resolve_project(user, slug_prefix)

    member_fields = {"description", "icon", "icon_color"}
    admin_fields = {"name", "lead_username", "archived", "notify_members_only"}
    present = set(args) - {"slug_prefix"}
    unknown = present - member_fields - admin_fields
    if unknown:
        raise ValueError(f"Unknown field(s): {sorted(unknown)}.")
    if not present:
        raise ValueError("Nothing to update — supply at least one field.")
    if present & admin_fields and not is_workspace_admin(user, project.workspace):
        raise ValueError("Only workspace admins can change name / lead / archived / notify_members_only.")

    update_fields: list[str] = []
    if "name" in args:
        name = (args["name"] or "").strip()
        if not name:
            raise ValueError("Project name must be non-empty.")
        project.name = name
        update_fields.append("name")
    if "description" in args:
        project.description = args["description"] or ""
        update_fields.append("description")
    if "icon" in args:
        icon = (args["icon"] or "").strip()
        if icon and not is_curated(icon):
            raise ValueError(f"Icon {icon!r} is not in the curated Lucide set.")
        project.icon = icon
        update_fields.append("icon")
    if "icon_color" in args:
        color = (args["icon_color"] or "").strip()
        if color and not is_curated_color(color):
            raise ValueError(f"Icon color {color!r} is not in the curated palette.")
        project.icon_color = color
        update_fields.append("icon_color")
    if "lead_username" in args:
        lead_value = args["lead_username"]
        if lead_value is None:
            project.lead = None
        else:
            lead = resolve_user_reference(user, lead_value)
            if not project.workspace.members.filter(pk=lead.pk).exists():
                raise ValueError("Lead must be a member of the project's workspace.")
            project.lead = lead
        update_fields.append("lead")
    if "archived" in args:
        project.archived = bool(args["archived"])
        update_fields.append("archived")
    if "notify_members_only" in args:
        project.notify_members_only = bool(args["notify_members_only"])
        update_fields.append("notify_members_only")

    project.save(update_fields=update_fields)
    return {
        "id": project.id,
        "slug_prefix": project.slug_prefix,
        "name": project.name,
        "description": project.description or "",
        "icon": project.icon or "",
        "icon_color": project.icon_color or "",
        "workspace_slug": project.workspace.slug,
        "lead_username": project.lead.username if project.lead_id else None,
        "archived": project.archived,
        "notify_members_only": project.notify_members_only,
    }


def project_post_update(user: User, arguments: dict[str, Any]) -> Any:
    """Post a Linear-style status update (``ProjectUpdate``) on a project.

    These are the human-written status posts surfaced on the project
    overview's Updates tab — distinct from the auto-tracked activity log.
    Required: ``project`` (slug prefix), ``health`` (on_track / at_risk /
    off_track / completed), ``body`` (non-empty Markdown). Authored by the
    calling user; fans out the same notifications the web composer does.
    """
    from apps.notifications.services import notify_project_update_created
    from apps.projects.models import ProjectUpdate

    args = arguments or {}
    project_prefix = args.get("project")
    health = (args.get("health") or "").strip()
    body = (args.get("body") or "").strip()
    if not project_prefix:
        raise ValueError("Argument 'project' (slug prefix) is required.")
    valid_health = {key for key, _ in ProjectUpdate.HEALTH_CHOICES}
    if health not in valid_health:
        raise ValueError(f"'health' must be one of: {sorted(valid_health)}.")
    if not body:
        raise ValueError("Argument 'body' (non-empty Markdown) is required.")
    project = resolve_project(user, project_prefix)
    update = ProjectUpdate.objects.create(
        project=project,
        author=user,
        health=health,
        body=body,
    )
    notify_project_update_created(update=update, actor=user)
    return {
        "id": update.id,
        "project_slug_prefix": project.slug_prefix,
        "health": update.health,
        "body": update.body,
        "author_username": user.username,
        "created_at": update.created_at.isoformat(),
    }


def _resolve_task_comment(user: User, comment_id):
    """Look up a task comment by id, scoped to the user's workspaces.

    Task-scoped only (``task__isnull=False``) — project-update comments are
    composed through the web, never this surface, so the write hooks that
    walk ``comment.task.project`` stay safe. Raises ``ValueError`` if the
    comment is missing or out of scope.
    """
    from apps.comments.models import Comment

    try:
        return Comment.objects.select_related("task__project__workspace", "author").get(
            id=comment_id,
            task__isnull=False,
            task__project__workspace_id__in=user_workspace_ids(user),
        )
    except Comment.DoesNotExist:
        raise ValueError(f"Comment id={comment_id} not found or not accessible to this user.")


def comment_update(user: User, arguments: dict[str, Any]) -> Any:
    """Edit a task comment's body. Author or workspace admin only.

    Emits a ``comment.edited`` activity event with the calling user as
    actor — matches the web's DRF comment edit. Required: ``id``, ``body``
    (non-empty Markdown). Returns the updated comment.
    """
    from apps.activity.models import ActivityLog
    from apps.activity.services import log_event

    args = arguments or {}
    comment_id = args.get("id")
    body = (args.get("body") or "").strip()
    if not comment_id:
        raise ValueError("Argument 'id' is required.")
    if not body:
        raise ValueError("Argument 'body' (non-empty) is required.")
    comment = _resolve_task_comment(user, comment_id)
    if comment.author_id != user.id and not is_workspace_admin(user, comment.task.project.workspace):
        raise ValueError("Only the comment author or a workspace admin can edit this comment.")
    old_body = comment.body
    comment.body = body
    comment.save(update_fields=["body", "updated_at"])
    # Both bodies are kept so an agent session can be undone (apps.agents.undo):
    # the web edit path does not need them, an agent's edit does.
    log_event(
        workspace=comment.task.project.workspace,
        project=comment.task.project,
        actor=user,
        event_type="comment.edited",
        target_type=ActivityLog.TARGET_COMMENT,
        target_id=comment.id,
        payload={
            "task_id": comment.task_id,
            "old_body": old_body,
            "new_body": body,
        },
    )
    return {
        "id": comment.id,
        "task_slug": comment.task.slug,
        "author_username": comment.author.username if comment.author_id else None,
        "body": comment.body,
        "updated_at": comment.updated_at.isoformat(),
    }


def comment_delete(user: User, arguments: dict[str, Any]) -> Any:
    """Delete a task comment. Author or workspace admin only.

    Emits a ``comment.deleted`` activity event with the calling user as
    actor. Irreversible — cascades to any replies. Required: ``id``.
    Returns ``{deleted_id, task_slug}``.
    """
    from apps.activity.models import ActivityLog
    from apps.activity.services import log_event

    args = arguments or {}
    comment_id = args.get("id")
    if not comment_id:
        raise ValueError("Argument 'id' is required.")
    comment = _resolve_task_comment(user, comment_id)
    if comment.author_id != user.id and not is_workspace_admin(user, comment.task.project.workspace):
        raise ValueError("Only the comment author or a workspace admin can delete this comment.")
    workspace = comment.task.project.workspace
    project = comment.task.project
    task_slug = comment.task.slug
    task_id = comment.task_id
    cid = comment.id
    snapshot = {
        "body": comment.body,
        "author_id": comment.author_id,
        "parent_id": comment.parent_id,
    }
    comment.delete()
    log_event(
        workspace=workspace,
        project=project,
        actor=user,
        event_type="comment.deleted",
        target_type=ActivityLog.TARGET_COMMENT,
        target_id=cid or 0,
        payload={"task_id": task_id, "deleted": snapshot},
    )
    return {"deleted_id": cid, "task_slug": task_slug}


def task_delete(user: User, arguments: dict[str, Any]) -> Any:
    """Hard-delete a task (irreversible — drops the row).

    Use sparingly — most flows want ``acta_task_archive`` instead,
    which keeps the row for audit / restore. Delete is for genuine
    cleanup of accidental tasks. Emits a ``task.deleted`` activity
    event with a snapshot of key fields so the audit trail survives
    the row's removal.
    """
    from apps.activity.models import ActivityLog
    from apps.activity.services import log_event

    args = arguments or {}
    slug = args.get("slug")
    if not slug:
        raise ValueError("Argument 'slug' is required.")
    task = resolve_task(user, slug)
    snapshot = {
        "title": task.title,
        "project_id": task.project_id,
        "number": task.number,
        "status": task.status,
    }
    workspace = task.project.workspace
    project = task.project
    task_id = task.id
    task.delete()
    log_event(
        workspace=workspace,
        project=project,
        actor=user,
        event_type="task.deleted",
        target_type=ActivityLog.TARGET_TASK,
        target_id=task_id or 0,
        payload={"snapshot": snapshot},
    )
    return {"deleted_slug": slug, "snapshot": snapshot}


def tasks_bulk_create(user: User, arguments: dict[str, Any]) -> Any:
    """Create multiple tasks in one tool call.

    Wraps every create in a single transaction — if ANY task fails
    validation, the whole batch rolls back. Each item in ``tasks``
    has the same shape as ``acta_task_create`` arguments. Returns
    ``{"created": [<task summary>, …]}`` on success.
    """
    from django.db import transaction

    args = arguments or {}
    items = args.get("tasks") or []
    if not isinstance(items, list) or not items:
        raise ValueError("Argument 'tasks' must be a non-empty list of task specs.")

    created: list[dict[str, Any]] = []
    with transaction.atomic():
        for idx, item in enumerate(items):
            try:
                created.append(task_create(user, item))
            except (ValueError, Exception) as exc:
                # Re-raise inside the transaction so the whole batch
                # rolls back. Wrap the message so the LLM sees which
                # index failed without losing the original cause.
                raise ValueError(f"Bulk create failed at index {idx}: {exc}") from exc
    return {"created": created, "count": len(created)}


def tasks_bulk_update(user: User, arguments: dict[str, Any]) -> Any:
    """Update multiple tasks in one tool call.

    Each item in ``updates`` has the same shape as ``acta_task_update``
    arguments (``slug`` + the fields to patch). Atomic — if any item
    fails validation, the whole batch rolls back. Returns
    ``{"updated": [<task summary>, …]}``.
    """
    from django.db import transaction

    args = arguments or {}
    items = args.get("updates") or []
    if not isinstance(items, list) or not items:
        raise ValueError("Argument 'updates' must be a non-empty list of patch specs.")

    updated: list[dict[str, Any]] = []
    with transaction.atomic():
        for idx, item in enumerate(items):
            try:
                updated.append(task_update(user, item))
            except (ValueError, Exception) as exc:
                raise ValueError(f"Bulk update failed at index {idx}: {exc}") from exc
    return {"updated": updated, "count": len(updated)}


def tasks_bulk_delete(user: User, arguments: dict[str, Any]) -> Any:
    """Hard-delete multiple tasks at once.

    Irreversible. Atomic — if any delete fails (e.g. slug not found),
    the whole batch rolls back. Each deletion emits a ``task.deleted``
    activity event with a snapshot. Returns ``{count, deleted: [<snapshot>, …]}``.
    """
    from django.db import transaction

    args = arguments or {}
    slugs = args.get("slugs") or []
    if not isinstance(slugs, list) or not slugs:
        raise ValueError("Argument 'slugs' must be a non-empty list of task slugs.")

    deleted: list[dict[str, Any]] = []
    with transaction.atomic():
        for idx, slug in enumerate(slugs):
            try:
                deleted.append(task_delete(user, {"slug": slug}))
            except (ValueError, Exception) as exc:
                raise ValueError(f"Bulk delete failed at index {idx} ({slug!r}): {exc}") from exc
    return {"deleted": deleted, "count": len(deleted)}


def tasks_bulk_archive(user: User, arguments: dict[str, Any]) -> Any:
    """Archive multiple tasks at once.

    ``slugs`` is a list of task slugs. Atomic. Already-archived tasks
    in the batch are a no-op (matches single-task behaviour). Returns
    ``{"archived": [<task summary>, …]}``.
    """
    from django.db import transaction

    args = arguments or {}
    slugs = args.get("slugs") or []
    if not isinstance(slugs, list) or not slugs:
        raise ValueError("Argument 'slugs' must be a non-empty list of task slugs.")

    archived: list[dict[str, Any]] = []
    with transaction.atomic():
        for idx, slug in enumerate(slugs):
            try:
                archived.append(task_archive(user, {"slug": slug}))
            except (ValueError, Exception) as exc:
                raise ValueError(f"Bulk archive failed at index {idx} ({slug!r}): {exc}") from exc
    return {"archived": archived, "count": len(archived)}


def _milestone_date(value):
    """Parse an ISO date argument into a real date.

    The MCP transport hands dates over as strings, and assigning one
    straight to the model leaves a ``str`` on the in-memory instance —
    every comparison against it then raises rather than answering.

    Args:
        value: An ISO date string, or a date.

    Returns:
        A :class:`datetime.date`.

    Raises:
        ValueError: If the value is not an ISO date.
    """
    if isinstance(value, datetime.date):
        return value
    try:
        return datetime.date.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError(f"target_date must be an ISO date like 2026-12-04, got {value!r}.") from exc


def _milestone_projects(user, prefixes):
    """Resolve project slug prefixes to the projects a milestone covers."""
    projects = [resolve_project(user, prefix) for prefix in prefixes]
    workspaces = {p.workspace_id for p in projects}
    if len(workspaces) > 1:
        raise ValueError("A milestone's projects must all live in one workspace.")
    return projects


def milestone_create(user: User, arguments: dict[str, Any]) -> Any:
    """Create a milestone and set the projects that aim at it."""
    from apps.milestones.models import Milestone

    args = arguments or {}
    name = (args.get("name") or "").strip()
    target_date = args.get("target_date")
    prefixes = args.get("projects") or []
    if not name or not target_date or not prefixes:
        raise ValueError("Arguments 'name', 'target_date' and 'projects' are required.")
    projects = _milestone_projects(user, prefixes)
    workspace = projects[0].workspace
    owner = resolve_user_reference(user, args["owner_username"]) if args.get("owner_username") else None
    milestone = Milestone.objects.create(
        workspace=workspace,
        name=name,
        target_date=_milestone_date(target_date),
        goal=(args.get("goal") or "").strip(),
        description=(args.get("description") or "").strip(),
        owner=owner,
    )
    milestone.projects.set(projects)
    return serialize_milestone(milestone, detail=True)


def milestone_update(user: User, arguments: dict[str, Any]) -> Any:
    """Edit a milestone; narrowing its scope detaches the work it drops."""
    args = arguments or {}
    milestone = resolve_milestone(user, args.get("milestone_id"))
    fields = []
    for key in ("name", "goal", "description", "target_date"):
        if key in args and args[key] is not None:
            value = _milestone_date(args[key]) if key == "target_date" else args[key]
            setattr(milestone, key, value)
            fields.append(key)
    if "owner_username" in args:
        milestone.owner = resolve_user_reference(user, args["owner_username"]) if args["owner_username"] else None
        fields.append("owner")
    detached = 0
    if args.get("projects"):
        projects = _milestone_projects(user, args["projects"])
        if projects[0].workspace_id != milestone.workspace_id:
            raise ValueError("A milestone cannot move to another workspace.")
        keep = {p.id for p in projects}
        # Narrowing scope is destructive: work from a dropped project can
        # no longer belong here, so it is detached rather than left in a
        # milestone that does not cover it. See ADR 0037.
        detached = milestone.tasks.exclude(project_id__in=keep).update(milestone=None)
        milestone.projects.set(projects)
        fields.append("projects")
    if fields:
        milestone.save()
    payload = serialize_milestone(milestone, detail=True)
    payload["detached_tasks"] = detached
    return payload


def milestone_close(user: User, arguments: dict[str, Any]) -> Any:
    """Close a milestone, optionally moving or detaching the open work."""
    from django.utils import timezone

    from apps.tasks.bulk import _run_bulk_update
    from apps.tasks.models import Task

    args = arguments or {}
    milestone = resolve_milestone(user, args.get("milestone_id"))
    open_ids = list(
        milestone.counted_tasks().exclude(status=Task.STATUS_DONE).values_list("id", flat=True),
    )
    moved = 0
    if open_ids and args.get("move_open_to"):
        target = resolve_milestone(user, args["move_open_to"])
        _run_bulk_update(user=user, ids=open_ids, updates={"milestone": target.id})
        moved = len(open_ids)
    elif open_ids and args.get("detach_open"):
        _run_bulk_update(user=user, ids=open_ids, updates={"milestone": None})
        moved = len(open_ids)
    milestone.closed_at = timezone.now()
    milestone.save(update_fields=["closed_at", "updated_at"])
    payload = serialize_milestone(milestone, detail=True)
    payload["open_work_handled"] = moved
    payload["open_work_left_attached"] = len(open_ids) - moved
    return payload


def milestone_reopen(user: User, arguments: dict[str, Any]) -> Any:
    """Reopen a closed milestone."""
    args = arguments or {}
    milestone = resolve_milestone(user, args.get("milestone_id"))
    milestone.closed_at = None
    milestone.save(update_fields=["closed_at", "updated_at"])
    return serialize_milestone(milestone, detail=True)


def milestone_delete(user: User, arguments: dict[str, Any]) -> Any:
    """Delete a milestone; its tasks keep everything but the milestone."""
    args = arguments or {}
    milestone = resolve_milestone(user, args.get("milestone_id"))
    if not args.get("confirm"):
        raise ValueError(
            f"Deleting '{milestone.name}' would detach {milestone.tasks.count()} task(s). "
            "Call again with confirm=true to proceed.",
        )
    name, detached = milestone.name, milestone.tasks.count()
    milestone.delete()
    return {"deleted": True, "name": name, "detached_tasks": detached}


def tasks_set_milestone(user: User, arguments: dict[str, Any]) -> Any:
    """Commit tasks to a milestone, or take them out of one."""
    from apps.tasks.bulk import _run_bulk_update

    args = arguments or {}
    slugs = args.get("tasks") or []
    if not slugs:
        raise ValueError("Argument 'tasks' (list of slugs) is required.")
    ids = [resolve_task(user, slug).id for slug in slugs]
    milestone_id = args.get("milestone_id")
    if milestone_id:
        resolve_milestone(user, milestone_id)
    _run_bulk_update(user=user, ids=ids, updates={"milestone": milestone_id})
    return {"updated": len(ids), "milestone_id": milestone_id}


TOOLS: list[Tool] = [
    Tool(
        name="acta_milestone_create",
        description=(
            "Create a milestone: a POINT in time something must be true by, not a span. "
            "Required: ``name``, ``target_date`` (ISO date), ``projects`` (list of slug "
            "prefixes — all in one workspace). One project makes a local checkpoint; "
            "several make a shared commitment every one of them shows. "
            "Optional: ``goal`` (one line — what must be true when this is reached), "
            "``description``, ``owner_username`` (``me`` for yourself). "
            "Tasks do NOT join by themselves: membership is chosen, never inferred from "
            "dates. Use ``acta_tasks_set_milestone`` after creating."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "target_date": {"type": "string", "description": "ISO date, e.g. 2026-12-04."},
                "projects": {"type": "array", "items": {"type": "string"}},
                "goal": {"type": "string"},
                "description": {"type": "string"},
                "owner_username": {"type": "string"},
            },
            "required": ["name", "target_date", "projects"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_milestone_update",
        description=(
            "Edit a milestone. Required: ``milestone_id``. Optional: ``name``, "
            "``goal``, ``description``, ``target_date``, ``owner_username`` (pass an "
            "empty string to clear), ``projects`` (REPLACES the scope). "
            "Narrowing the scope is destructive: work in a project you drop is detached "
            "from the milestone, and the reply says how many in ``detached_tasks``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "milestone_id": {"type": "integer"},
                "name": {"type": "string"},
                "goal": {"type": "string"},
                "description": {"type": "string"},
                "target_date": {"type": "string"},
                "owner_username": {"type": "string"},
                "projects": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["milestone_id"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_milestone_close",
        description=(
            "Close a milestone — the event happened, or the team decided it is done "
            "with. Closing is the one state a person sets; everything else (overdue, "
            "complete) is derived. Required: ``milestone_id``. "
            "Optional, for the work still open: ``move_open_to`` (another milestone's "
            "id) or ``detach_open`` (true). With neither, open work stays attached and "
            "the reply says how much in ``open_work_left_attached``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "milestone_id": {"type": "integer"},
                "move_open_to": {"type": "integer"},
                "detach_open": {"type": "boolean"},
            },
            "required": ["milestone_id"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_milestone_reopen",
        description="Reopen a closed milestone. Required: ``milestone_id``.",
        inputSchema={
            "type": "object",
            "properties": {"milestone_id": {"type": "integer"}},
            "required": ["milestone_id"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_milestone_delete",
        description=(
            "Delete a milestone. Its tasks are kept — they lose the milestone and "
            "nothing else. Required: ``milestone_id`` and ``confirm`` (true); calling "
            "without ``confirm`` reports how many tasks would be detached."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "milestone_id": {"type": "integer"},
                "confirm": {"type": "boolean"},
            },
            "required": ["milestone_id"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_tasks_set_milestone",
        description=(
            "Commit tasks to a milestone, or take them out of one by passing a null "
            "``milestone_id``. Required: ``tasks`` (list of slugs). "
            "A task may only join a milestone whose scope covers that task's project, "
            "and an epic may not join at all — it derives its milestones from the tasks "
            "it collects, the way it already derives its dates. The batch is "
            "all-or-nothing: if one task breaks either rule, none are changed."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "tasks": {"type": "array", "items": {"type": "string"}},
                "milestone_id": {"type": ["integer", "null"]},
            },
            "required": ["tasks"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_task_create",
        description=(
            "Create a new task in one of the user's projects. "
            "BEFORE CREATING, call ``acta_tasks_find_similar`` with the title you "
            "are about to use and read what comes back: Acta's boards carry "
            "Ukrainian, Russian and English side by side, so an existing task for "
            "the same work is routinely invisible to a keyword search. If one of "
            "the matches is the same piece of work, say so and update or comment on "
            "it instead of creating a second copy. If it is adjacent rather than "
            "the same, create the task and link it with ``acta_task_link`` "
            "(``related``), or make it a subtask with ``parent_slug`` when the "
            "match is plainly the umbrella it belongs under. "
            "Required: ``project`` (slug prefix), ``title``. "
            "Optional: ``description`` (Markdown), ``status`` (default to-do), "
            "``priority`` (0=none, 1=Urgent, 2=High, 3=Medium, 4=Low), "
            "``size`` (Fibonacci integer 1/2/3/5/8/13), ``due_date`` (ISO date), "
            "**Fill the task in — a blank field is a decision, not a default.** "
            "A task that arrives with no size, no owner and no priority lands on "
            "a board where nobody can plan it: the forecast cannot weigh it, the "
            "workload matrix cannot see it, and it sorts to the bottom of every "
            "list that matters. Set ``size``, ``assignee_username`` and "
            "``priority`` on every task you create. Set ``due_date``, "
            "``epic_slug`` and ``milestone_id`` whenever the work plainly "
            "belongs to one. "
            "**When you cannot tell, ASK THE PERSON — do not guess and do not "
            "skip the field.** Who owns it, how urgent it is and which effort it "
            "belongs to are theirs to say, and one question costs a sentence "
            "where a backlog of unowned, unsized tasks costs a planning session. "
            "Size is the single exception: estimate it yourself when they did "
            "not say, because it is recorded as your guess and can be corrected. "
            "**Always leave a size.** A task without one is invisible to the "
            "forecast, which falls back to counting tasks as if they were all "
            "the same work. If the person named a number, pass it with "
            "``size_from_user: true``. If they did not, estimate it yourself "
            "from the title and description and pass it without that flag — a "
            "consistent guess is worth more than a blank, and it is recorded "
            "as yours so a person can correct it. Never claim a number as the "
            "person's unless they actually said it. "
            "``assignee_username`` (must be a member of the project's workspace; "
            "pass ``me`` to assign the authenticated user — never guess a username "
            "off the member roster), "
            "``parent_slug`` (make this a subtask of an existing task — depth-1 limit), "
            "``epic_slug`` (collect this task under an existing epic — unlike a parent, "
            "an epic may be in ANOTHER project of the same workspace, and a subtask may "
            "have both), ``kind`` (``task`` by default; ``epic`` creates an epic, which "
            "takes no due_date, size or cycle — it derives them from the tasks it "
            "collects), "
            "``label_names`` (list of label names; any name that doesn't already "
            "exist in the workspace is auto-created with a deterministic palette "
            "colour — use ``acta_label_create`` first if you need a specific hex). "
            "Validation matches the web UI: workspace membership, "
            "assignee-must-be-active-member, subtask-depth-1. "
            "Returns the same compact task object ``acta_tasks_list`` rows use."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Project slug prefix, e.g. ACTA."},
                "title": {"type": "string"},
                "description": {"type": "string", "description": "Markdown body."},
                "status": {
                    "type": "string",
                    "enum": ["planned", "ready", "to-do", "in-progress", "in-review", "done"],
                },
                "priority": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 4,
                    "description": (
                        "0=none, 1=Urgent, 2=High, 3=Medium, 4=Low. Set it. Leaving it "
                        "at none is not neutrality — it is the bottom of every sorted "
                        "list. Ask the person when the work does not tell you."
                    ),
                },
                "size": {"type": "integer", "enum": [1, 2, 3, 5, 8, 13]},
                "size_from_user": {
                    "type": "boolean",
                    "description": (
                        "True only when the person named the estimate. Omit it when you "
                        "worked the number out yourself — the forecast weighs the two "
                        "differently, and a guess recorded as a person's would have it "
                        "quoting you back to yourself."
                    ),
                },
                "start_date": {"type": "string", "description": "ISO date — timeline bar start, e.g. '2026-05-30'."},
                "end_date": {"type": "string", "description": "ISO date — planned finish (timeline bar end)."},
                "due_date": {"type": "string", "description": "ISO date — hard deadline, e.g. '2026-05-30'."},
                "assignee_username": {
                    "type": "string",
                    "description": (
                        "Username, or ``me`` for the authenticated user. Set it on "
                        "every task: unowned work is work nobody has agreed to. Never "
                        "pick a name off the member roster to fill the gap — ask the "
                        "person who should own it."
                    ),
                },
                "parent_slug": {"type": "string", "description": "Parent task slug (e.g. ACTA-128)."},
                "epic_slug": {
                    "type": "string",
                    "description": "Epic slug; may be in another project of the same workspace.",
                },
                "milestone_id": {
                    "type": "integer",
                    "description": (
                        "Commit the task to a milestone as it is created. The milestone "
                        "must cover this task's project — that scope is the whole reason "
                        "a milestone can be shared. Membership is never inferred from "
                        "dates, so a task with a due date near a milestone does not join "
                        "it by itself: say so here, or leave it out."
                    ),
                },
                "kind": {
                    "type": "string",
                    "enum": ["task", "epic"],
                    "description": "Default 'task'. An epic collects tasks and derives its own state from them.",
                },
                "label_names": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["project", "title"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_task_update",
        description=(
            "Update an existing task (partial / PATCH-style). "
            "Required: ``slug``. Any combination of optional fields: "
            "``title``, ``description``, ``status`` (``cancelled`` is the "
            "terminal 'won't do' state — distinct from done), ``priority``, "
            "``size`` (Fibonacci 1/2/3/5/8/13), ``due_date``, ``assignee_username`` "
            "**Always leave a size.** A task without one is invisible to the "
            "forecast, which falls back to counting tasks as if they were all "
            "the same work. If the person named a number, pass it with "
            "``size_from_user: true``. If they did not, estimate it yourself "
            "from the title and description and pass it without that flag — a "
            "consistent guess is worth more than a blank, and it is recorded "
            "as yours so a person can correct it. Never claim a number as the "
            "person's unless they actually said it. "
            "(``me`` for the authenticated user, ``null`` to clear), ``label_names`` (replaces the full "
            "label set; missing labels are auto-created — see ``acta_task_create``), "
            "``project`` (slug prefix of a project IN THE SAME WORKSPACE to move "
            "the task to — renumbers the slug, e.g. ACTA-12 → HRW-89, and moves "
            "any subtasks along; only top-level tasks can be moved); ``cycle`` "
            "(commit the task to a workspace cycle by its number, 'current' for "
            "the active cycle, or null for the backlog); ``parent_slug`` "
            "(re-parent an EXISTING task — pass a task slug in the same project "
            "to make this a subtask of it, or null to promote it back to a "
            "top-level task; depth is limited to one level, so the new parent "
            "must not itself be a subtask and this task must have no subtasks); "
            "``epic_slug`` (collect this task under an epic, or null to take it out; "
            "unlike a parent, the epic may be in another project of the same workspace, "
            "and a subtask may have both a parent and an epic). "
            "Same validation as create. Returns the updated task summary."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Task slug, e.g. ACTA-128."},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["planned", "ready", "to-do", "in-progress", "in-review", "done", "cancelled"],
                },
                "priority": {"type": "integer", "minimum": 0, "maximum": 4},
                "size": {"type": ["integer", "null"], "enum": [1, 2, 3, 5, 8, 13, None]},
                "size_from_user": {
                    "type": "boolean",
                    "description": (
                        "True only when the person named the estimate. Omit it when you "
                        "worked the number out yourself."
                    ),
                },
                "start_date": {"type": ["string", "null"]},
                "end_date": {"type": ["string", "null"]},
                "due_date": {"type": ["string", "null"]},
                "assignee_username": {
                    "type": ["string", "null"],
                    "description": "Username, ``me`` for the authenticated user, or null to unassign.",
                },
                "label_names": {"type": "array", "items": {"type": "string"}},
                "project": {"type": "string", "description": "Target project slug prefix (same workspace)."},
                "cycle": {
                    "type": ["integer", "string", "null"],
                    "description": "Cycle number, 'current', or null to clear to the backlog.",
                },
                "parent_slug": {
                    "type": ["string", "null"],
                    "description": (
                        "Parent task slug in the same project (e.g. ACTA-128), or null to promote "
                        "this task back to top level. Depth limit 1."
                    ),
                },
                "epic_slug": {
                    "type": ["string", "null"],
                    "description": (
                        "Epic slug anywhere in the workspace, or null to take the task out of its "
                        "epic. Unlike a parent, an epic may live in another project. To make this "
                        "task BE an epic, use ``acta_task_turn_into_epic`` — there is no ``kind`` "
                        "here, because that conversion moves subtasks and drops fields."
                    ),
                },
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_task_turn_into_epic",
        description=(
            "Turn an existing task into an epic. This is not a flag on the task — "
            "``acta_task_update`` has no ``kind`` for exactly that reason. Three things "
            "change together: the task's subtasks become the epic's first tasks, its "
            "deadline, size and cycle are dropped (an epic takes those from its tasks and "
            "nothing keeps the old values), and it leaves the board for the Epics tab. "
            "Called without ``confirm`` it changes NOTHING and returns ``{would: {...}}`` "
            "describing the result — show that to the user, then call again with "
            "``confirm=true``. Refused for a task that is already an epic, is a subtask, "
            "or sits in a workspace with epics turned off."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Task slug, e.g. ACTA-128."},
                "confirm": {
                    "type": "boolean",
                    "description": "Apply the change. Without it the call is a dry run.",
                },
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_task_turn_into_task",
        description=(
            "Turn an epic back into a plain task. Allowed while its tasks can go back to "
            "being its subtasks: every one of them in the epic's own project and none with "
            "subtasks of its own. This is a conversion back, NOT an undo — the deadline, "
            "size and cycle dropped when it became an epic are gone and do not return; the "
            "task lands on the status its work adds up to. Called without ``confirm`` it "
            "changes nothing and returns ``{would: {...}}``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Epic slug, e.g. BCK-214."},
                "confirm": {
                    "type": "boolean",
                    "description": "Apply the change. Without it the call is a dry run.",
                },
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_task_archive",
        description=(
            "Archive a task (soft delete — sets ``archived_at``). The task stays "
            "in the database and is excluded from default lists, but can still be "
            "fetched with ``acta_task_get`` and surfaced with ``include_archived: "
            "true`` in ``acta_tasks_list``. Required: ``slug``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string"},
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_task_link",
        description=(
            "Link two tasks. ``kind`` is one of: ``blocks`` (this task blocks "
            "the target — target can't start until this is done), ``blocked_by`` "
            "(this task is blocked by the target), ``related`` (non-blocking "
            "association, symmetric). Required: ``slug`` (acting task), "
            "``target_slug`` (the other task), ``kind``. Both tasks must be in "
            "the same workspace; a task can't link to itself; a blocks/blocked_by "
            "link can't create a direct circular block. Returns the acting task's "
            "summary."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Acting task slug, e.g. ACTA-128."},
                "target_slug": {"type": "string", "description": "The other task's slug, e.g. ACTA-200."},
                "kind": {"type": "string", "enum": ["blocks", "blocked_by", "related"]},
            },
            "required": ["slug", "target_slug", "kind"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_task_unlink",
        description=(
            "Remove a link between two tasks (inverse of ``acta_task_link``). "
            "Required: ``slug``, ``target_slug``, ``kind`` (blocks / blocked_by / "
            "related — must match how the link was created). Returns the acting "
            "task's summary."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string"},
                "target_slug": {"type": "string"},
                "kind": {"type": "string", "enum": ["blocks", "blocked_by", "related"]},
            },
            "required": ["slug", "target_slug", "kind"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_task_delete",
        description=(
            "HARD-delete a task (irreversible). Most flows want "
            "``acta_task_archive`` instead — archive keeps the row for "
            "audit / restore. Use delete only for genuine cleanup. "
            "Emits a ``task.deleted`` activity event with a snapshot of "
            "the key fields so the audit trail survives the row removal. "
            "Required: ``slug``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug": {"type": "string"},
            },
            "required": ["slug"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_tasks_bulk_delete",
        description=(
            "HARD-delete multiple tasks at once. Irreversible. Atomic — "
            "if any delete fails (e.g. slug not accessible), the whole "
            "batch rolls back. Each deletion emits a ``task.deleted`` "
            "event with a snapshot. Returns ``{count, deleted: [{deleted_slug, snapshot}, …]}``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slugs": {"type": "array", "minItems": 1, "items": {"type": "string"}},
            },
            "required": ["slugs"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_label_create",
        description=(
            "Create a label in a workspace the user belongs to. "
            "Required: ``workspace`` (slug), ``name``. Optional: ``color`` "
            "(hex string like ``#10b981``; defaults to neutral grey), ``group`` "
            "(name or id of an existing label group in the same workspace — "
            "create it first with ``acta_label_group_create``). "
            "Returns ``{id, name, color, workspace_slug, group_name}``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "name": {"type": "string"},
                "color": {"type": "string", "description": "Hex colour, e.g. '#10b981'."},
                "group": {"type": ["string", "integer"], "description": "Existing label-group name or id."},
            },
            "required": ["workspace", "name"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_label_update",
        description=(
            "Rename / recolor / (re)group a label. Required: ``id``. Optional: "
            "``name``, ``color``, ``group`` (existing group name/id, or ``null`` "
            "to ungroup) — at least one is needed. Returns the updated label."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "name": {"type": "string"},
                "color": {"type": "string"},
                "group": {
                    "type": ["string", "integer", "null"],
                    "description": "Existing label-group name or id; null to ungroup.",
                },
            },
            "required": ["id"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_label_delete",
        description=(
            "Hard-delete a label. Cascades to drop all task associations "
            "(M2M). Irreversible. Returns ``{deleted_id, name, workspace_slug}``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_tasks_bulk_create",
        description=(
            "Create multiple tasks in one atomic call. Check the batch against "
            "``acta_tasks_find_similar`` first, the way ``acta_task_create`` "
            "describes — a bulk call is where duplicates arrive in quantity. "
            "``tasks`` is a list of "
            "task specs — each has the same shape as ``acta_task_create`` "
            "arguments (project, title, etc.), and each carries the same "
            "obligation: size, assignee and priority on every one, plus due "
            "date, epic and milestone where the work has them. A batch is "
            "where blank fields arrive in quantity — if you cannot tell who "
            "owns a task or how urgent it is, ask the person once for the whole "
            "batch rather than filing twenty tasks nobody can plan. "
            "If ANY task fails validation, "
            "the WHOLE batch rolls back — partial creates never persist. "
            "Returns ``{count, created: [<task summary>, …]}``. Activity events "
            "fire for each successful task once the transaction commits."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "project": {"type": "string"},
                            "title": {"type": "string"},
                            "description": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": ["planned", "ready", "to-do", "in-progress", "in-review", "done"],
                            },
                            "priority": {"type": "integer", "minimum": 0, "maximum": 4},
                            "size": {"type": "integer", "enum": [1, 2, 3, 5, 8, 13]},
                            "start_date": {"type": "string"},
                            "end_date": {"type": "string"},
                            "due_date": {"type": "string"},
                            "assignee_username": {"type": "string"},
                            "parent_slug": {"type": "string"},
                            "label_names": {"type": "array", "items": {"type": "string"}},
                            # The description promises the same shape as
                            # acta_task_create, and additionalProperties is
                            # False — so anything missing here is a field the
                            # batch silently cannot carry.
                            "epic_slug": {"type": "string"},
                            "milestone_id": {"type": "integer"},
                            "size_from_user": {"type": "boolean"},
                            "kind": {"type": "string", "enum": ["task", "epic"]},
                        },
                        "required": ["project", "title"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["tasks"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_tasks_bulk_update",
        description=(
            "Update multiple tasks in one atomic call. ``updates`` is a list of "
            "patch specs — each has the same shape as ``acta_task_update`` "
            "arguments (``slug`` is required, every other field is optional), "
            "including ``parent_slug`` to re-parent existing tasks in bulk and "
            "``epic_slug`` to collect a batch under one epic. "
            "Atomic — if any patch fails, the whole batch rolls back. Returns "
            "``{count, updated: [<task summary>, …]}``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "updates": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "slug": {"type": "string"},
                            "title": {"type": "string"},
                            "description": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": ["planned", "ready", "to-do", "in-progress", "in-review", "done", "cancelled"],
                            },
                            "priority": {"type": "integer", "minimum": 0, "maximum": 4},
                            "size": {"type": ["integer", "null"], "enum": [1, 2, 3, 5, 8, 13, None]},
                            "start_date": {"type": ["string", "null"]},
                            "end_date": {"type": ["string", "null"]},
                            "due_date": {"type": ["string", "null"]},
                            "assignee_username": {"type": ["string", "null"]},
                            "label_names": {"type": "array", "items": {"type": "string"}},
                            "project": {"type": "string", "description": "Target project slug prefix."},
                            "cycle": {
                                "type": ["integer", "string", "null"],
                                "description": "Cycle number, 'current', or null for the backlog.",
                            },
                            "parent_slug": {
                                "type": ["string", "null"],
                                "description": "Parent task slug in the same project, or null to promote.",
                            },
                            "epic_slug": {
                                "type": ["string", "null"],
                                "description": (
                                    "Epic slug anywhere in the workspace, or null to take the task out of its epic."
                                ),
                            },
                        },
                        "required": ["slug"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["updates"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_tasks_bulk_archive",
        description=(
            "Archive multiple tasks at once. ``slugs`` is a list of task slugs "
            "(e.g. ['ACTA-128', 'ACTA-129']). Atomic — if any archive call "
            "fails, the whole batch rolls back. Already-archived tasks are "
            "left untouched (matches single-task behaviour). Returns "
            "``{count, archived: [<task summary>, …]}``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slugs": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "string"},
                },
            },
            "required": ["slugs"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_comment_create",
        description=(
            "Post a Markdown comment on a task. Required: ``task`` (slug), "
            "``body`` (non-empty Markdown). The comment is owned by the calling "
            "user. Returns ``{id, task_slug, author_username, body, created_at}``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Task slug, e.g. ACTA-128."},
                "body": {"type": "string"},
            },
            "required": ["task", "body"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_comment_update",
        description=(
            "Edit a task comment's body. Allowed only for the comment's author "
            "or a workspace admin/owner. Emits a ``comment.edited`` activity "
            "event. Required: ``id`` (comment id from ``acta_comments_list`` / "
            "``acta_task_get``), ``body`` (non-empty Markdown). Returns "
            "``{id, task_slug, author_username, body, updated_at}``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "Comment id."},
                "body": {"type": "string"},
            },
            "required": ["id", "body"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_comment_delete",
        description=(
            "Delete a task comment (irreversible — cascades to replies). Allowed "
            "only for the comment's author or a workspace admin/owner. Emits a "
            "``comment.deleted`` activity event. Required: ``id``. Returns "
            "``{deleted_id, task_slug}``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "Comment id."},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_project_update",
        description=(
            "Edit a project's metadata (NOT a status post — for that use "
            "``acta_project_post_update``). Required: ``slug_prefix`` (e.g. ACTA). "
            "Optional fields, written only when present: ``description`` (Markdown), "
            "``icon`` (curated Lucide name), ``icon_color`` (curated palette key) — "
            "editable by any workspace member; ``name``, ``lead_username`` (null to "
            "clear; must be a workspace member), ``archived`` (bool), "
            "``notify_members_only`` (bool) — workspace admin/owner only. Returns the "
            "updated project meta."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "slug_prefix": {"type": "string", "description": "Project slug prefix, e.g. ACTA."},
                "name": {"type": "string"},
                "description": {"type": "string", "description": "Markdown body."},
                "icon": {"type": "string", "description": "Curated Lucide icon name; empty clears."},
                "icon_color": {"type": "string", "description": "Curated palette key, e.g. 'violet'; empty clears."},
                "lead_username": {
                    "type": ["string", "null"],
                    "description": "Workspace member, ``me`` for the authenticated user, or null to clear.",
                },
                "archived": {"type": "boolean"},
                "notify_members_only": {"type": "boolean"},
            },
            "required": ["slug_prefix"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_project_post_update",
        description=(
            "Post a Linear-style status update on a project — the human-written "
            "health post surfaced on the project overview's Updates tab (distinct "
            "from the auto-tracked activity log; list them with "
            "``acta_project_updates_list``). Required: ``project`` (slug prefix), "
            "``health`` (on_track / at_risk / off_track / completed), ``body`` "
            "(non-empty Markdown). Authored by the calling user. Returns "
            "``{id, project_slug_prefix, health, body, author_username, created_at}``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Project slug prefix (e.g. ACTA)."},
                "health": {
                    "type": "string",
                    "enum": ["on_track", "at_risk", "off_track", "completed"],
                },
                "body": {"type": "string", "description": "Markdown body."},
            },
            "required": ["project", "health", "body"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_project_create",
        description=(
            "Create a project in a workspace (workspace admin/owner only). "
            "Required: ``workspace`` (slug), ``name``, ``slug_prefix`` (2–6 "
            "uppercase Latin letters — immutable in practice; prefixes every "
            "task slug, e.g. UI-12). Optional: ``description`` (Markdown), "
            "``icon`` (curated Lucide name), ``icon_color`` (curated palette "
            "key), ``lead_username`` (a workspace member, or ``me`` for the "
            "authenticated user), ``member_usernames`` "
            "(list of workspace members). Returns the created project payload."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "description": "Workspace slug."},
                "name": {"type": "string"},
                "slug_prefix": {"type": "string", "description": "2–6 uppercase Latin letters, e.g. UI."},
                "description": {"type": "string", "description": "Markdown body."},
                "icon": {"type": "string", "description": "Curated Lucide icon name."},
                "icon_color": {"type": "string", "description": "Curated palette key, e.g. 'violet'."},
                "lead_username": {
                    "type": "string",
                    "description": "Workspace member, or ``me`` for the authenticated user.",
                },
                "member_usernames": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Workspace members; ``me`` stands for the authenticated user.",
                },
            },
            "required": ["workspace", "name", "slug_prefix"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="acta_label_group_create",
        description=(
            "Create a label group in a workspace (workspace admin/owner only). "
            "Groups categorise labels in pickers (e.g. 'Type', 'Area'). Required: "
            "``workspace`` (slug), ``name``. Optional: ``description``, "
            "``is_exclusive`` (bool — a task may carry at most one label from an "
            "exclusive group, e.g. 'Type'). Idempotent on (workspace, name). Then "
            "pass the group name to ``acta_label_create``/``acta_label_update`` via "
            "their ``group`` argument. Returns ``{id, name, workspace_slug, "
            "is_exclusive, created}``."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "description": "Workspace slug."},
                "name": {"type": "string"},
                "description": {"type": "string"},
                "is_exclusive": {"type": "boolean"},
            },
            "required": ["workspace", "name"],
            "additionalProperties": False,
        },
    ),
]


def _resolve_workspace(user: User, slug: str):
    """Look up a workspace by slug, scoped to user's memberships."""
    from apps.workspaces.models import Workspace

    try:
        return Workspace.objects.get(slug=slug, id__in=user_workspace_ids(user))
    except Workspace.DoesNotExist:
        raise ValueError(f"Workspace {slug!r} not found or not accessible to this user.")


def _serialize_label(label) -> dict[str, Any]:
    return {
        "id": label.id,
        "name": label.name,
        "color": label.color,
        "workspace_slug": label.workspace.slug,
        "group_name": label.group.name if label.group_id else None,
    }


def _resolve_label_group(workspace, value):
    """Resolve a label-group reference (name or numeric id) within ``workspace``.

    Returns the matching :class:`~apps.labels.models.LabelGroup`. Raises
    ``ValueError`` when it doesn't exist — groups carry semantics
    (``is_exclusive``) so they're created explicitly via
    ``acta_label_group_create``, never auto-minted here.
    """
    from apps.labels.models import LabelGroup

    try:
        if isinstance(value, int) or (isinstance(value, str) and value.strip().isdigit()):
            return LabelGroup.objects.get(id=int(value), workspace=workspace)
        return LabelGroup.objects.get(name=str(value).strip(), workspace=workspace)
    except LabelGroup.DoesNotExist:
        raise ValueError(
            f"Label group {value!r} not found in this workspace — create it first with acta_label_group_create."
        )


def label_create(user: User, arguments: dict[str, Any]) -> Any:
    """Create a label in a workspace the user belongs to.

    Required: ``workspace`` (slug), ``name``. Optional: ``color`` (hex
    string like ``#10b981`` — defaults to a neutral grey if omitted),
    ``group`` (name or id of an existing :class:`LabelGroup` in the same
    workspace — create it first with ``acta_label_group_create``).
    """
    from apps.labels.models import Label

    args = arguments or {}
    ws_slug = args.get("workspace")
    name = (args.get("name") or "").strip()
    if not ws_slug or not name:
        raise ValueError("Arguments 'workspace' (slug) and 'name' are required.")
    workspace = _resolve_workspace(user, ws_slug)
    color = (args.get("color") or "").strip() or "#9ca3af"
    group = _resolve_label_group(workspace, args["group"]) if args.get("group") else None
    label = Label.objects.create(workspace=workspace, name=name, color=color, group=group)
    return _serialize_label(label)


def label_update(user: User, arguments: dict[str, Any]) -> Any:
    """Rename / recolor / (re)group an existing label.

    Optional ``group`` assigns the label to a group (name or id in the same
    workspace); pass ``null`` to ungroup it.
    """
    from apps.labels.models import Label

    args = arguments or {}
    label_id = args.get("id")
    if not label_id:
        raise ValueError("Argument 'id' is required.")
    try:
        label = Label.objects.select_related("workspace", "group").get(
            id=label_id,
            workspace_id__in=user_workspace_ids(user),
        )
    except Label.DoesNotExist:
        raise ValueError(f"Label id={label_id} not found or not accessible to this user.")

    updates: list[str] = []
    if "name" in args:
        new_name = (args["name"] or "").strip()
        if not new_name:
            raise ValueError("Label name must be non-empty.")
        label.name = new_name
        updates.append("name")
    if "color" in args:
        label.color = (args["color"] or "").strip() or label.color
        updates.append("color")
    if "group" in args:
        gv = args["group"]
        clears = gv is None or (isinstance(gv, str) and gv.strip().lower() in ("", "null", "none"))
        label.group = None if clears else _resolve_label_group(label.workspace, gv)
        updates.append("group")
    if updates:
        label.save(update_fields=updates)
    return _serialize_label(label)


def label_delete(user: User, arguments: dict[str, Any]) -> Any:
    """Hard-delete a label. Removes all task associations (M2M cascade).

    Irreversible. Returns ``{deleted_id, name, workspace_slug}``.
    """
    from apps.labels.models import Label

    args = arguments or {}
    label_id = args.get("id")
    if not label_id:
        raise ValueError("Argument 'id' is required.")
    try:
        label = Label.objects.select_related("workspace").get(
            id=label_id,
            workspace_id__in=user_workspace_ids(user),
        )
    except Label.DoesNotExist:
        raise ValueError(f"Label id={label_id} not found or not accessible to this user.")
    snapshot = _serialize_label(label)
    label.delete()
    return {"deleted_id": snapshot["id"], "name": snapshot["name"], "workspace_slug": snapshot["workspace_slug"]}


def label_group_create(user: User, arguments: dict[str, Any]) -> Any:
    """Create a label group in a workspace the user administers.

    Required: ``workspace`` (slug), ``name``. Optional: ``description``,
    ``is_exclusive`` (bool — at most one label from this group per task, e.g.
    a "Type" group). Workspace admin/owner only. Idempotent on
    ``(workspace, name)`` — re-creating an existing group returns it.
    Returns ``{id, name, workspace_slug, is_exclusive, created}``.
    """
    from apps.labels.models import LabelGroup

    args = arguments or {}
    ws_slug = args.get("workspace")
    name = (args.get("name") or "").strip()
    if not ws_slug or not name:
        raise ValueError("Arguments 'workspace' (slug) and 'name' are required.")
    workspace = _resolve_workspace(user, ws_slug)
    if not is_workspace_admin(user, workspace):
        raise ValueError("Only workspace admins can create label groups.")
    group, created = LabelGroup.objects.get_or_create(
        workspace=workspace,
        name=name,
        defaults={
            "description": (args.get("description") or ""),
            "is_exclusive": bool(args.get("is_exclusive")),
        },
    )
    return {
        "id": group.id,
        "name": group.name,
        "workspace_slug": workspace.slug,
        "is_exclusive": group.is_exclusive,
        "created": created,
    }


def project_create(user: User, arguments: dict[str, Any]) -> Any:
    """Create a project in a workspace the user administers.

    Required: ``workspace`` (slug), ``name``, ``slug_prefix`` (2–6 uppercase
    Latin letters; immutable in practice — it prefixes every task slug, e.g.
    ``UI-12``). Optional: ``description`` (Markdown), ``icon`` (curated Lucide
    name), ``icon_color`` (curated palette key), ``lead_username`` (a workspace
    member), ``member_usernames`` (list of workspace members). Workspace
    admin/owner only. Returns the created project payload.
    """
    from django.core.exceptions import ValidationError

    from apps.projects.icons import is_curated, is_curated_color
    from apps.projects.models import Project

    args = arguments or {}
    ws_slug = args.get("workspace")
    name = (args.get("name") or "").strip()
    slug_prefix = (args.get("slug_prefix") or "").strip()
    if not ws_slug or not name or not slug_prefix:
        raise ValueError("Arguments 'workspace' (slug), 'name', and 'slug_prefix' are required.")
    workspace = _resolve_workspace(user, ws_slug)
    if not is_workspace_admin(user, workspace):
        raise ValueError("Only workspace admins can create projects.")

    project = Project(workspace=workspace, name=name, slug_prefix=slug_prefix)
    if args.get("description"):
        project.description = args["description"]
    if args.get("icon"):
        icon = args["icon"].strip()
        if icon and not is_curated(icon):
            raise ValueError(f"Icon {icon!r} is not in the curated Lucide set.")
        project.icon = icon
    if args.get("icon_color"):
        color = args["icon_color"].strip()
        if color and not is_curated_color(color):
            raise ValueError(f"Icon color {color!r} is not in the curated palette.")
        project.icon_color = color

    lead_username = args.get("lead_username")
    if lead_username:
        lead = resolve_user_reference(user, lead_username)
        if not workspace.members.filter(pk=lead.pk).exists():
            raise ValueError("Lead must be a member of the project's workspace.")
        project.lead = lead

    try:
        project.full_clean()
    except ValidationError as exc:
        raise ValueError(f"Project validation failed: {exc.message_dict}")
    project.save()

    member_names = args.get("member_usernames") or []
    if member_names:
        members = [resolve_user_reference(user, u) for u in member_names]
        outsiders = [m.username for m in members if not workspace.members.filter(pk=m.pk).exists()]
        if outsiders:
            raise ValueError(f"Not members of this workspace: {outsiders}")
        project.members.set(members)

    return {
        "id": project.id,
        "slug_prefix": project.slug_prefix,
        "name": project.name,
        "description": project.description or "",
        "icon": project.icon or "",
        "icon_color": project.icon_color or "",
        "workspace_slug": workspace.slug,
        "lead_username": project.lead.username if project.lead_id else None,
        "archived": project.archived,
    }


CALLABLES: dict[str, Callable[[User, dict[str, Any]], Any]] = {
    "acta_milestone_create": milestone_create,
    "acta_milestone_update": milestone_update,
    "acta_milestone_close": milestone_close,
    "acta_milestone_reopen": milestone_reopen,
    "acta_milestone_delete": milestone_delete,
    "acta_tasks_set_milestone": tasks_set_milestone,
    "acta_task_create": task_create,
    "acta_task_update": task_update,
    "acta_task_turn_into_epic": task_turn_into_epic,
    "acta_task_turn_into_task": task_turn_into_task,
    "acta_task_archive": task_archive,
    "acta_task_link": task_link,
    "acta_task_unlink": task_unlink,
    "acta_task_delete": task_delete,
    "acta_comment_create": comment_create,
    "acta_tasks_bulk_create": tasks_bulk_create,
    "acta_tasks_bulk_update": tasks_bulk_update,
    "acta_tasks_bulk_archive": tasks_bulk_archive,
    "acta_tasks_bulk_delete": tasks_bulk_delete,
    "acta_label_create": label_create,
    "acta_label_update": label_update,
    "acta_label_delete": label_delete,
    "acta_comment_update": comment_update,
    "acta_comment_delete": comment_delete,
    "acta_project_update": project_update,
    "acta_project_post_update": project_post_update,
    "acta_project_create": project_create,
    "acta_label_group_create": label_group_create,
}


__all__ = ["TOOLS", "CALLABLES"]
