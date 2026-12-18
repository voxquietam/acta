"""Project updates that Acta's AI writes and publishes on its own.

Nobody wrote project updates by hand, so the server writes them:

- **Weekly.** Once the week's slot has passed (Friday 16:00 in the team's
  time zone by default), every project that is not archived and had
  something happen since its previous update gets one. The update covers
  only that window — finished, started, new and cancelled work, the
  discussions, the agents' work logs and their commits — and is told what
  the previous update said so it does not repeat it. A quiet project gets
  nothing.
- **Milestones.** A milestone that a person closed, that passed its date
  with work open, or whose forecast slid past its date gets one update on
  the project carrying most of its work, once per event and target date.
- **Round-up.** After the week's project updates, the workspace gets a
  five-line summary built from them, pinned above the updates in the Inbox.

The model only writes prose. The health (on track / at risk / off track)
is computed here from the milestone forecasts, and so is every number the
prompt shows; the model is told to use nothing else.

Everything runs from one scheduled job (:func:`run`) every few minutes.
AI that is off, unconfigured or failing makes the job stop quietly; what
was not written is written on a later run, because every step checks what
already exists instead of remembering what it tried.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import datetime
import logging
import re
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Count, Q
from django.utils import timezone

from apps.ai import client, switch
from apps.ai.features import _clip, _person, _status, language_rule, trim_to_sentence
from apps.milestones.models import Milestone
from apps.projects.formatting import split_labelled_bullets
from apps.projects.models import Project, ProjectUpdate, WorkspaceUpdate
from apps.tasks.models import Task, counted_q
from apps.workspaces.models import Workspace

logger = logging.getLogger(__name__)

#: A first update, or one after a long quiet spell, looks back this far.
FIRST_WINDOW_DAYS = 7

#: The window never reaches further back than this, however old the last update is.
MAX_WINDOW_DAYS = 28

#: A milestone closed longer ago than this gets no update; keeps a deploy from writing up history.
CLOSED_LOOKBACK_DAYS = 3

#: A milestone whose date passed longer ago than this gets no "missed its date" update.
OVERDUE_LOOKBACK_DAYS = 7

#: Forecast reasons that are worth an update of their own before the date.
FORECAST_REASONS = [
    "past_target",
    "never",
]

#: Reasons that make a project off track; the other warnings make it at risk.
OFF_TRACK_REASONS = [
    "overdue",
    "never",
]

#: Rows of each list a prompt carries.
MAX_ROWS = 20
MAX_DISCUSSED = 8
MAX_AGENT_SESSIONS = 10

#: Hard caps on what is kept of an answer.
UPDATE_CHARS = 2200
ROUNDUP_CHARS = 900
ROUNDUP_LINES = 5

#: Seconds a run keeps clear of django-q's task timeout.
RUN_MARGIN_SECONDS = 30


def run_deadline(started: float) -> float:
    """Return the ``time.monotonic()`` after which a run starts no new model call.

    A call may take the whole ``ACTA_AI_TIMEOUT``; starting one later than
    this would let django-q kill the run mid-write. What is left waits for
    the next run.

    Args:
        started: ``time.monotonic()`` when the run began.

    Returns:
        The cut-off.
    """
    task_timeout = float((getattr(settings, "Q_CLUSTER", {}) or {}).get("timeout") or 300)
    return started + task_timeout - float(settings.ACTA_AI_TIMEOUT) - RUN_MARGIN_SECONDS


#: A run holds this lock so two workers never write the same update twice.
LOCK_KEY = "ai-updates:lock"
LOCK_SECONDS = 600


class OutOfTime(Exception):
    """The run used its budget; the remaining work waits for the next run."""


def enabled() -> bool:
    """Return whether the server lets the AI publish updates at all."""
    return bool(getattr(settings, "ACTA_AI_UPDATES_ENABLED", True)) and client.configured()


def team_zone() -> ZoneInfo:
    """Return the time zone the weekly slot is read in."""
    name = getattr(settings, "ACTA_AI_UPDATES_TIME_ZONE", "") or settings.TIME_ZONE
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def week_start(local: datetime.datetime) -> datetime.date:
    """Return the Monday of the week ``local`` falls in.

    Args:
        local: An aware datetime in the team's zone.

    Returns:
        The Monday's date.
    """
    return local.date() - datetime.timedelta(days=local.weekday())


def week_start_at(local: datetime.datetime) -> datetime.datetime:
    """Return midnight of the week's Monday in the team's zone, as an aware datetime."""
    monday = week_start(local)
    return datetime.datetime.combine(monday, datetime.time.min, tzinfo=local.tzinfo)


def weekly_due(local: datetime.datetime) -> bool:
    """Return whether this week's slot for the weekly updates has passed.

    The slot is ``ACTA_AI_UPDATES_WEEKDAY`` (0 = Monday, default Friday) at
    ``ACTA_AI_UPDATES_HOUR``. Any later moment of the same week still
    counts, so a run that failed on Friday is made up on Saturday.

    Args:
        local: Now, in the team's zone.

    Returns:
        True from the slot until the end of Sunday.
    """
    weekday = int(getattr(settings, "ACTA_AI_UPDATES_WEEKDAY", 4))
    hour = int(getattr(settings, "ACTA_AI_UPDATES_HOUR", 16))
    return local.weekday() > weekday or (local.weekday() == weekday and local.hour >= hour)


def project_health(project, today: datetime.date | None = None) -> tuple[str, list[dict]]:
    """Compute a project's health from the forecasts of its open milestones.

    Off track when a milestone has passed its date with work open or its
    remaining work is not shrinking; at risk when a forecast lands after
    the date or the chance of making it is low; on track otherwise.

    Args:
        project: The project.
        today: Reference date.

    Returns:
        ``(health, reasons)``: a :attr:`ProjectUpdate.HEALTH_CHOICES` key
        and the milestone warnings it was read from.
    """
    from apps.milestones.services import forecast_warning

    today = today or timezone.localdate()
    reasons = []
    for milestone in Milestone.objects.filter(projects=project, closed_at__isnull=True).distinct():
        warning = forecast_warning(milestone, today=today)
        if warning is not None:
            reasons.append(warning)
    if any(reason["reason"] in OFF_TRACK_REASONS for reason in reasons):
        return ProjectUpdate.OFF_TRACK, reasons
    if reasons:
        return ProjectUpdate.AT_RISK, reasons
    return ProjectUpdate.ON_TRACK, reasons


def window_start(project, now: datetime.datetime) -> datetime.datetime:
    """Return where the next update's window starts: at the previous update.

    Args:
        project: The project.
        now: The end of the window.

    Returns:
        The previous update's time, but no earlier than
        :data:`MAX_WINDOW_DAYS` ago; :data:`FIRST_WINDOW_DAYS` ago when
        there is none.
    """
    latest = project.updates.order_by("-created_at").values_list("created_at", flat=True).first()
    if latest is None:
        return now - datetime.timedelta(days=FIRST_WINDOW_DAYS)
    return max(latest, now - datetime.timedelta(days=MAX_WINDOW_DAYS))


def _task_row(task) -> str:
    """Describe one task in a prompt line."""
    return f"{task.slug} {_clip(task.title, 120)} ({_person(task.assignee)})"


@dataclass
class Material:
    """Everything that happened in a project over a window, as prompt text."""

    since: datetime.datetime
    until: datetime.datetime
    completed: list[str] = field(default_factory=list)
    started: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    discussed: list[str] = field(default_factory=list)
    agents: list[str] = field(default_factory=list)
    milestones: list[str] = field(default_factory=list)
    open_now: str = ""
    previous: str = ""
    events: int = 0

    def as_text(self) -> str:
        """Return the material as the prompt's data block."""
        parts = [f"Window: {self.since:%Y-%m-%d %H:%M} to {self.until:%Y-%m-%d %H:%M} (UTC)."]
        if self.previous:
            parts.append(f"The previous update said:\n<<<\n{self.previous}\n>>>")
        else:
            parts.append("There is no previous update.")
        for title, rows in [
            ("Finished", self.completed),
            ("Started or moved forward", self.started),
            ("New work", self.created),
            ("Cancelled", self.cancelled),
            ("Discussed", self.discussed),
            ("Work done by AI agents (their own work logs)", self.agents),
            ("Milestones of the project", self.milestones),
        ]:
            if rows:
                parts.append(f"{title}:\n" + "\n".join(f"- {row}" for row in rows))
        if self.open_now:
            parts.append(f"Open now: {self.open_now}")
        return "\n\n".join(parts)


