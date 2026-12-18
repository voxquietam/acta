"""Proposal mode: an agent proposes a batch of task changes, a person decides.

An agent that wants to re-plan an epic, triage a backlog or cut a
milestone's scope files the changes with ``acta_proposal action=create``
instead of applying them. Each item is an ``acta_task_save`` argument
object — with ``slug`` it changes that task, without it creates one — so
a proposal can say exactly what one call would. Nothing is written to the
tasks until a person applies it.

At proposal time every changed field's current value is recorded as
``before``; the item carries both sides, which is the diff the person
reviews. At apply time the current value is compared with ``before``
again: if someone changed the field in between, the item is a conflict
and is not applied unless the reviewer forces it. The items chosen are
applied in one transaction under the reviewer's name, so a refused item
rolls back the rest and the whole batch can be undone as one agent
session. See docs/decisions/0046-mcp-phase-3.md.
"""

from __future__ import annotations

import re
from typing import Any

from django.db import transaction
from django.utils import timezone

from .models import AgentProposal, AgentSessionEntry

ITEM_PENDING = "pending"
ITEM_APPLIED = "applied"
ITEM_REJECTED = "rejected"

#: Most changes one proposal carries; more is a plan, not a review.
MAX_ITEMS = 100

#: ``$2``: the key of the task item 2 of the same proposal creates.
_ITEM_REF = re.compile(r"^\$(\d+)$")

#: Keys that add to a task rather than replace a value, so have no "before".
_ADDITIVE = {
    "link",
    "unlink",
    "comment",
}


def _allowed_keys(op: str) -> set[str]:
    """Return the ``acta_task_save`` arguments a proposal item may carry.

    Args:
        op: ``create`` or ``update``.

    Returns:
        The argument names.
    """
    from apps.mcp.tools.catalog import _TASK_CREATE_FIELDS, _TASK_EXTRAS, _TASK_UPDATE_FIELDS

    if op == "create":
        return _TASK_CREATE_FIELDS | _TASK_EXTRAS | {"cycle"}
    return _TASK_UPDATE_FIELDS | _TASK_EXTRAS | {"slug", "milestone", "archived"}


def current_value(task, key: str):
    """Return a task's value for an ``acta_task_save`` argument, as the agent would send it.

    Args:
        task: The task.
        key: The argument name.

    Returns:
        A JSON-friendly value comparable with what the agent proposes.
    """
    if key in ("due_date", "start_date", "end_date"):
        value = getattr(task, key)
        return value.isoformat() if value else None
    if key == "assignee":
        return task.assignee.username if task.assignee_id else None
    if key == "labels":
        return sorted(label.name for label in task.labels.all())
    if key in ("parent", "epic"):
        other = getattr(task, key)
        return other.slug if other is not None else None
    if key == "milestone":
        return task.milestone_id
    if key == "cycle":
        return task.cycle.number if task.cycle_id else None
    if key == "project":
        return task.project.slug_prefix
    if key == "archived":
        return task.archived_at is not None
    return getattr(task, key)


def _comparable(key: str, value):
    """Normalise a proposed value so it compares equal to :func:`current_value`.

    Args:
        key: The argument name.
        value: The proposed value.

    Returns:
        The value in :func:`current_value`'s shape.
    """
    from apps.tasks.spec import normalise_checklist

    if key == "labels":
        return sorted(value or [])
    if key in ("plan", "done_criteria"):
        return normalise_checklist(value, key)
    if key in ("parent", "epic", "project") and isinstance(value, str):
        return value.upper()
    return value


