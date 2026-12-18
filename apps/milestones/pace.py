"""Plain arithmetic behind a milestone's advice (ADR 0047).

The milestone TL;DR is asked to say what to do: speed up, cut scope,
move the date, take work off someone. Whether any of that is needed is a
matter of counting, so it is counted here, without a model: how fast the
work closes against how fast it would have to, who carries how much of it
against how much they usually close, and how much is blocked or nobody's.
The model only reads these numbers and turns them into advice, and the
page shows the same numbers next to it so they can be checked.
"""

from __future__ import annotations

import datetime

from django.db.models import Count, Q
from django.utils import timezone

from apps.tasks.models import Task

#: Days of history the pace is read from.
WINDOW_DAYS = 28

#: In-progress tasks at once above which a person is juggling too much.
WIP_LIMIT = 4

#: Needed pace over current pace from which the gap is worth a headline.
GAP_WORTH_SAYING = 1.2

_OPEN_EXCLUDED = [
    Task.STATUS_DONE,
    Task.STATUS_CANCELLED,
]


def pace_facts(milestone, counted: list, blocked_count: int, today: datetime.date | None = None) -> dict:
    """Count the pace, the people and the blockers of one milestone.

    Args:
        milestone: The milestone.
        counted: Its counted tasks, with ``assignee`` loaded.
        blocked_count: Open tasks waiting on an open blocker.
        today: Reference date.

    Returns:
        A dict with ``open``, ``days_left``, ``weeks_left``,
        ``closed_per_week``, ``added_per_week``, ``need_per_week``,
        ``times_faster`` (``None`` when nothing closes or no time is
        left), ``weeks_at_pace``, ``blocked``, ``unassigned``,
        ``people`` (rows, heaviest first) and ``overloaded`` (names).
    """
    today = today or timezone.localdate()
    since = timezone.now() - datetime.timedelta(days=WINDOW_DAYS)
    weeks = WINDOW_DAYS / 7
    open_work = [t for t in counted if t.status not in _OPEN_EXCLUDED]
    closed_recently = sum(
        1 for t in counted if t.status == Task.STATUS_DONE and t.completed_at and t.completed_at >= since
    )
    added_recently = sum(1 for t in counted if t.created_at and t.created_at >= since)
    days_left = (milestone.target_date - today).days
    weeks_left = max(days_left, 0) / 7
    closed_per_week = closed_recently / weeks
    need_per_week = len(open_work) / weeks_left if weeks_left > 0 else None
    times_faster = None
    if need_per_week is not None and closed_per_week > 0:
        times_faster = need_per_week / closed_per_week
    people = _people(milestone, open_work, since=since, weeks=weeks, weeks_left=weeks_left)
    return {
        "open": len(open_work),
        "days_left": days_left,
        "weeks_left": round(weeks_left, 1),
        "closed_per_week": round(closed_per_week, 1),
        "added_per_week": round(added_recently / weeks, 1),
        "need_per_week": round(need_per_week, 1) if need_per_week is not None else None,
        "times_faster": round(times_faster, 1) if times_faster is not None else None,
        "weeks_at_pace": round(len(open_work) / closed_per_week, 1) if closed_per_week > 0 else None,
        "blocked": blocked_count,
        "unassigned": sum(1 for t in open_work if t.assignee_id is None),
        "people": people,
        "overloaded": [row["name"] for row in people if row["overloaded"]],
    }


def _people(milestone, open_work: list, *, since, weeks: float, weeks_left: float) -> list[dict]:
    """Return each assignee's share of the open work against their usual pace.

    Two queries for everyone together: what each person closed lately and
    what they have open and in progress across the workspace.

    Args:
        milestone: The milestone, for its workspace.
        open_work: Its open counted tasks.
        since: Start of the pace window.
        weeks: Length of the window in weeks.
        weeks_left: Weeks until the target date.

    Returns:
        Rows ``{name, open_here, open_all, in_progress, closed_per_week,
        weeks_needed, overloaded}``, heaviest share first.
    """
    mine: dict[int, list] = {}
    for task in open_work:
        if task.assignee_id:
            mine.setdefault(task.assignee_id, []).append(task)
    if not mine:
        return []
    workspace_tasks = Task.objects.filter(project__workspace_id=milestone.workspace_id, assignee_id__in=list(mine))
    closed = dict(
        workspace_tasks.filter(status=Task.STATUS_DONE, completed_at__gte=since)
        .values("assignee_id")
        .annotate(n=Count("id"))
        .values_list("assignee_id", "n"),
    )
    load = {
        row["assignee_id"]: row
        for row in workspace_tasks.exclude(status__in=_OPEN_EXCLUDED)
        .values("assignee_id")
        .annotate(
            open_all=Count("id"),
            in_progress=Count("id", filter=Q(status=Task.STATUS_IN_PROGRESS)),
        )
    }
    rows = []
    for user_id, tasks in mine.items():
        pace = closed.get(user_id, 0) / weeks
        weeks_needed = len(tasks) / pace if pace > 0 else None
        in_progress = load.get(user_id, {}).get("in_progress", 0)
        overloaded = in_progress > WIP_LIMIT or (
            weeks_left > 0 and (weeks_needed is None or weeks_needed > weeks_left * GAP_WORTH_SAYING)
        )
        rows.append(
            {
                "name": tasks[0].assignee.display_name,
                "open_here": len(tasks),
                "open_all": load.get(user_id, {}).get("open_all", len(tasks)),
                "in_progress": in_progress,
                "closed_per_week": round(pace, 1),
                "weeks_needed": round(weeks_needed, 1) if weeks_needed is not None else None,
                "overloaded": overloaded,
            },
        )
    rows.sort(key=lambda row: -row["open_here"])
    return rows


def facts_lines(facts: dict) -> list[str]:
    """Return the numbers as prompt lines the model may quote but not change.

    Args:
        facts: From :func:`pace_facts`.

    Returns:
        Lines of plain text.
    """
    lines = [
        f"Open tasks: {facts['open']}; days to target: {facts['days_left']} ({facts['weeks_left']} weeks)",
        f"Closed lately: {facts['closed_per_week']} tasks a week (last {WINDOW_DAYS} days); "
        f"new tasks joined: {facts['added_per_week']} a week",
    ]
    if facts["need_per_week"] is None:
        lines.append("Needed pace: the target date has passed")
    else:
        lines.append(f"Needed pace to make the date: {facts['need_per_week']} tasks a week")
    if facts["times_faster"] is not None:
        lines.append(f"Needed pace over current pace: {facts['times_faster']}x")
    elif facts["open"] and facts["closed_per_week"] == 0:
        lines.append("Nothing closed lately: at this pace it never finishes")
    if facts["weeks_at_pace"] is not None:
        lines.append(f"At the current pace the open work takes {facts['weeks_at_pace']} weeks")
    lines.append(f"Blocked open tasks: {facts['blocked']}; unassigned open tasks: {facts['unassigned']}")
    if facts["people"]:
        lines.append(
            "People (open here / open in total / in progress now / closed a week / weeks to finish their part):"
        )
        for row in facts["people"][:8]:
            weeks_needed = row["weeks_needed"] if row["weeks_needed"] is not None else "never at their pace"
            flag = " — OVERLOADED" if row["overloaded"] else ""
            lines.append(
                f"- {row['name']}: {row['open_here']} / {row['open_all']} / {row['in_progress']} / "
                f"{row['closed_per_week']} / {weeks_needed}{flag}",
            )
    return lines