def gather(project, since: datetime.datetime, until: datetime.datetime) -> Material:
    """Read what happened in ``project`` between ``since`` and ``until``.

    Counts come from the tables, never from the model: what finished is
    ``completed_at`` in the window, what moved is the activity log's status
    changes, the discussion is the task comments, agent work is the work
    log of sessions that touched the project.

    Args:
        project: The project.
        since: Window start.
        until: Window end.

    Returns:
        The :class:`Material`, with ``events`` counting everything that
        happened; zero means the project was quiet.
    """
    from apps.activity.models import ActivityLog
    from apps.agents.models import AgentSession, AgentSessionEntry
    from apps.comments.models import Comment

    material = Material(since=since, until=until)
    work = Task.objects.work().filter(project=project).select_related("project", "assignee")

    completed = list(
        work.filter(status=Task.STATUS_DONE, completed_at__gte=since, completed_at__lte=until).order_by(
            "completed_at",
        ),
    )
    material.completed = [_task_row(task) for task in completed[:MAX_ROWS]]

    moves = (
        ActivityLog.objects.filter(
            project_id=project.id,
            event_type="task.status_changed",
            created_at__gte=since,
            created_at__lte=until,
        )
        .order_by("created_at", "id")
        .values_list("target_id", "payload")
    )
    last_move: dict[int, tuple] = {}
    for task_id, payload in moves:
        payload = payload or {}
        first = last_move.get(task_id, (payload.get("from"), None))[0]
        last_move[task_id] = (first, payload.get("to"))
    moved_ids = [
        task_id
        for task_id, (start, end) in last_move.items()
        if end in {Task.STATUS_IN_PROGRESS, Task.STATUS_IN_REVIEW} and start != end
    ]
    moved = work.in_bulk(moved_ids)
    material.started = [
        f"{_task_row(moved[task_id])}: {_status(last_move[task_id][0])} → {_status(last_move[task_id][1])}"
        for task_id in moved_ids
        if task_id in moved and moved[task_id].status == last_move[task_id][1]
    ][:MAX_ROWS]

    created = list(work.filter(created_at__gte=since, created_at__lte=until).order_by("created_at"))
    material.created = [_task_row(task) for task in created[:MAX_ROWS]]

    cancelled = list(
        work.filter(status=Task.STATUS_CANCELLED, updated_at__gte=since, updated_at__lte=until).order_by("updated_at"),
    )
    material.cancelled = [_task_row(task) for task in cancelled[:MAX_ROWS]]

    comments = Comment.objects.filter(task__project=project, created_at__gte=since, created_at__lte=until)
    comment_count = comments.count()
    busiest = list(
        comments.values("task_id").annotate(n=Count("id")).order_by("-n", "task_id")[:MAX_DISCUSSED],
    )
    busiest_ids = [row["task_id"] for row in busiest]
    tasks = Task.objects.select_related("project", "assignee").in_bulk(busiest_ids)
    latest_by_task: dict[int, str] = {}
    for task_id, body in (
        comments.filter(task_id__in=busiest_ids).order_by("-created_at").values_list("task_id", "body")
    ):
        latest_by_task.setdefault(task_id, body)
    for row in busiest:
        task = tasks.get(row["task_id"])
        if task is None:
            continue
        latest = latest_by_task.get(task.id)
        material.discussed.append(
            f"{task.slug} {_clip(task.title, 100)}: {row['n']} comment(s); latest: \"{_clip(latest or '', 240)}\"",
        )

    sessions = list(
        AgentSession.objects.filter(workspace_id=project.workspace_id, last_activity_at__gte=since)
        .filter(Q(task__project=project) | Q(activity__project_id=project.id))
        .distinct()
        .select_related("user", "task__project")
        .order_by("-last_activity_at")[:MAX_AGENT_SESSIONS],
    )
    entries = AgentSessionEntry.objects.filter(
        session__in=sessions,
        created_at__gte=since,
        kind__in=[
            AgentSessionEntry.KIND_COMMIT,
            AgentSessionEntry.KIND_PR,
            AgentSessionEntry.KIND_RESULT,
        ],
    ).order_by("created_at")
    shipped: dict[int, list[str]] = {}
    for entry in entries:
        shipped.setdefault(entry.session_id, []).append(f"{entry.kind}: {_clip(entry.text, 120)}")
    for session in sessions:
        line = f'"{_clip(session.display_title, 100)}" by {session.user.display_name}'
        if session.summary:
            line += f"; summary: {_clip(session.summary, 300)}"
        if shipped.get(session.id):
            line += "; " + "; ".join(shipped[session.id][:5])
        material.agents.append(line)

    material.events = (
        len(completed) + len(last_move) + len(created) + len(cancelled) + comment_count + len(material.agents)
    )

    today = timezone.localdate()
    milestones = (
        Milestone.objects.filter(projects=project, closed_at__isnull=True).with_rollup().order_by("target_date")
    )
    for milestone in milestones[:5]:
        material.milestones.append(
            f'"{milestone.name}" target {milestone.target_date.isoformat()}: '
            f"{milestone.counted_done} of {milestone.counted_total} done"
            + (f"; goal: {_clip(milestone.goal, 140)}" if milestone.goal else ""),
        )

    open_work = work.filter(archived_at__isnull=True).exclude(
        status__in=[
            Task.STATUS_DONE,
            Task.STATUS_CANCELLED,
        ],
    )
    counts = open_work.aggregate(
        in_progress=Count("id", filter=Q(status=Task.STATUS_IN_PROGRESS)),
        in_review=Count("id", filter=Q(status=Task.STATUS_IN_REVIEW)),
        overdue=Count("id", filter=Q(due_date__lt=today)),
        total=Count("id"),
    )
    material.open_now = (
        f"{counts['total']} open task(s): {counts['in_progress']} in progress, {counts['in_review']} in review, "
        f"{counts['overdue']} past their due date."
    )

    previous = project.updates.filter(created_at__lt=until).order_by("-created_at").first()
    if previous is not None:
        material.previous = f"({previous.created_at:%Y-%m-%d}, {previous.health}) {_clip(previous.body, 1500)}"
    return material


