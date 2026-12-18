"""Read tools that answer what Acta already knows, not what it stores.

The rest of the catalogue hands an agent rows. These three hand it the
conclusions the web pages draw from those rows, which an agent cannot
work out by itself without reading the whole board and re-deriving the
rules:

* :func:`focus` — the My Work ranking ("what should I do next, and
  why"), from :mod:`apps.web.focus`;
* :func:`project_health` — flow metrics, where work piles up, and the
  forecast for each open milestone, from :mod:`apps.tasks.metrics` and
  :mod:`apps.milestones.services`;
* :func:`activity_digest` — what changed in a window, grouped the way a
  stand-up or a weekly update reads it.

Each delegates to the module the page uses, so the agent and the page
can never disagree about what is urgent or late.
"""

from __future__ import annotations

from collections import Counter
import datetime
from typing import Any

from django.utils import timezone

from apps.accounts.models import User
from apps.mcp.tools._shared import (
    prefix_filter,
    resolve_project,
    resolve_user_reference,
    resolve_workspace,
    serialize_milestone,
    task_url,
    user_workspace_ids,
)
from apps.tasks.models import Task

#: Ranked rows :func:`focus` returns. Longer than the page's six because
#: an agent planning a day can read further down than a glance can.
FOCUS_LIMIT = 10

#: Open milestones :func:`project_health` forecasts. Each forecast replays
#: the milestone's history, so the soonest few are what is worth the cost.
HEALTH_MILESTONES = 5

#: Most events one digest reads. A week of a busy workspace is a few
#: hundred; the cap only guards against a window someone set to a year.
DIGEST_EVENT_CAP = 5000

#: Rows each digest list keeps. The counts above them stay exact.
DIGEST_LIST_LIMIT = 40


def _task_row(task) -> dict[str, Any]:
    """Return the short task shape the insight tools list.

    Args:
        task: A task with ``project__workspace`` loaded.

    Returns:
        Slug, url, title, status, priority, due date and project.
    """
    return {
        "slug": task.slug,
        "url": task_url(task),
        "title": task.title,
        "status": task.status,
        "priority": task.priority,
        "due_date": task.due_date.isoformat() if task.due_date else None,
        "project": task.project.slug_prefix,
    }


def _shares_a_workspace(user: User, other: User, workspace=None) -> bool:
    """Return whether two people have a workspace in common.

    Args:
        user: The caller.
        other: The person whose work is being read.
        workspace: Narrow the check to this workspace.

    Returns:
        ``True`` when ``other`` is a member of a workspace ``user`` is in.
    """
    ids = [workspace.id] if workspace is not None else user_workspace_ids(user)
    return other.workspace_memberships.filter(workspace_id__in=ids).exists()


def focus(user: User, arguments: dict[str, Any]) -> Any:
    """Rank someone's open work the way the My Work page does.

    Args:
        user: The authenticated caller.
        arguments: ``workspace`` (slug) and ``username`` (default ``me``),
            both optional.

    Returns:
        ``do_first`` (ranked, with the reasons), ``pick_next`` (free to
        start), ``milestones_at_risk``, ``tidy_up`` counts and the total
        of open tasks.

    Raises:
        ValueError: When the workspace or person is not visible to the caller.
    """
    from apps.web import focus as focus_rules

    args = arguments or {}
    workspace = resolve_workspace(user, args["workspace"]) if args.get("workspace") else None
    person = resolve_user_reference(user, args.get("username") or "me")
    if person.pk != user.pk and not _shares_a_workspace(user, person, workspace):
        raise ValueError(f"{person.username!r} is not in a workspace you belong to.")

    today = timezone.localdate()
    tasks = focus_rules.focus_tasks(person, workspace)
    ranked = focus_rules.do_first(tasks, today=today)
    free = focus_rules.pick_next(tasks, ranked, today=today)
    return {
        "username": person.username,
        "open_tasks": len(tasks),
        "do_first": [
            {
                **_task_row(row["task"]),
                "why": [str(reason["text"]) for reason in row["reasons"]],
                "weight": row["weight"],
                "next_step": str(row["action"]),
            }
            for row in ranked[:FOCUS_LIMIT]
        ],
        "more_ranked": max(0, len(ranked) - FOCUS_LIMIT),
        "pick_next": [_task_row(row["task"]) for row in free],
        "milestones_at_risk": [
            {
                "id": milestone.id,
                "name": milestone.name,
                "target_date": milestone.target_date.isoformat(),
            }
            for milestone in focus_rules.milestones_at_risk(tasks, today=today)
        ],
        "tidy_up": {row["kind"]: row["count"] for row in focus_rules.tidy_up(tasks, today=today)},
    }