def _build_item(user, index: int, raw) -> tuple[dict[str, Any], int]:
    """Check one proposed change and record what it would replace.

    Args:
        user: The proposer.
        index: Position in the list, for error messages.
        raw: The ``acta_task_save`` argument object.

    Returns:
        ``(item, workspace_id)``.

    Raises:
        ValueError: On a malformed item, an unknown task or project, or a
            field the operation does not take.
    """
    from apps.mcp.tools._shared import resolve_project, resolve_task, resolve_user_reference

    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"Item {index} is not an acta_task_save argument object.")
    args = dict(raw)
    op = "update" if args.get("slug") else "create"
    if op == "update" and _ITEM_REF.match(str(args["slug"])):
        raise ValueError(f"Item {index}: put what a new task needs in the item that creates it, not in a later update.")
    for ref in _refs(args):
        if ref >= index:
            raise ValueError(f"Item {index} refers to ${ref}; it can only refer to a task an earlier item creates.")
    unknown = sorted(set(args) - _allowed_keys(op))
    if unknown:
        raise ValueError(f"Item {index} ({op}) does not take {', '.join(unknown)}.")
    if "assignee" in args and args["assignee"] == "me":
        args["assignee"] = user.username
    if args.get("assignee"):
        resolve_user_reference(user, args["assignee"])
    if op == "create":
        if not args.get("project") or not str(args.get("title") or "").strip():
            raise ValueError(f"Item {index} creates a task: it needs project and title.")
        project = resolve_project(user, args["project"])
        return {"op": op, "args": args, "status": ITEM_PENDING, "title": args["title"]}, project.workspace_id
    task = resolve_task(user, args["slug"])
    before, changes = {}, {}
    for key, value in args.items():
        if key == "slug" or key in _ADDITIVE:
            continue
        old = current_value(task, key)
        new = _comparable(key, value)
        if old != new:
            before[key] = old
            changes[key] = new
    if not changes and not (set(args) & _ADDITIVE):
        raise ValueError(f"Item {index} changes nothing on {task.slug}: every value is already as proposed.")
    item = {
        "op": op,
        "slug": task.slug,
        "title": task.title,
        "args": args,
        "before": before,
        "after": changes,
        "status": ITEM_PENDING,
    }
    return item, task.project.workspace_id


def _refs(value) -> list[int]:
    """Return the item numbers a value refers to with ``$n``.

    Args:
        value: An item's arguments, or any part of them.

    Returns:
        The referred item numbers.
    """
    if isinstance(value, str):
        match = _ITEM_REF.match(value)
        return [int(match.group(1))] if match else []
    if isinstance(value, list):
        return [ref for entry in value for ref in _refs(entry)]
    if isinstance(value, dict):
        return [ref for entry in value.values() for ref in _refs(entry)]
    return []


def _substitute(value, results: dict[int, str]):
    """Replace ``$n`` references with the keys the run created.

    Args:
        value: An item's arguments, or any part of them.
        results: Item number → key of the task it created in this run.

    Returns:
        The value with every reference replaced.

    Raises:
        ValueError: When a reference names an item not applied in this run.
    """
    if isinstance(value, str):
        match = _ITEM_REF.match(value)
        if not match:
            return value
        ref = int(match.group(1))
        if ref not in results:
            raise ValueError(f"${ref} names a task that is not being created in this run; apply item {ref} too.")
        return results[ref]
    if isinstance(value, list):
        return [_substitute(entry, results) for entry in value]
    if isinstance(value, dict):
        return {key: _substitute(entry, results) for key, entry in value.items()}
    return value


def create_proposal(scope, *, title: str, items, summary: str = "", to=None, task=None) -> AgentProposal:
    """File a batch of task changes for a person to review.

    Args:
        scope: The caller's :class:`AgentScope`.
        title: What the proposal does.
        items: ``acta_task_save`` argument objects.
        summary: Why, in Markdown.
        to: The :class:`User` who should review it; the caller by default.
        task: The task the proposal is about as a whole.

    Returns:
        The proposal.

    Raises:
        ValueError: On an empty or oversized list, a bad item, or items
            spanning more than one workspace.
    """
    from .services import current_session_id

    user = scope.user
    if not str(title or "").strip():
        raise ValueError("A proposal needs a title: what it changes, in a line.")
    if not isinstance(items, list) or not items:
        raise ValueError("'items' must be a non-empty list of acta_task_save argument objects.")
    if len(items) > MAX_ITEMS:
        raise ValueError(f"A proposal carries at most {MAX_ITEMS} changes; split it.")
    built, workspaces = [], set()
    for index, raw in enumerate(items):
        item, workspace_id = _build_item(user, index, raw)
        item["index"] = index
        built.append(item)
        workspaces.add(workspace_id)
    if task is not None:
        workspaces.add(task.project.workspace_id)
    if len(workspaces) != 1:
        raise ValueError("Every change of one proposal must be in the same workspace.")
    workspace_id = workspaces.pop()
    if to is not None and not to.workspace_memberships.filter(workspace_id=workspace_id).exists():
        raise ValueError(f"{to.username!r} is not a member of this workspace.")
    session_id = current_session_id(create=True)
    proposal = AgentProposal.objects.create(
        workspace_id=workspace_id,
        session_id=session_id,
        task=task,
        proposed_by=user,
        addressed_to=to or user,
        title=title.strip()[:200],
        summary=(summary or "").strip(),
        items=built,
    )
    if session_id is not None:
        AgentSessionEntry.objects.create(
            session_id=session_id,
            kind=AgentSessionEntry.KIND_NOTE,
            text=f"Proposed #{proposal.id}: {proposal.title} ({len(built)} changes)",
        )
    return proposal