def _reasons_text(reasons: list[dict]) -> str:
    """Describe the milestone warnings behind a health value, one per line."""
    words = {
        "overdue": "its date has passed with work still open",
        "never": "the remaining work is not shrinking",
        "past_target": "the forecast lands after the date",
        "low_chance": "the chance of making the date is low",
    }
    lines = []
    for reason in reasons:
        line = f'Milestone "{reason["name"]}" (target {reason["target_date"]}): {words.get(reason["reason"], "")}'
        if reason.get("p50"):
            line += f"; forecast {reason['p50']}"
            if reason.get("p85"):
                line += f" (85% by {reason['p85']})"
        if reason.get("chance") is not None:
            line += f"; chance {round(reason['chance'] * 100) if reason['chance'] <= 1 else reason['chance']}%"
        if reason.get("open"):
            line += f"; {reason['open']} open"
        lines.append("- " + line)
    return "\n".join(lines)


def _health_word(health: str) -> str:
    """Return the English label of a health key for the prompt."""
    return {
        ProjectUpdate.ON_TRACK: "on track",
        ProjectUpdate.AT_RISK: "at risk",
        ProjectUpdate.OFF_TRACK: "off track",
        ProjectUpdate.COMPLETED: "completed",
    }.get(health, health)


SYSTEM = (
    "You write project status updates inside Acta, a task tracker. The readers are managers and colleagues who "
    "are mostly not technical: write in plain words about what changed for the people who use the work, "
    "never about how it was built. Leave out function, class, file, table and variable names, code, commit "
    "hashes, branch names, error messages and technical jargon; when the data is technical, say in everyday "
    'words what it means for users ("the import now catches duplicate positions", not "added validation '
    'in parse_xlsx"). Use only the data you are given. Never invent tasks, people, dates, plans or '
    "decisions. {language_rule} In Ukrainian a milestone is a «майлстоун». Keep people's names and task "
    "keys exactly as written. Write plainly, without hype, without a title line and without a preamble."
)


