"""Briefs an agent reads before planning: an epic's context, a milestone's state.

Each function gathers rows the user's own assistant turns into prose
through a prompt (:mod:`apps.mcp.prompts`); none of them calls a model.

* :func:`epic_context` — what an agent working on one task of an epic
  should know: the epic's goal and criteria, the decisions people made
  for it, what the finished sibling tasks did, what is still open.
* :func:`epic_review` — the whole epic laid out for "how far are we
  really" and "what is missing": every task with its spec progress and
  the agents' summaries, plus the signals a gap finder reads.
* :func:`milestone_brief` — what is left, what blocks it, the forecast
  and its warning, ready for a briefing or a scope trade-off.
* :func:`release_notes` — the closed work of a milestone with the
  agents' summaries, for a changelog draft.

See docs/decisions/0046-mcp-phase-3.md.
"""

from __future__ import annotations

import re
from typing import Any

from django.db.models import Prefetch, Q

from apps.accounts.models import User
from apps.mcp.tools._shared import resolve_milestone, resolve_task, task_url
from apps.tasks.models import Task
from apps.tasks.spec import checklist_progress

#: Characters of a description or summary a brief keeps.
TEXT_LIMIT = 600

#: Rows of each list a brief keeps.
LIST_LIMIT = 30

#: Words in an epic's goal that a gap finder checks the task titles for.
_GAP_SIGNALS = {
    "tests": re.compile(r"\b(test|tests|testing|pytest|vitest|qa|e2e)\b", re.IGNORECASE),
    "migration": re.compile(r"\b(migration|migrate|schema|backfill)\b", re.IGNORECASE),
    "docs": re.compile(r"\b(doc|docs|documentation|adr|readme|changelog|guide)\b", re.IGNORECASE),
    "deploy": re.compile(r"\b(deploy|release|rollout|feature flag)\b", re.IGNORECASE),
}


def _clip(text: str | None, limit: int = TEXT_LIMIT) -> str | None:
    """Return ``text`` stripped and cut to ``limit`` characters, or ``None``.

    Args:
        text: The text.
        limit: Most characters kept.

    Returns:
        The clipped text with an ellipsis when cut, or ``None`` when empty.
    """
    text = (text or "").strip()
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _latest_summaries(task_ids) -> dict[int, str]:
    """Return the latest agent-session summary per task.

    Args:
        task_ids: The tasks.

    Returns:
        Task id → the summary of the newest finished session that wrote one.
    """
    from apps.agents.models import AgentSession

    summaries: dict[int, str] = {}
    rows = (
        AgentSession.objects.filter(task_id__in=list(task_ids), reverted_at__isnull=True)
        .exclude(summary="")
        .order_by("task_id", "-started_at")
        .values_list("task_id", "summary")
    )
    for task_id, summary in rows:
        summaries.setdefault(task_id, summary)
    return summaries


def _decisions(task_ids) -> list[dict[str, Any]]:
    """Return the answered agent questions about these tasks, newest first.

    Args:
        task_ids: The tasks.

    Returns:
        ``[{task, question, answer, by, at}]``.
    """
    from apps.agents.models import AgentDecision

    rows = (
        AgentDecision.objects.filter(task_id__in=list(task_ids), status=AgentDecision.STATUS_ANSWERED)
        .select_related("task__project", "answered_by")
        .order_by("-answered_at")[:LIST_LIMIT]
    )
    return [
        {
            "task": decision.task.slug if decision.task_id else None,
            "question": _clip(decision.question, 300),
            "answer": _clip(decision.answer, 300),
            "by": decision.answered_by.username if decision.answered_by_id else None,
            "at": decision.answered_at.isoformat() if decision.answered_at else None,
        }
        for decision in rows
    ]