def _forecast(milestone, today) -> dict[str, Any] | None:
    """Return the milestone page's forecast, in JSON-friendly form.

    Args:
        milestone: An open milestone.
        today: Reference date.

    Returns:
        ``reading`` plus the numbers behind it, or ``None`` when nothing
        counted is attached.
    """
    from apps.milestones.services import burndown

    chart = burndown(milestone, today=today)
    if chart is None:
        return None
    outlook = chart["forecast"]
    keep = ("state", "chance", "p50", "p85", "per_day", "arrive_per_day", "unit", "closed", "window_days")
    result = {key: outlook.get(key) for key in keep if outlook.get(key) is not None}
    for key in ("p50", "p85"):
        if isinstance(result.get(key), datetime.date):
            result[key] = result[key].isoformat()
    result["reading"] = chart["reading"]
    return result


def project_health(user: User, arguments: dict[str, Any]) -> Any:
    """Answer "how is this project doing" with the numbers behind it.

    Args:
        user: The authenticated caller.
        arguments: ``project`` (slug prefix) or ``workspace`` (slug), and
            ``weeks`` (trailing window, default 8).

    Returns:
        Open-work counts, flow metrics, where work piles up, the latest
        status post and a forecast per open milestone.

    Raises:
        ValueError: When neither scope is given or it is not visible.
    """
    from django.db.models import Count, Q

    from apps.milestones.models import Milestone
    from apps.tasks.metrics import compute_bottlenecks, compute_flow_metrics

    args = arguments or {}
    weeks = max(1, min(int(args.get("weeks") or 8), 26))
    project = resolve_project(user, args["project"]) if args.get("project") else None
    if project is not None:
        workspace = project.workspace
    elif args.get("workspace"):
        workspace = resolve_workspace(user, args["workspace"])
    else:
        raise ValueError("Pass 'project' (slug prefix) or 'workspace' (slug).")

    today = timezone.localdate()
    scope = {"project": project} if project is not None else {"project__workspace": workspace}
    open_work = (
        Task.objects.work()
        .filter(archived_at__isnull=True, **scope)
        .exclude(status__in=[Task.STATUS_DONE, Task.STATUS_CANCELLED])
    )
    counts = open_work.aggregate(
        total=Count("id"),
        overdue=Count("id", filter=Q(due_date__lt=today)),
        unassigned=Count("id", filter=Q(assignee__isnull=True)),
        unsized=Count("id", filter=Q(size__isnull=True)),
        no_priority=Count("id", filter=Q(priority=Task.NO_PRIORITY)),
    )
    by_status = dict(open_work.order_by().values_list("status").annotate(n=Count("id")))

    flow = compute_flow_metrics(project, workspace=workspace, today=today, weeks=weeks)
    piles = compute_bottlenecks(project, workspace=workspace, today=today, weeks=weeks)

    def hours(value):
        """Round an hour figure for reading, keeping ``None`` as is."""
        return round(value, 1) if value is not None else None

    milestones = Milestone.objects.filter(closed_at__isnull=True).prefetch_related("projects")
    milestones = milestones.filter(projects=project) if project is not None else milestones.filter(workspace=workspace)
    milestone_rows = []
    for milestone in milestones.distinct().order_by("target_date", "id")[:HEALTH_MILESTONES]:
        row = serialize_milestone(milestone)
        row["forecast"] = _forecast(milestone, today)
        milestone_rows.append(row)

    payload: dict[str, Any] = {
        "scope": project.slug_prefix if project is not None else workspace.slug,
        "window_weeks": weeks,
        "open": {**counts, "by_status": by_status},
        "flow": {
            "completed": flow["completed_count"],
            "cycle_time_median_hours": hours(flow["cycle_median"]),
            "cycle_time_p85_hours": hours(flow["cycle_p85"]),
            "lead_time_median_hours": hours(flow["lead_median"]),
            "throughput_per_week": [{"week": row["week"], "done": row["count"]} for row in flow["throughput"]],
        },
        "bottlenecks": {
            "avg_hours_in_status": piles["time_in_status"],
            "wip": piles["wip"],
            "reopen_rate_percent": piles["reopen_rate"],
        },
        "milestones": milestone_rows,
    }
    if project is not None:
        latest = project.updates.order_by("-created_at", "-id").first()
        payload["latest_update"] = (
            {
                "health": latest.health,
                "created_at": latest.created_at.isoformat(),
                "author_username": latest.author.username if latest.author_id else None,
            }
            if latest
            else None
        )
    return payload