def _messages(prompt: str, reader) -> list[dict]:
    """Wrap a prompt with the shared system message.

    Args:
        prompt: The instructions and the data.
        reader: The person whose AI language setting picks the language.

    Returns:
        OpenAI-style messages.
    """
    return [
        {"role": "system", "content": SYSTEM.format(language_rule=language_rule(reader))},
        {"role": "user", "content": prompt},
    ]


def weekly_prompt(project, material: Material, health: str, reasons: list[dict]) -> str:
    """Return the instructions and data for a project's weekly update.

    Shared with the ``update`` MCP prompt, so the user's own assistant and
    the server write from the same facts.

    Args:
        project: The project.
        material: What happened since the previous update.
        health: The health Acta computed.
        reasons: The milestone warnings behind it.

    Returns:
        The prompt text.
    """
    why = _reasons_text(reasons) or "- no milestone of the project is behind its forecast"
    return (
        f'Write the status update of project "{project.name}" ({project.slug_prefix}).\n\n'
        f"Acta set the health to {_health_word(health)} from the milestone forecasts:\n{why}\n\n"
        f"What changed since the previous update:\n\n{material.as_text()}\n\n"
        "Rules:\n"
        "- Write only about what changed since the previous update. Do not repeat what it said, unless it "
        "changed: a risk it named is gone, a date moved, something it expected did not happen.\n"
        "- Compact Markdown: at most six bullets in this order — what got done, what is in progress, risks, "
        "what is next. Each bullet starts with a short bold label (like **Done:**) and fits on one or two lines; "
        "several items of one kind share a bullet, separated by semicolons. Every bullet is its own line that "
        'starts with "- "; never put two labels in one paragraph. Leave out what has nothing in the '
        "data. No headings, no blank lines between bullets.\n"
        "- Risks start with the milestone warnings above when there are any; add overdue or stuck work only "
        "when the data shows it.\n"
        "- What is next: only work the data shows as started or planned; never promise anything.\n"
        "- Say what each change means for users in plain words; put the task key in brackets after it, group "
        "related tasks in one bullet, name people only to credit them. Agents' work logs and commits are "
        "technical notes: tell only the outcome they describe.\n"
        "- Under 180 words."
    )