def _member_row(task, summaries: dict[int, str]) -> dict[str, Any]:
    """Return one epic member as a brief row.

    Args:
        task: The member, with ``project__workspace`` and ``assignee`` loaded.
        summaries: Task id → latest agent summary.

    Returns:
        Key, title, status, owner, spec progress and the agent's summary.
    """
    row: dict[str, Any] = {
        "slug": task.slug,
        "url": task_url(task),
        "title": task.title,
        "status": task.status,
        "assignee": task.assignee.username if task.assignee_id else None,
    }
    if task.done_criteria:
        row["done_criteria"] = checklist_progress(task.done_criteria)
    if task.plan:
        row["plan"] = checklist_progress(task.plan)
    if summary := summaries.get(task.id):
        row["agent_summary"] = _clip(summary, 300)
    return row


def _epic_of(task):
    """Return the epic a task belongs to, through its parent if need be.

    Args:
        task: The task.

    Returns:
        The epic, or ``None``.
    """
    if task.epic_id:
        return task.epic
    if task.parent_id and task.parent.epic_id:
        return task.parent.epic
    return None


def epic_context(task) -> dict[str, Any] | None:
    """Return what an agent working on one task of an epic should know.

    Args:
        task: The task being worked on.

    Returns:
        The epic's goal, criteria, decisions, finished and open siblings,
        or ``None`` when the task belongs to no epic.
    """
    epic = _epic_of(task)
    if epic is None:
        return None
    members = list(
        epic.epic_members()
        .exclude(pk=task.pk)
        .select_related("project__workspace", "assignee")
        .order_by("project__slug_prefix", "number"),
    )
    summaries = _latest_summaries([member.id for member in members])
    done = [member for member in members if member.status == Task.STATUS_DONE]
    open_ = [member for member in members if member.status != Task.STATUS_DONE]
    done_count, total = epic.epic_counts
    return {
        "epic": epic.slug,
        "title": epic.title,
        "goal": _clip(epic.description, 1500),
        "done_criteria": epic.done_criteria or [],
        "progress": {"done": done_count, "total": total},
        "decisions": _decisions([epic.id, task.id, *[member.id for member in members]]),
        "done_siblings": [_member_row(member, summaries) for member in done[:LIST_LIMIT]],
        "open_siblings": [_member_row(member, summaries) for member in open_[:LIST_LIMIT]],
    }


def epic_review(user: User, ref: str) -> dict[str, Any]:
    """Lay an epic out for a progress review and a gap check.

    Args:
        user: The caller.
        ref: The epic's key.

    Returns:
        The epic's goal and criteria, every task with its spec progress
        and agent summary, the decisions, and ``gap_signals``: which of
        tests, migration, docs and deploy the goal mentions and whether
        any task's title covers it.

    Raises:
        ValueError: When the key is not an epic.
    """
    epic = resolve_task(user, ref)
    if epic.kind != Task.KIND_EPIC:
        raise ValueError(f"{epic.slug} is not an epic.")
    members = list(
        epic.epic_members(include_archived=True)
        .select_related("project__workspace", "assignee")
        .order_by("project__slug_prefix", "number"),
    )
    summaries = _latest_summaries([member.id for member in members])
    done_count, total = epic.epic_counts
    goal_text = f"{epic.title}\n{epic.description}\n" + "\n".join(item["text"] for item in epic.done_criteria or [])
    titles = "\n".join(
        f"{member.title}\n" + "\n".join(i["text"] for i in member.done_criteria or []) for member in members
    )
    gap_signals = {
        name: {"in_goal": bool(pattern.search(goal_text)), "covered_by_a_task": bool(pattern.search(titles))}
        for name, pattern in _GAP_SIGNALS.items()
    }
    return {
        "epic": epic.slug,
        "url": task_url(epic),
        "title": epic.title,
        "goal": _clip(epic.description, 3000),
        "done_criteria": epic.done_criteria or [],
        "status": epic.epic_status,
        "progress": {"done": done_count, "total": total},
        "tasks": [_member_row(member, summaries) for member in members],
        "decisions": _decisions([epic.id, *[member.id for member in members]]),
        "gap_signals": gap_signals,
        "without_done_criteria": [member.slug for member in members if not member.done_criteria],
    }