def activity_digest(user: User, arguments: dict[str, Any]) -> Any:
    """Summarise what changed in a window, ready to be read as a report.

    The raw log answers "list the events"; a stand-up or a weekly update
    asks "what got done, what moved, what is being argued about". This
    groups the same rows that way, so the agent writing the report does
    not have to page through hundreds of events to find the twenty that
    matter.

    Args:
        user: The authenticated caller.
        arguments: ``since``/``until`` (ISO datetimes; ``since`` defaults
            to seven days ago), ``workspace``, ``project``, ``actor``
            (username or ``me``) and ``via`` (``mcp``/``web``).

    Returns:
        Totals by event type, actor and surface, plus the tasks created,
        completed, moved and discussed in the window.
    """
    from apps.activity.models import ActivityLog

    args = arguments or {}
    now = timezone.now()
    since = args.get("since") or (now - datetime.timedelta(days=7)).isoformat()
    until = args.get("until")
    qs = ActivityLog.objects.filter(workspace_id__in=user_workspace_ids(user), created_at__gte=since)
    if until:
        qs = qs.filter(created_at__lte=until)
    if args.get("workspace"):
        qs = qs.filter(workspace__slug=args["workspace"])
    if args.get("project"):
        qs = qs.filter(**prefix_filter(args["project"]))
    actor = args.get("actor")
    if actor == "me":
        qs = qs.filter(actor=user)
    elif actor:
        qs = qs.filter(actor__username=actor)
    if args.get("via"):
        qs = qs.filter(via=args["via"])

    rows = list(
        qs.order_by("created_at", "id").values_list(
            "event_type",
            "target_type",
            "target_id",
            "payload",
            "actor__username",
            "via",
        )[:DIGEST_EVENT_CAP],
    )

    by_type: Counter = Counter()
    by_actor: Counter = Counter()
    by_via: Counter = Counter()
    created: list[int] = []
    completed: list[int] = []
    moves: dict[int, list[str | None]] = {}
    comment_ids_by_task: Counter = Counter()
    for event_type, target_type, target_id, payload, actor_name, via in rows:
        by_type[event_type] += 1
        by_actor[actor_name or "system"] += 1
        by_via[via] += 1
        payload = payload or {}
        if target_type == ActivityLog.TARGET_TASK:
            if event_type == "task.created":
                created.append(target_id)
            elif event_type == "task.status_changed":
                first = moves.setdefault(target_id, [payload.get("from"), None])
                first[1] = payload.get("to")
                if payload.get("to") == Task.STATUS_DONE:
                    completed.append(target_id)
        elif event_type == "comment.created" and payload.get("task_id"):
            comment_ids_by_task[payload["task_id"]] += 1

    wanted = set(created) | set(completed) | set(moves) | set(comment_ids_by_task)
    tasks = Task.objects.select_related("project__workspace").in_bulk(list(wanted))

    def listed(ids):
        """Return the task rows for ``ids``, once each, skipping deleted ones."""
        seen, out = set(), []
        for task_id in ids:
            if task_id in seen or task_id not in tasks:
                continue
            seen.add(task_id)
            out.append(_task_row(tasks[task_id]))
        return out[:DIGEST_LIST_LIMIT]

    still_done = [task_id for task_id in completed if task_id in tasks and tasks[task_id].status == Task.STATUS_DONE]
    status_moves = [
        {**_task_row(tasks[task_id]), "from": start, "to": end}
        for task_id, (start, end) in moves.items()
        if task_id in tasks and start != end and end != Task.STATUS_DONE
    ]
    discussed = [
        {**_task_row(tasks[task_id]), "comments": count}
        for task_id, count in comment_ids_by_task.most_common()
        if task_id in tasks
    ]
    return {
        "since": since,
        "until": until or now.isoformat(),
        "events": len(rows),
        "truncated": len(rows) >= DIGEST_EVENT_CAP,
        "by_event_type": dict(by_type.most_common()),
        "by_actor": dict(by_actor.most_common()),
        "by_via": dict(by_via),
        "created": listed(created),
        "completed": listed(still_done),
        "moved": status_moves[:DIGEST_LIST_LIMIT],
        "discussed": discussed[:DIGEST_LIST_LIMIT],
    }