def milestone_prompt(milestone, kind: str, project, today: datetime.date) -> str:
    """Return the instructions and data for a milestone update.

    Args:
        milestone: The milestone.
        kind: One of :attr:`ProjectUpdate.MILESTONE_KINDS`.
        project: The project the update is posted on.
        today: Reference date.

    Returns:
        The prompt text.
    """
    from apps.milestones.services import forecast_warning

    counted = milestone.tasks.filter(counted_q()).select_related("project", "assignee")
    done = [task for task in counted if task.status == Task.STATUS_DONE]
    open_ = [task for task in counted if task.status != Task.STATUS_DONE]
    open_.sort(key=lambda task: (task.priority or 9, task.id))
    others = [p.slug_prefix for p in milestone.projects.all() if p.id != project.id]
    lines = [
        f'Milestone "{milestone.name}", target date {milestone.target_date.isoformat()}.',
        f"Goal: {milestone.goal}" if milestone.goal else "",
        f"Also shared with projects: {', '.join(others)}." if others else "",
        f"{len(done)} of {len(counted)} counted tasks done.",
    ]
    if kind == ProjectUpdate.KIND_MILESTONE_CLOSED:
        closed_on = timezone.localtime(milestone.closed_at).date()
        delta = (closed_on - milestone.target_date).days
        timing = "on its date" if delta == 0 else (f"{-delta} day(s) early" if delta < 0 else f"{delta} day(s) late")
        lines.append(f"A person closed it on {closed_on.isoformat()}, {timing}.")
        ask = (
            "Write a short update that the milestone is closed: what it delivered (group the finished tasks "
            "by theme, keys in brackets), and what was left open, if anything, as a plain list. Under 140 words."
        )
    else:
        warning = forecast_warning(milestone, today=today) or {}
        if warning.get("p50"):
            lines.append(
                f"Forecast from the real pace: median finish {warning['p50']}"
                + (f", 85% by {warning['p85']}" if warning.get("p85") else "")
                + ".",
            )
        if warning.get("reason") == "never":
            lines.append("The remaining work has not been shrinking, so there is no finish date to forecast.")
        if kind == ProjectUpdate.KIND_MILESTONE_OVERDUE:
            lines.append(f"The date has passed ({(today - milestone.target_date).days} day(s) ago) with work open.")
            ask = (
                "Write a short update that the milestone missed its date: what is left and who has it, what "
                "blocks it if the data says, and when it can realistically land if the forecast gives a date "
                "(say it is a forecast). Under 140 words."
            )
        else:
            ask = (
                "Write a short heads-up that the milestone is likely to miss its date: how far the forecast is "
                "past the target, what is left, and which open tasks are the obvious candidates to move out "
                "to save the date (low priority, not started), named as candidates, not decided. Under 140 words."
            )
    lines.append("Open tasks:" if open_ else "No open tasks.")
    lines.extend(f"- {_task_row(task)}, {_status(task.status)}" for task in open_[:MAX_ROWS])
    if done:
        lines.append("Finished tasks:")
        lines.extend(f"- {_task_row(task)}" for task in done[-MAX_ROWS:])
    data = "\n".join(line for line in lines if line)
    return f"{data}\n\n{ask} Markdown bullets are fine; no heading for the whole update."


def roundup_prompt(workspace, updates: list) -> str:
    """Return the instructions and data for the workspace's weekly round-up.

    Args:
        workspace: The workspace.
        updates: This week's project updates.

    Returns:
        The prompt text.
    """
    blocks = [
        f"[{update.project.slug_prefix} · {update.project.name} · {_health_word(update.health)}]\n"
        f"{_clip(update.body, 700)}"
        for update in updates
    ]
    return (
        f'This week\'s project updates of the "{workspace.name}" workspace:\n\n'
        + "\n\n".join(blocks)
        + "\n\nWrite the week's round-up for the whole team in at most five lines, each a Markdown bullet "
        "starting with the project's prefix in bold. Projects off track or at risk come first, with the "
        "reason in a few words; then what shipped. Merge or drop the rest to stay within five lines. "
        "No heading, nothing before or after the lines."
    )


_LIST_LINE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")


def tidy_markdown(text: str) -> str:
    """Put a blank line before a list that follows a line of text.

    Models write a bold heading and its bullets on consecutive lines;
    Markdown then reads the bullets as part of the heading's paragraph
    and the update renders, on the page and in the email, as one run-on line.

    Args:
        text: The model's answer.

    Returns:
        The same text with the missing blank lines added.
    """
    lines = text.splitlines()
    out: list[str] = []
    for line in lines:
        if _LIST_LINE.match(line) and out and out[-1].strip() and not _LIST_LINE.match(out[-1]):
            out.append("")
        out.append(line)
    return "\n".join(out)


def _write(messages: list[dict], max_chars: int) -> str:
    """Ask the model, cap the answer and fix its list spacing.

    The model only words what Acta already counted and judged (health
    comes from the forecasts), so it is asked without thinking: the
    answer comes many times sooner.

    Raises:
        client.AIUnavailable: Whatever the client raises.
    """
    answer = client.complete(messages, think=False)
    return tidy_markdown(split_labelled_bullets(trim_to_sentence(answer, max_chars)))


def publish(
    project,
    *,
    kind: str,
    body: str,
    health: str,
    facts: dict,
    since=None,
    milestone=None,
    unless: Q | None = None,
):
    """Store an AI update and tell the project's own people.

    Args:
        project: The project.
        kind: One of :attr:`ProjectUpdate.KIND_CHOICES` other than manual.
        body: The Markdown body.
        health: The health Acta computed.
        facts: What the update was computed from.
        since: Start of the stats window; the previous update when omitted.
        milestone: The milestone a milestone update is about.
        unless: Filter of the project's updates that already cover this one.
            Checked with the project row locked, so two runs that wrote the
            same update at the same time publish it once.

    Returns:
        The new :class:`ProjectUpdate`, or ``None`` when ``unless`` matched.
    """
    from apps.notifications.services import notify_project_update_created
    from apps.projects.linking import link_task_keys
    from apps.projects.stats import compute_update_stats, resolve_stats_window_start

    body = link_task_keys(body, project.workspace)
    stats = compute_update_stats(project, since=since or resolve_stats_window_start(project))
    with transaction.atomic():
        if unless is not None:
            Project.objects.select_for_update().filter(pk=project.pk).first()
            if ProjectUpdate.objects.filter(unless, project=project).exists():
                return None
        update = ProjectUpdate.objects.create(
            project=project,
            author=None,
            kind=kind,
            milestone=milestone,
            health=health,
            body=body,
            stats=stats,
            facts=facts,
        )
        notify_project_update_created(update=update, actor=None, members_only=True)
    return update