def can_decide(user, proposal: AgentProposal) -> bool:
    """Return whether ``user`` may apply or reject a proposal.

    The reviewer it is addressed to, the proposer, and the workspace's
    admins may.

    Args:
        user: The person.
        proposal: The proposal.

    Returns:
        ``True`` when allowed.
    """
    from apps.workspaces.models import WorkspaceMember

    if user.id in (proposal.addressed_to_id, proposal.proposed_by_id):
        return True
    return WorkspaceMember.objects.filter(
        user=user,
        workspace_id=proposal.workspace_id,
        role__in=[
            WorkspaceMember.OWNER,
            WorkspaceMember.ADMIN,
        ],
    ).exists()


def _selected(proposal: AgentProposal, indexes) -> list[dict[str, Any]]:
    """Return the pending items the reviewer picked.

    Args:
        proposal: The proposal.
        indexes: Item positions, or ``None`` for every pending item.

    Returns:
        The picked items, in order.

    Raises:
        ValueError: On a position that does not exist or is not pending.
    """
    pending = {item["index"]: item for item in proposal.items if item["status"] == ITEM_PENDING}
    if indexes is None:
        return list(pending.values())
    if not isinstance(indexes, list) or not indexes:
        raise ValueError("'items' is a list of item numbers to apply; leave it out to apply all of them.")
    picked = []
    for index in indexes:
        if index not in pending:
            raise ValueError(f"Item {index} is not a pending change of proposal #{proposal.id}.")
        picked.append(pending[index])
    return picked


def conflicts(user, items) -> list[dict[str, Any]]:
    """Return the fields changed by someone since the proposal was made.

    Args:
        user: The reviewer, whose access resolves the tasks.
        items: The items about to be applied.

    Returns:
        ``[{index, slug, field, proposed_over, now}]``.
    """
    from apps.mcp.tools._shared import resolve_task

    found = []
    for item in items:
        if item["op"] != "update" or not item.get("before"):
            continue
        try:
            task = resolve_task(user, item["slug"])
        except ValueError:
            found.append({"index": item["index"], "slug": item["slug"], "field": None, "now": "gone"})
            continue
        for key, old in item["before"].items():
            now = current_value(task, key)
            if now != old:
                found.append(
                    {"index": item["index"], "slug": item["slug"], "field": key, "proposed_over": old, "now": now},
                )
    return found


def apply_proposal(proposal: AgentProposal, *, user, indexes=None, force: bool = False, note: str = "") -> dict:
    """Apply the chosen changes of a proposal, all or nothing; reject the rest.

    Args:
        proposal: An open proposal.
        user: The reviewer; the changes are logged under their name.
        indexes: Item positions to apply; ``None`` applies all pending.
        force: Apply items whose fields someone changed since.
        note: What the reviewer says.

    Returns:
        ``{applied: [...], rejected: [...]}``, or ``{conflicts: [...]}``
        when nothing was applied because of them.

    Raises:
        PermissionError: When ``user`` may not decide.
        ValueError: When the proposal is closed, an index is wrong, or a
            change is refused (nothing is applied then).
    """
    from apps.mcp.tools.catalog import task_save

    if not can_decide(user, proposal):
        raise PermissionError("Only the reviewer, the proposer or a workspace admin can apply a proposal.")
    if proposal.status != AgentProposal.STATUS_OPEN:
        raise ValueError(f"Proposal #{proposal.id} is {proposal.status}, not open.")
    picked = _selected(proposal, indexes)
    if not force:
        found = conflicts(user, picked)
        if found:
            return {
                "applied": [],
                "conflicts": found,
                "note": "Nothing applied: these fields changed since the proposal. Show them to the person; "
                "apply again with force=true to overwrite, or leave those items out.",
            }
    picked_ids = {item["index"] for item in picked}
    applied = []
    created: dict[int, str] = {}
    with transaction.atomic():
        for item in picked:
            try:
                result = task_save(user, _substitute(dict(item["args"]), created))
            except Exception as exc:
                raise ValueError(f"Item {item['index']} ({item.get('slug') or item['title']}) was refused: {exc}")
            item["status"] = ITEM_APPLIED
            item["result"] = result["slug"]
            if item["op"] == "create":
                created[item["index"]] = result["slug"]
            applied.append({"index": item["index"], "slug": result["slug"]})
        rejected = []
        for item in proposal.items:
            if item["status"] == ITEM_PENDING and item["index"] not in picked_ids:
                item["status"] = ITEM_REJECTED
                rejected.append(item["index"])
        proposal.status = AgentProposal.STATUS_APPLIED if not rejected else AgentProposal.STATUS_PARTIAL
        if not applied:
            proposal.status = AgentProposal.STATUS_REJECTED
        proposal.decided_by = user
        proposal.decided_at = timezone.now()
        proposal.note = (note or "").strip()
        proposal.save(update_fields=["items", "status", "decided_by", "decided_at", "note"])
        _log_decision(proposal, user, f"applied {len(applied)}, rejected {len(rejected)}")
    return {"applied": applied, "rejected": rejected}