#: Days without a change after which started work counts as stuck.
STUCK_AFTER_DAYS = {
    "day": 2,
    "week": 5,
}

#: Rows each pulse list keeps.
PULSE_LIST_LIMIT = 15


def pulse(user: User, arguments: dict[str, Any]) -> Any:
    """Build the pulse: what moved, what is stuck, what is at risk, what agents did.

    The daily or weekly digest of ADR 0046, built from the log, the
    tasks, the milestone forecasts and the agent sessions, with no model.
    The user's own assistant turns it into prose through the ``pulse``
    prompt; nothing is pushed anywhere.

    Args:
        user: The authenticated caller.
        arguments: ``project`` (prefix) or ``workspace`` (slug), and
            ``period`` (``day`` or ``week``, default ``week``).

    Returns:
        ``{scope, period, since, moved, stuck, milestones, agents, waiting}``.

    Raises:
        ValueError: When neither scope is given or it is not visible.
    """
    from django.db.models import Count, Q

    from apps.activity.models import ActivityLog
    from apps.agents.models import AgentDecision, AgentProposal, AgentSession
    from apps.milestones.models import Milestone
    from apps.milestones.services import forecast_warning

    args = arguments or {}
    period = args.get("period") or "week"
    if period not in STUCK_AFTER_DAYS:
        raise ValueError("'period' is day or week.")
    project = resolve_project(user, args["project"]) if args.get("project") else None
    if project is not None:
        workspace = project.workspace
    elif args.get("workspace"):
        workspace = resolve_workspace(user, args["workspace"])
    else:
        raise ValueError("Pass 'project' (slug prefix) or 'workspace' (slug).")

    now = timezone.now()
    today = timezone.localdate()
    days = 1 if period == "day" else 7
    if period == "day" and today.weekday() == 0:
        days = 3
    since = now - datetime.timedelta(days=days)
    digest_args = {"since": since.isoformat(), "workspace": workspace.slug}
    if project is not None:
        digest_args["project"] = project.slug_prefix
    digest = activity_digest(user, digest_args)

    scope = {"project": project} if project is not None else {"project__workspace": workspace}
    open_work = (
        Task.objects.work()
        .filter(archived_at__isnull=True, **scope)
        .exclude(status__in=[Task.STATUS_DONE, Task.STATUS_CANCELLED])
        .select_related("project__workspace", "assignee")
    )
    quiet_since = now - datetime.timedelta(days=STUCK_AFTER_DAYS[period])
    stalled = open_work.filter(
        status__in=[Task.STATUS_IN_PROGRESS, Task.STATUS_IN_REVIEW],
        updated_at__lt=quiet_since,
    ).order_by("updated_at")
    blocked = (
        open_work.filter(status__in=[Task.STATUS_IN_PROGRESS, Task.STATUS_TODO])
        .annotate(
            open_blockers=Count(
                "blocked_by",
                filter=~Q(blocked_by__status__in=[Task.STATUS_DONE, Task.STATUS_CANCELLED]),
            ),
        )
        .filter(open_blockers__gt=0)
        .order_by("priority", "id")
    )
    overdue = open_work.filter(due_date__lt=today).order_by("due_date")

    def rows(queryset, extra=None):
        """Return task rows for the first few tasks of ``queryset``."""
        return [
            {
                **_task_row(task),
                "assignee": task.assignee.username if task.assignee_id else None,
                **(extra(task) if extra else {}),
            }
            for task in queryset[:PULSE_LIST_LIMIT]
        ]

    milestones = Milestone.objects.filter(closed_at__isnull=True)
    milestones = milestones.filter(projects=project) if project is not None else milestones.filter(workspace=workspace)
    warnings = [
        warning
        for warning in (forecast_warning(milestone, today=today) for milestone in milestones.distinct())
        if warning is not None
    ]

    sessions = AgentSession.objects.filter(workspace=workspace, last_activity_at__gte=since)
    if project is not None:
        sessions = sessions.filter(Q(task__project=project) | Q(activity__project_id=project.id)).distinct()
    sessions = list(sessions.select_related("user", "task__project__workspace").order_by("-started_at")[:40])
    change_counts = dict(
        ActivityLog.objects.filter(agent_session_id__in=[session.id for session in sessions])
        .values_list("agent_session_id")
        .annotate(n=Count("id"))
        .order_by(),
    )
    proposals = AgentProposal.objects.filter(workspace=workspace, status=AgentProposal.STATUS_OPEN)
    questions = AgentDecision.objects.filter(workspace=workspace, status=AgentDecision.STATUS_OPEN)
    if project is not None:
        proposals = proposals.filter(Q(task__project=project) | Q(task__isnull=True))
        questions = questions.filter(Q(task__project=project) | Q(task__isnull=True))

    return {
        "scope": project.slug_prefix if project is not None else workspace.slug,
        "period": period,
        "since": since.isoformat(),
        "until": now.isoformat(),
        "moved": {
            "events": digest["events"],
            "by_actor": digest["by_actor"],
            "by_via": digest["by_via"],
            "created": digest["created"][:PULSE_LIST_LIMIT],
            "completed": digest["completed"][:PULSE_LIST_LIMIT],
            "moved": digest["moved"][:PULSE_LIST_LIMIT],
            "discussed": digest["discussed"][:PULSE_LIST_LIMIT],
        },
        "stuck": {
            "quiet_days": STUCK_AFTER_DAYS[period],
            "stalled": rows(stalled, lambda task: {"quiet_since": task.updated_at.date().isoformat()}),
            "blocked": rows(blocked),
            "overdue": rows(overdue),
            "open_total": open_work.count(),
        },
        "milestones": warnings,
        "agents": {
            "sessions": len(sessions),
            "by_person": dict(Counter(session.user.username for session in sessions)),
            "undone": sum(1 for session in sessions if session.reverted_at),
            "work": [
                {
                    "title": session.display_title,
                    "by": session.user.username,
                    "client": session.client or None,
                    "status": session.status,
                    "task": session.task.slug if session.task_id else None,
                    "summary": (session.summary or "").strip()[:300] or None,
                    "changes": change_counts.get(session.id, 0),
                }
                for session in sessions[:PULSE_LIST_LIMIT]
            ],
        },
        "waiting": {
            "questions": questions.count(),
            "proposals": [
                {"id": row.id, "title": row.title, "to": row.addressed_to.username if row.addressed_to_id else None}
                for row in proposals.select_related("addressed_to")[:PULSE_LIST_LIMIT]
            ],
        },
    }