@dataclass
class WeeklyDraft:
    """What a weekly update is written from, gathered before the model is asked."""

    project: Project
    since: datetime.datetime
    until: datetime.datetime
    material: Material
    health: str
    reasons: list
    messages: list


def prepare_weekly(project, now: datetime.datetime | None = None) -> WeeklyDraft | None:
    """Gather a project's week and build the prompt, without asking the model.

    Args:
        project: The project.
        now: End of the window.

    Returns:
        The draft, or ``None`` when nothing happened since the previous update.
    """
    now = now or timezone.now()
    since = window_start(project, now)
    material = gather(project, since, now)
    if not material.events:
        return None
    health, reasons = project_health(project)
    return WeeklyDraft(
        project=project,
        since=since,
        until=now,
        material=material,
        health=health,
        reasons=reasons,
        messages=_messages(weekly_prompt(project, material, health, reasons), project.lead),
    )


def publish_weekly(draft: WeeklyDraft, body: str) -> ProjectUpdate | None:
    """Publish a weekly update the model wrote from ``draft``, unless the week already has one."""
    monday = week_start_at(draft.until.astimezone(team_zone()))
    return publish(
        draft.project,
        kind=ProjectUpdate.KIND_WEEKLY,
        body=body,
        health=draft.health,
        since=draft.since,
        unless=Q(kind=ProjectUpdate.KIND_WEEKLY, created_at__gte=monday),
        facts={
            "since": draft.since.isoformat(),
            "until": draft.until.isoformat(),
            "events": draft.material.events,
            "health_reasons": draft.reasons,
        },
    )


def write_weekly(project, now: datetime.datetime | None = None) -> ProjectUpdate | None:
    """Write and publish a project's weekly update, unless the project was quiet.

    Args:
        project: The project.
        now: End of the window.

    Returns:
        The new update, or ``None`` when nothing happened since the previous one.

    Raises:
        client.AIUnavailable: The model could not write it.
    """
    draft = prepare_weekly(project, now)
    if draft is None:
        return None
    return publish_weekly(draft, _write(draft.messages, UPDATE_CHARS))


def _write_in_thread(messages: list[dict]) -> str:
    """Run :func:`_write` in a worker thread and drop the thread's database connection."""
    try:
        return _write(messages, UPDATE_CHARS)
    finally:
        connection.close()


def concurrency() -> int:
    """Return how many weekly updates are written at once (``ACTA_AI_CONCURRENCY``, at least 1)."""
    return max(1, int(getattr(settings, "ACTA_AI_CONCURRENCY", 2) or 1))


def primary_project(milestone):
    """Return the project a milestone update goes to: the one with most of its work.

    Args:
        milestone: The milestone.

    Returns:
        A :class:`Project`, or ``None`` when the milestone reaches none that is live.
    """
    projects = list(
        milestone.projects.filter(archived=False)
        .annotate(n=Count("tasks", filter=Q(tasks__milestone=milestone)))
        .order_by("-n", "id"),
    )
    return projects[0] if projects else None


def write_milestone(milestone, kind: str, today: datetime.date | None = None) -> ProjectUpdate | None:
    """Write and publish one milestone update.

    Args:
        milestone: The milestone.
        kind: One of :attr:`ProjectUpdate.MILESTONE_KINDS`.
        today: Reference date.

    Returns:
        The new update, or ``None`` when the milestone has no live project.

    Raises:
        client.AIUnavailable: The model could not write it.
    """
    today = today or timezone.localdate()
    project = primary_project(milestone)
    if project is None:
        return None
    health, reasons = project_health(project, today=today)
    if kind == ProjectUpdate.KIND_MILESTONE_OVERDUE:
        health = ProjectUpdate.OFF_TRACK
    elif kind == ProjectUpdate.KIND_MILESTONE_FORECAST and health == ProjectUpdate.ON_TRACK:
        health = ProjectUpdate.AT_RISK
    prompt = milestone_prompt(milestone, kind, project, today)
    body = _write(_messages(prompt, milestone.owner or project.lead), UPDATE_CHARS)
    return publish(
        project,
        kind=kind,
        body=body,
        health=health,
        milestone=milestone,
        unless=Q(kind=kind, milestone=milestone, facts__target_date=milestone.target_date.isoformat()),
        facts={
            "milestone_id": milestone.id,
            "target_date": milestone.target_date.isoformat(),
            "health_reasons": reasons,
        },
    )