def reject_proposal(proposal: AgentProposal, *, user, note: str = "", withdraw: bool = False) -> AgentProposal:
    """Reject (or, for the proposer, withdraw) every pending change.

    Args:
        proposal: An open proposal.
        user: The person deciding.
        note: Why.
        withdraw: The proposer takes it back rather than a reviewer refusing it.

    Returns:
        The proposal.

    Raises:
        PermissionError: When ``user`` may not decide, or withdraws another's proposal.
        ValueError: When the proposal is not open.
    """
    if withdraw and user.id != proposal.proposed_by_id:
        raise PermissionError("Only the person whose agent proposed it can withdraw a proposal.")
    if not can_decide(user, proposal):
        raise PermissionError("Only the reviewer, the proposer or a workspace admin can reject a proposal.")
    if proposal.status != AgentProposal.STATUS_OPEN:
        raise ValueError(f"Proposal #{proposal.id} is {proposal.status}, not open.")
    for item in proposal.items:
        if item["status"] == ITEM_PENDING:
            item["status"] = ITEM_REJECTED
    proposal.status = AgentProposal.STATUS_WITHDRAWN if withdraw else AgentProposal.STATUS_REJECTED
    proposal.decided_by = user
    proposal.decided_at = timezone.now()
    proposal.note = (note or "").strip()
    proposal.save(update_fields=["items", "status", "decided_by", "decided_at", "note"])
    _log_decision(proposal, user, proposal.status)
    return proposal


def _log_decision(proposal: AgentProposal, user, outcome: str) -> None:
    """Write the decision to the proposing session's log, where its agent reads it.

    Args:
        proposal: The proposal.
        user: Who decided.
        outcome: What happened, in a few words.
    """
    if proposal.session_id is None:
        return
    text = f"Proposal #{proposal.id} {outcome} by {user.username}"
    if proposal.note:
        text += f": {proposal.note}"
    AgentSessionEntry.objects.create(session_id=proposal.session_id, kind=AgentSessionEntry.KIND_ANSWER, text=text)


def serialize_proposal(proposal: AgentProposal, *, detail: bool = True) -> dict[str, Any]:
    """Return a proposal as an MCP payload.

    Args:
        proposal: The proposal, with people and task loaded.
        detail: Include every item with its diff.

    Returns:
        The proposal's fields and, with ``detail``, its items.
    """
    counts: dict[str, int] = {}
    for item in proposal.items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    payload: dict[str, Any] = {
        "id": proposal.id,
        "title": proposal.title,
        "status": proposal.status,
        "proposed_by": proposal.proposed_by.username,
        "to": proposal.addressed_to.username if proposal.addressed_to_id else None,
        "task": proposal.task.slug if proposal.task_id else None,
        "created_at": proposal.created_at.isoformat() if proposal.created_at else None,
        "counts": counts,
    }
    if proposal.decided_at:
        payload["decided_by"] = proposal.decided_by.username if proposal.decided_by_id else None
        payload["decided_at"] = proposal.decided_at.isoformat()
        payload["note"] = proposal.note or None
    if detail:
        payload["summary"] = proposal.summary or None
        payload["items"] = [
            {
                "index": item["index"],
                "op": item["op"],
                "slug": item.get("slug"),
                "title": item.get("title"),
                "status": item["status"],
                **({"before": item["before"], "after": item["after"]} if item["op"] == "update" else {}),
                **({"fields": item["args"]} if item["op"] == "create" else {}),
                **({k: item["args"][k] for k in _ADDITIVE if k in item["args"]}),
                **({"result": item["result"]} if item.get("result") else {}),
            }
            for item in proposal.items
        ]
    return payload


def open_proposals_for(user):
    """Return the open proposals waiting on ``user``'s review, newest first.

    Args:
        user: The reviewer.

    Returns:
        A queryset of :class:`AgentProposal`.
    """
    return (
        AgentProposal.objects.filter(addressed_to=user, status=AgentProposal.STATUS_OPEN)
        .select_related("proposed_by", "addressed_to", "task__project")
        .order_by("-created_at")
    )