def milestone_brief(user: User, milestone_id) -> dict[str, Any]:
    """Return a milestone's state for a briefing or a scope trade-off.

    Args:
        user: The caller.
        milestone_id: The milestone's id.

    Returns:
        The milestone, its forecast and warning, the open tasks (with what
        blocks them, size and priority), what is blocked and what is done.
    """
    from django.utils import timezone

    from apps.mcp.tools._shared import serialize_milestone
    from apps.mcp.tools.insights import _forecast
    from apps.milestones.services import forecast_warning

    milestone = resolve_milestone(user, milestone_id)
    today = timezone.localdate()
    tasks = list(
        Task.objects.filter(milestone=milestone, archived_at__isnull=True)
        .exclude(status=Task.STATUS_CANCELLED)
        .select_related("project__workspace", "assignee")
        .prefetch_related(
            Prefetch(
                "blocked_by",
                queryset=Task.objects.select_related("project").exclude(
                    status__in=[Task.STATUS_DONE, Task.STATUS_CANCELLED],
                ),
                to_attr="open_blockers",
            ),
        )
        .order_by("priority", "due_date", "id"),
    )
    open_rows, done_rows = [], []
    for task in tasks:
        row = {
            "slug": task.slug,
            "title": task.title,
            "status": task.status,
            "priority": task.priority,
            "size": task.size,
            "assignee": task.assignee.username if task.assignee_id else None,
            "due_date": task.due_date.isoformat() if task.due_date else None,
        }
        if task.status == Task.STATUS_DONE:
            done_rows.append(row)
            continue
        if task.open_blockers:
            row["blocked_by"] = [blocker.slug for blocker in task.open_blockers]
        open_rows.append(row)
    open_size = sum(row["size"] or 0 for row in open_rows)
    return {
        **serialize_milestone(milestone),
        "goal": _clip(milestone.goal, 1500),
        "description": _clip(milestone.description, 1500),
        "forecast": _forecast(milestone, today),
        "warning": forecast_warning(milestone, today=today),
        "open": open_rows[:60],
        "open_count": len(open_rows),
        "open_points": open_size,
        "unsized_open": sum(1 for row in open_rows if row["size"] is None),
        "blocked": [row["slug"] for row in open_rows if row.get("blocked_by")],
        "done_count": len(done_rows),
    }


def release_notes(user: User, milestone_id) -> dict[str, Any]:
    """Return the finished work of a milestone, for a changelog draft.

    Args:
        user: The caller.
        milestone_id: The milestone's id.

    Returns:
        The milestone and every task done in it, with its labels, epic,
        description start and the agents' summary, grouped by epic.
    """
    milestone = resolve_milestone(user, milestone_id)
    done = list(
        Task.objects.filter(milestone=milestone, status=Task.STATUS_DONE)
        .select_related("project__workspace", "epic__project")
        .prefetch_related("labels")
        .order_by("epic_id", "completed_at", "id"),
    )
    summaries = _latest_summaries([task.id for task in done])
    rows = [
        {
            "slug": task.slug,
            "title": task.title,
            "epic": task.epic.slug if task.epic_id else None,
            "epic_title": task.epic.title if task.epic_id else None,
            "labels": [label.name for label in task.labels.all()],
            "completed_at": task.completed_at.isoformat() if task.completed_at else None,
            "what": _clip(task.description, 300),
            **({"agent_summary": _clip(summaries[task.id], 400)} if task.id in summaries else {}),
        }
        for task in done
    ]
    not_done = (
        Task.objects.filter(milestone=milestone, archived_at__isnull=True)
        .exclude(status__in=[Task.STATUS_DONE, Task.STATUS_CANCELLED])
        .filter(Q(priority__in=[1, 2]) | Q(due_date__isnull=False))
        .count()
    )
    return {
        "milestone": milestone.name,
        "id": milestone.id,
        "target_date": milestone.target_date.isoformat() if milestone.target_date else None,
        "closed": milestone.closed_at is not None,
        "done": rows,
        "still_open_important": not_done,
    }