def write_roundup(workspace, local: datetime.datetime) -> WorkspaceUpdate | None:
    """Write the workspace's round-up of this week's project updates.

    Args:
        workspace: The workspace.
        local: Now, in the team's zone.

    Returns:
        The round-up, or ``None`` when the week had no project updates.

    Raises:
        client.AIUnavailable: The model could not write it.
    """
    start = week_start_at(local)
    updates = list(
        ProjectUpdate.objects.filter(project__workspace=workspace, created_at__gte=start)
        .select_related("project")
        .order_by("project__slug_prefix", "-created_at"),
    )
    if not updates:
        return None
    latest: dict[int, ProjectUpdate] = {}
    for update in updates:
        latest.setdefault(update.project_id, update)
    chosen = sorted(
        latest.values(),
        key=lambda update: (
            [
                ProjectUpdate.OFF_TRACK,
                ProjectUpdate.AT_RISK,
                ProjectUpdate.ON_TRACK,
                ProjectUpdate.COMPLETED,
            ].index(update.health),
            update.project.slug_prefix,
        ),
    )
    text = _write(_messages(roundup_prompt(workspace, chosen), workspace.owner), ROUNDUP_CHARS)
    from apps.projects.linking import link_task_keys

    lines = [line for line in link_task_keys(text, workspace).splitlines() if line.strip()][:ROUNDUP_LINES]
    with transaction.atomic():
        roundup, created = WorkspaceUpdate.objects.get_or_create(
            workspace=workspace,
            week_start=week_start(local),
            defaults={
                "body": "\n".join(lines),
            },
        )
        if created:
            roundup.updates.set(chosen)
    return roundup


def _weekly_pass(workspace, local, now, deadline) -> int:
    """Write the weekly update of every project that is due one.

    Projects are gathered one by one on this thread (the database work),
    and the model is asked for up to :func:`concurrency` of them at once,
    so a slow model costs one answer's time per batch rather than per
    project. Updates are published here, in project order.

    Returns:
        How many updates were written.

    Raises:
        client.AIUnavailable: The model failed; what was written stays.
        OutOfTime: The budget ran out before every project was done.
    """
    start = week_start_at(local)
    done_this_week = set(
        ProjectUpdate.objects.filter(
            project__workspace=workspace,
            kind=ProjectUpdate.KIND_WEEKLY,
            created_at__gte=start,
        ).values_list("project_id", flat=True),
    )
    projects = Project.objects.filter(workspace=workspace, archived=False).select_related("lead", "workspace")
    pending = list(projects.exclude(id__in=done_this_week).order_by("id"))
    written = 0
    width = concurrency()
    with ThreadPoolExecutor(max_workers=width, thread_name_prefix="ai-updates") as pool:
        while pending:
            if time.monotonic() > deadline:
                raise OutOfTime
            drafts = []
            while pending and len(drafts) < width:
                draft = prepare_weekly(pending.pop(0), now=now)
                if draft is not None:
                    drafts.append(draft)
            futures = [pool.submit(_write_in_thread, draft.messages) for draft in drafts]
            failure = None
            for draft, future in zip(drafts, futures):
                try:
                    body = future.result()
                except client.AIUnavailable as exc:
                    failure = failure or exc
                    continue
                if publish_weekly(draft, body) is not None:
                    written += 1
            if failure is not None:
                raise failure
    return written


def _milestone_events(workspace, now, today) -> list[tuple]:
    """List the milestone events that have no update yet.

    Args:
        workspace: The workspace.
        now: Current time.
        today: Current date.

    Returns:
        ``(milestone, kind)`` pairs, oldest first.
    """
    from apps.milestones.services import forecast_warning

    done = set(
        ProjectUpdate.objects.filter(
            project__workspace=workspace,
            kind__in=ProjectUpdate.MILESTONE_KINDS,
            milestone__isnull=False,
        ).values_list("milestone_id", "kind", "facts__target_date"),
    )

    def fresh(milestone, kind) -> bool:
        """Return whether this event of this milestone has no update yet."""
        return (milestone.id, kind, milestone.target_date.isoformat()) not in done

    events = []
    closed = Milestone.objects.filter(
        workspace=workspace,
        closed_at__gte=now - datetime.timedelta(days=CLOSED_LOOKBACK_DAYS),
    ).order_by("closed_at")
    for milestone in closed:
        if fresh(milestone, ProjectUpdate.KIND_MILESTONE_CLOSED):
            events.append((milestone, ProjectUpdate.KIND_MILESTONE_CLOSED))

    open_ = Milestone.objects.filter(workspace=workspace, closed_at__isnull=True)
    overdue = open_.filter(
        target_date__lt=today,
        target_date__gte=today - datetime.timedelta(days=OVERDUE_LOOKBACK_DAYS),
    ).with_rollup()
    for milestone in overdue.order_by("target_date"):
        if (
            milestone.state(today=today, counts=(milestone.counted_done, milestone.counted_total))
            != Milestone.STATE_OVERDUE
        ):
            continue
        if fresh(milestone, ProjectUpdate.KIND_MILESTONE_OVERDUE):
            events.append((milestone, ProjectUpdate.KIND_MILESTONE_OVERDUE))

    for milestone in open_.filter(target_date__gte=today).order_by("target_date"):
        if not fresh(milestone, ProjectUpdate.KIND_MILESTONE_FORECAST):
            continue
        # The forecast replays the milestone's history; once a day is enough.
        checked = f"ai-updates:forecast:{milestone.id}:{today.isoformat()}"
        if cache.get(checked):
            continue
        warning = forecast_warning(milestone, today=today)
        if warning is not None and warning["reason"] in FORECAST_REASONS:
            events.append((milestone, ProjectUpdate.KIND_MILESTONE_FORECAST))
        else:
            cache.set(checked, True, 60 * 60 * 26)
    return events


def run_workspace(workspace, now=None, deadline=None) -> dict:
    """Write whatever AI updates a workspace is due.

    Args:
        workspace: The workspace.
        now: Current time.
        deadline: ``time.monotonic()`` value after which no new model call starts.

    Returns:
        Counts of what was written: ``{"weekly", "milestone", "roundup"}``.

    Raises:
        client.AIUnavailable: The model failed; the rest waits for the next run.
        OutOfTime: The run's budget is spent.
    """
    now = now or timezone.now()
    deadline = deadline if deadline is not None else run_deadline(time.monotonic())
    local = now.astimezone(team_zone())
    today = local.date()
    counts = {"weekly": 0, "milestone": 0, "roundup": 0}

    for milestone, kind in _milestone_events(workspace, now, today):
        if time.monotonic() > deadline:
            raise OutOfTime
        if write_milestone(milestone, kind, today=today) is not None:
            counts["milestone"] += 1

    if weekly_due(local):
        counts["weekly"] = _weekly_pass(workspace, local, now, deadline)
        has_roundup = WorkspaceUpdate.objects.filter(workspace=workspace, week_start=week_start(local)).exists()
        wrote_weekly = ProjectUpdate.objects.filter(
            project__workspace=workspace,
            kind=ProjectUpdate.KIND_WEEKLY,
            created_at__gte=week_start_at(local),
        ).exists()
        if not has_roundup and wrote_weekly:
            if time.monotonic() > deadline:
                raise OutOfTime
            if write_roundup(workspace, local) is not None:
                counts["roundup"] = 1
    return counts


def run(now=None, *, deadline: float | None = None, lock_seconds: int = LOCK_SECONDS, chain: bool = True) -> dict:
    """Write every AI update that is due, across all workspaces with AI on.

    The scheduled entry point. Never raises: a failing model, an exhausted
    budget or a second run in parallel all end the run quietly. A run
    that ran out of budget queues the next one at once rather than waiting
    for the schedule, and a run that wrote the round-up queues the email.

    Args:
        now: Current time; tests pin it.
        deadline: ``time.monotonic()`` after which no model call starts;
            the django-q budget when omitted, ``math.inf`` for no limit.
        lock_seconds: How long the run lock is held at most.
        chain: Queue the follow-up jobs described above.

    Returns:
        Totals of what was written, plus ``stopped`` naming why the run
        ended early, if it did.
    """
    totals = {"weekly": 0, "milestone": 0, "roundup": 0, "stopped": ""}
    if not enabled():
        totals["stopped"] = "off"
        return totals
    if not cache.add(LOCK_KEY, True, lock_seconds):
        totals["stopped"] = "locked"
        return totals
    if deadline is None:
        deadline = run_deadline(time.monotonic())
    try:
        for workspace in Workspace.objects.filter(ai_enabled=True).select_related("owner").order_by("id"):
            if not switch.allowed_for(workspace):
                continue
            try:
                counts = run_workspace(workspace, now=now, deadline=deadline)
            except client.AIUnavailable as exc:
                logger.info("ai updates: stopped, model unavailable (%s)", exc)
                totals["stopped"] = getattr(exc, "reason", "") or "unavailable"
                break
            except OutOfTime:
                totals["stopped"] = "budget"
                break
            for key, value in counts.items():
                totals[key] += value
    finally:
        cache.delete(LOCK_KEY)
    if chain and totals["stopped"] == "budget":
        _queue("apps.common.scheduled.write_ai_project_updates")
    if chain and totals["roundup"]:
        _queue("apps.common.scheduled.send_weekly_update_emails")
    return totals


def _queue(func: str) -> None:
    """Queue a scheduled job to run right away instead of at its next slot.

    Used to carry on with the projects a run had no time for, and to send
    the week's email as soon as its round-up exists. A broker failure is
    only logged: the schedule picks the work up anyway.

    Args:
        func: Dotted path of the job.
    """
    try:
        from django_q.tasks import async_task

        async_task(func)
    except Exception:  # noqa: BLE001 - the schedule is the fallback
        logger.warning("ai updates: could not queue %s", func, exc_info=True)
