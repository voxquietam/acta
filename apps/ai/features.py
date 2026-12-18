"""What each AI extra asks the model, and how its answer is checked.

Every feature is split the same way. A ``prepare_*`` function reads the
database in the request — cheap, a few queries — and turns what it found
into plain text. It returns a :class:`Prepared`: the cache key for that
exact prompt and a job that only talks to the model. The job runs on the
background pool (:mod:`apps.ai.runner`) and never sees the ORM.

The prompts share three rules: use only the data given, never invent a
task, a person or a date, and answer in the reader's language. Whatever
the model returns is treated as untrusted text: free text is rendered
escaped, and structured answers (filters, suggestions) are checked
against what actually exists before anything is shown.
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime
import re
from typing import Any, Callable

from django.contrib.auth import get_user_model
from django.db.models import Count, Q
from django.utils import timezone, translation

from apps.ai import client, runner
from apps.labels.models import Label
from apps.milestones import pace
from apps.milestones.models import Milestone
from apps.projects.models import Project
from apps.tasks.models import Task

User = get_user_model()

#: Below this much material a task gets no TL;DR: its title already is one.
TLDR_MIN_DESCRIPTION = 280
TLDR_MIN_COMMENTS = 3
TLDR_MIN_SUBTASKS = 2

#: A discussion this long is worth condensing.
DISCUSSION_MIN_COMMENTS = 5

#: Longest slice of any one text that travels to the model.
DESCRIPTION_CHARS = 1500
COMMENT_CHARS = 500

#: Rows of each list a prompt carries, so a big epic stays a short prompt.
MAX_ROWS = 25
MAX_COMMENTS = 15

#: Days without an update after which active work reads as stuck.
STALE_DAYS = 7

LANGUAGE_NAMES = {
    "uk": "Ukrainian",
    "en": "English",
}

SYSTEM = (
    "You are the assistant inside Acta, a task tracker. Use only the data you are given. "
    "Never invent tasks, people, dates or decisions. Be concrete and brief. "
    "{language_rule} Keep names, task keys and code exactly as written, and wrap code, field, "
    "file and function names in backticks, but never task keys. Do not repeat the question, "
    "do not add a preamble."
)


@dataclass
class Prepared:
    """One prompt ready to run: where its answer lives and how to get it."""

    key: str
    job: Callable[[], Any]


def language_name() -> str:
    """Return the English name of the active UI language, for the prompt."""
    code = (translation.get_language() or "en").split("-")[0]
    return LANGUAGE_NAMES.get(code, "English")


def language_rule(user=None) -> str:
    """Return the sentence that tells the model which language to answer in.

    A person may pin a language in their account settings
    (``User.ai_language``). Otherwise the answer follows the material
    itself — a Ukrainian task gets a Ukrainian summary even for someone
    whose interface is English — and the interface language is only the
    fallback for material with no prose of its own.

    Args:
        user: The reader, or ``None``.

    Returns:
        One instruction sentence.
    """
    pinned = LANGUAGE_NAMES.get(getattr(user, "ai_language", "") or "")
    if pinned:
        return f"Always answer in {pinned}, whatever language the material is in."
    return (
        "Answer in Ukrainian or English only: in whichever of the two the material itself is written "
        "in (the task's or milestone's title, description and comments, or the words of a search "
        f"request). When the material is in another language or has no prose of its own, answer in "
        f"{language_name()}."
    )


def _messages(user_prompt: str, user=None) -> list[dict]:
    """Wrap a feature prompt with the shared system message.

    Args:
        user_prompt: The feature's own instructions and data.
        user: The reader, whose language setting picks the answer language.

    Returns:
        OpenAI-style messages.
    """
    return [
        {"role": "system", "content": SYSTEM.format(language_rule=language_rule(user))},
        {"role": "user", "content": user_prompt},
    ]


def _text_job(messages: list[dict], *, max_chars: int = 700, think: bool = False) -> Callable[[], str]:
    """Return a job that asks for free text and trims it.

    Args:
        messages: The prompt.
        max_chars: Hard cap on what is kept, whatever the model wrote.
        think: Let a thinking model reason first; off for plain condensing.

    Returns:
        A zero-argument callable for the runner.
    """

    def job() -> str:
        """Call the model and return its cleaned, capped answer."""
        return trim_to_sentence(client.complete(messages, think=think), max_chars)

    return job


def trim_to_sentence(text: str, max_chars: int) -> str:
    """Cap ``text`` at ``max_chars`` without cutting a sentence in half.

    Models overrun a length limit now and then; a TL;DR ending in
    "filter ex" reads as broken. Keep whole sentences that fit, and only
    when not even the first one does, cut at a word with an ellipsis.

    Args:
        text: The model's answer.
        max_chars: Hard cap.

    Returns:
        The trimmed text.
    """
    text = (text or "").strip()
    if len(text) <= max_chars:
        return text
    head = text[:max_chars]
    ends = [m.end() for m in re.finditer(r"[.!?…](?=\s|$)|\n", head)]
    if ends and ends[-1] >= max_chars // 3:
        return head[: ends[-1]].strip()
    return head.rsplit(" ", 1)[0].rstrip(" ,;:—-") + "…"


def _clip(text: str, limit: int) -> str:
    """Shorten ``text`` to ``limit`` characters on one line-ish block.

    Args:
        text: Any text.
        limit: Maximum length.

    Returns:
        The text, cut with an ellipsis when it was longer.
    """
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _status(code: str) -> str:
    """Return the English status label the prompts use."""
    return {
        Task.STATUS_PLANNED: "planned",
        Task.STATUS_READY: "ready",
        Task.STATUS_TODO: "to do",
        Task.STATUS_IN_PROGRESS: "in progress",
        Task.STATUS_IN_REVIEW: "in review",
        Task.STATUS_DONE: "done",
        Task.STATUS_CANCELLED: "cancelled",
    }.get(code, code)


def _person(user) -> str:
    """Return a person's display name, or ``unassigned``."""
    return user.display_name if user is not None else "unassigned"


def _task_line(task, today: datetime.date) -> str:
    """Describe one task in a single prompt line.

    Args:
        task: A task with ``assignee`` loaded.
        today: Reference date for "stale".

    Returns:
        ``SLUG [status] title — assignee, due …, idle N days``.
    """
    bits = [_person(task.assignee)]
    if task.due_date:
        bits.append(f"due {task.due_date.isoformat()}")
    if task.status in (Task.STATUS_IN_PROGRESS, Task.STATUS_IN_REVIEW) and task.updated_at:
        idle = (today - timezone.localtime(task.updated_at).date()).days
        if idle >= STALE_DAYS:
            bits.append(f"no update for {idle} days")
    return f"{task.slug} [{_status(task.status)}] {_clip(task.title, 140)} — {', '.join(bits)}"


def _comment_lines(comments: list) -> list[str]:
    """Render comments oldest first as ``date author: body`` lines.

    Args:
        comments: Comments with ``author`` loaded, oldest first.

    Returns:
        One line per comment.
    """
    return [
        f"{timezone.localtime(c.created_at).date().isoformat()} {_person(c.author)}: "
        f"{_clip(c.body.replace(chr(10), ' '), COMMENT_CHARS)}"
        for c in comments
    ]


# ---------------------------------------------------------------- TL;DR


TLDR_INSTRUCTIONS = (
    "Write a TL;DR of this {what} as 2-3 Markdown bullets, 60 words at most in all, one short "
    "sentence each. Start every bullet with a bold label in the answer language: '- **Status:**' "
    "where it stands now; '- **Risk:**' what blocks it or could go wrong, only if the data shows "
    "one; '- **Next:**' the next step and who takes it, if known. No headings, no other text. "
    "Name a task by its key only when it is the blocker or the next step."
)


def task_worth_tldr(task, *, comment_count: int, subtask_count: int) -> bool:
    """Return whether a task has enough material for a TL;DR to add anything.

    Args:
        task: The task.
        comment_count: Its comments.
        subtask_count: Its subtasks.

    Returns:
        True when a summary would say more than the title does.
    """
    return (
        len(task.description or "") >= TLDR_MIN_DESCRIPTION
        or comment_count >= TLDR_MIN_COMMENTS
        or subtask_count >= TLDR_MIN_SUBTASKS
    )


def prepare_task_tldr(task, *, user=None) -> Prepared | None:
    """Build the TL;DR prompt for a task or an epic.

    Args:
        task: The task (``project``, ``assignee`` loaded or loadable).
        user: The reader, for the answer language.

    Returns:
        The prepared prompt, or ``None`` when there is too little to say.
    """
    if task.kind == Task.KIND_EPIC:
        return _prepare_epic_tldr(task, user=user)
    today = timezone.localdate()
    comments = list(task.comments.select_related("author").order_by("-created_at")[:MAX_COMMENTS])
    comments.reverse()
    comment_count = task.comments.count()
    subtasks = list(task.subtasks.select_related("assignee", "project").order_by("number")[:MAX_ROWS])
    if not task_worth_tldr(task, comment_count=comment_count, subtask_count=len(subtasks)):
        return None
    blockers = list(
        task.blocked_by.exclude(status__in=[Task.STATUS_DONE, Task.STATUS_CANCELLED]).select_related(
            "assignee",
            "project",
        )[:10],
    )
    lines = [
        f"Today: {today.isoformat()}",
        f"Task {task.slug}: {task.title}",
        f"Project: {task.project.name}",
        f"Status: {_status(task.status)}; priority: {task.get_priority_display()}; "
        f"assignee: {_person(task.assignee)}; due: {task.due_date.isoformat() if task.due_date else 'none'}",
    ]
    if task.description:
        lines += ["", "Description:", _clip(task.description, DESCRIPTION_CHARS)]
    if subtasks:
        lines += ["", "Subtasks:"] + [_task_line(t, today) for t in subtasks]
    if blockers:
        lines += ["", "Blocked by (still open):"] + [_task_line(t, today) for t in blockers]
    if comments:
        lines += ["", f"Comments ({comment_count} in total, latest shown):"] + _comment_lines(comments)
    prompt = TLDR_INSTRUCTIONS.format(what="task") + "\n\n" + "\n".join(lines)
    messages = _messages(prompt, user)
    return Prepared(runner.key_for("tldr", messages), _text_job(messages, max_chars=700))


def _prepare_epic_tldr(epic, *, user=None) -> Prepared | None:
    """Build the TL;DR prompt for an epic from the work it collects.

    Args:
        epic: An epic task.
        user: The reader, for the answer language.

    Returns:
        The prepared prompt, or ``None`` for an epic with no work yet.
    """
    today = timezone.localdate()
    children = list(
        Task.objects.filter(epic=epic)
        .exclude(status=Task.STATUS_CANCELLED)
        .select_related("assignee", "project")
        .order_by("status", "due_date", "number"),
    )
    if not children:
        return None
    done = [t for t in children if t.status == Task.STATUS_DONE]
    open_work = [t for t in children if t.status != Task.STATUS_DONE]
    recent_done = sorted(
        (t for t in done if t.completed_at),
        key=lambda t: t.completed_at,
        reverse=True,
    )[:8]
    blocked_ids = set(
        Task.objects.filter(pk__in=[t.pk for t in open_work])
        .filter(blocked_by__isnull=False)
        .exclude(blocked_by__status__in=[Task.STATUS_DONE, Task.STATUS_CANCELLED])
        .values_list("pk", flat=True),
    )
    comments = list(epic.comments.select_related("author").order_by("-created_at")[:6])
    comments.reverse()
    lines = [
        f"Today: {today.isoformat()}",
        f"Epic {epic.slug}: {epic.title}",
        f"Progress: {len(done)} of {len(children)} done",
    ]
    if epic.description:
        lines += ["", "Goal / description:", _clip(epic.description, DESCRIPTION_CHARS)]
    if open_work:
        lines += ["", "Open work:"] + [
            _task_line(t, today) + (" — BLOCKED" if t.pk in blocked_ids else "") for t in open_work[:MAX_ROWS]
        ]
        if len(open_work) > MAX_ROWS:
            lines.append(f"… and {len(open_work) - MAX_ROWS} more open")
    if recent_done:
        lines += ["", "Recently finished:"] + [f"{t.slug} {_clip(t.title, 120)}" for t in recent_done]
    if comments:
        lines += ["", "Latest comments on the epic:"] + _comment_lines(comments)
    prompt = TLDR_INSTRUCTIONS.format(what="epic") + "\n\n" + "\n".join(lines)
    messages = _messages(prompt, user)
    return Prepared(runner.key_for("tldr", messages), _text_job(messages, max_chars=700))


# ---------------------------------------------------------------- milestone


MILESTONE_INSTRUCTIONS = (
    "Advise the owner of this milestone. The numbers under 'Counted by Acta' are exact: quote them, "
    "never recompute or invent others. Answer with 3-5 Markdown bullets, 110 words at most in all, "
    "each starting with a bold label in the answer language: '- **Status:**' where it stands, in one "
    "sentence; '- **Pace:**' whether the current pace makes the date and, if not, how many times "
    "faster it has to go; '- **People:**' only if someone is overloaded or work is unassigned, "
    "naming them; '- **Blocks:**' only if blocked or late tasks hold it up, naming the key ones; "
    "'- **Do:**' one or two concrete actions that follow from the numbers, such as cutting scope "
    "(name tasks that could move out), moving the date (say to when), adding hands, moving work "
    "from an overloaded person to someone with room, unblocking a named task, or letting someone "
    "rest when they carry too much. If everything is on track, say so and skip what is not needed. "
    "No headings, no other text."
)


def milestone_risk(*, warning: dict | None, burndown: dict | None, risk_count: int, closed: bool) -> str:
    """Return the badge level for a milestone, without any model.

    The badge is arithmetic on the forecast the page already draws — the
    early warning of ADR 0046 decides "at risk" — so it is shown, and
    right, whether or not the model is up. The model only explains it.

    Args:
        warning: ``services.forecast_warning(milestone)``.
        burndown: ``services.burndown(milestone)``, or ``None``.
        risk_count: How many counted tasks are already late for the date.
        closed: Whether the milestone is closed.

    Returns:
        ``""`` (nothing to say), ``ok``, ``watch`` or ``risk``.
    """
    if closed:
        return ""
    if warning:
        return "risk"
    reading = (burndown or {}).get("reading") or ""
    if reading == "coin" or risk_count:
        return "watch"
    if reading == "likely":
        return "ok"
    return ""


def prepare_milestone_tldr(
    milestone,
    *,
    burndown: dict | None,
    risk_rows: list,
    level: str,
    user=None,
) -> Prepared | None:
    """Build the milestone advice prompt from counted pace, load and blockers.

    Acta counts (:mod:`apps.milestones.pace`); the model reads the numbers
    and says what to do. The numbers travel with the answer so the card
    can show exactly what the advice was based on.

    Args:
        milestone: The milestone.
        burndown: ``services.burndown(milestone)``.
        risk_rows: ``services.at_risk(milestone)`` rows.
        level: From :func:`milestone_risk`; the badge, which the advice
            does not need since it reads the same numbers.
        user: The reader, for the answer language.

    Returns:
        The prepared prompt, or ``None`` when no work is attached.
    """
    today = timezone.localdate()
    counted = list(milestone.counted_tasks().select_related("assignee", "project").order_by("status", "due_date"))
    if not counted:
        return None
    done = [t for t in counted if t.status == Task.STATUS_DONE]
    open_work = [t for t in counted if t.status != Task.STATUS_DONE]
    blocked = list(
        Task.objects.filter(pk__in=[t.pk for t in open_work])
        .filter(blocked_by__isnull=False)
        .exclude(blocked_by__status__in=[Task.STATUS_DONE, Task.STATUS_CANCELLED])
        .select_related("assignee", "project")
        .distinct()[:10],
    )
    blocked_count = (
        Task.objects.filter(pk__in=[t.pk for t in open_work])
        .filter(blocked_by__isnull=False)
        .exclude(blocked_by__status__in=[Task.STATUS_DONE, Task.STATUS_CANCELLED])
        .distinct()
        .count()
    )
    facts = pace.pace_facts(milestone, counted, blocked_count, today=today)
    lines = [
        f"Today: {today.isoformat()}",
        f"Milestone: {milestone.name}; target date {milestone.target_date.isoformat()}",
        f"Progress: {len(done)} of {len(counted)} done",
        "",
        "Counted by Acta:",
    ] + pace.facts_lines(facts)
    fc = (burndown or {}).get("forecast") or {}
    if fc.get("state") == "ready":
        lines.append(
            f"Forecast from recent pace: {fc.get('chance')}% chance to make the date; "
            f"median finish {fc['p50'].isoformat() if fc.get('p50') else 'never at this pace'}; "
            f"likely latest finish {fc['p85'].isoformat() if fc.get('p85') else 'never at this pace'}",
        )
    if milestone.description:
        lines += ["", "Goal:", _clip(milestone.description, 800)]
    if risk_rows:
        lines += ["", "Late for the date:"] + [
            f"{task.slug} {_clip(task.title, 120)} — {why}" for task, _d, why in risk_rows[:10]
        ]
    if blocked:
        lines += ["", "Blocked:"] + [_task_line(t, today) for t in blocked]
    if open_work:
        lines += ["", "Open work:"] + [_task_line(t, today) for t in open_work[:MAX_ROWS]]
        if len(open_work) > MAX_ROWS:
            lines.append(f"… and {len(open_work) - MAX_ROWS} more open")
    prompt = MILESTONE_INSTRUCTIONS + "\n\n" + "\n".join(lines)
    messages = _messages(prompt, user)
    text_job = _text_job(messages, max_chars=900, think=True)
    shown = {
        name: facts[name]
        for name in (
            "open",
            "times_faster",
            "weeks_at_pace",
            "weeks_left",
            "blocked",
            "unassigned",
            "overloaded",
        )
    }

    def job() -> dict:
        """Ask for the advice and keep it with the numbers it was based on."""
        return {"tldr": text_job(), "facts": shown}

    return Prepared(runner.key_for("milestone", messages), job)


# ---------------------------------------------------------------- discussion


DISCUSSION_INSTRUCTIONS = (
    "Condense this discussion into at most 5 Markdown bullets, one short sentence each. Start "
    "every bullet with one of these bold labels translated into the answer language: "
    "'- **Decided:**', '- **Open:**', '- **Next:**'. Use Open for questions nobody answered. "
    "Skip a kind that does not occur. Name who owns a next step when the comments say so. "
    "No headings, no other text."
)


def prepare_discussion(task, *, user=None) -> Prepared | None:
    """Build the "what was decided" prompt for a task's comments.

    Args:
        task: The task.
        user: The reader, for the answer language.

    Returns:
        The prepared prompt, or ``None`` for a short discussion.
    """
    comments = list(task.comments.select_related("author").order_by("created_at"))
    if len(comments) < DISCUSSION_MIN_COMMENTS:
        return None
    if len(comments) > 40:
        comments = comments[:5] + comments[-35:]
    lines = [
        f"Task {task.slug}: {task.title} (status {_status(task.status)})",
        "",
        "Comments, oldest first:",
    ] + _comment_lines(comments)
    messages = _messages(DISCUSSION_INSTRUCTIONS + "\n\n" + "\n".join(lines), user)
    return Prepared(runner.key_for("discussion", messages), _text_job(messages, max_chars=900))


# ---------------------------------------------------------------- create dialog


CREATE_INSTRUCTIONS = (
    "Someone is filing a new task. Suggest where it belongs and explain the look-alikes. Answer "
    "with a JSON object only, no code fence: "
    '{"project": "PREFIX or null", "priority": 1-4 or null, "labels": ["label name", ...], '
    '"why": {"SLUG": "one short clause on what the two have in common", ...}}. '
    "Pick a project only from the list and only when another one fits clearly better than the "
    "current one or the current one is empty; otherwise null. Priority: 1 urgent, 2 high, "
    "3 medium, 4 low; null unless the text says how pressing it is. At most 3 labels, only from "
    "the list. 'why' covers only the similar tasks listed, and says null for one that is not "
    "really the same work."
)


def prepare_create_suggestions(
    *,
    title: str,
    description: str,
    project,
    matches: list,
    user=None,
) -> Prepared | None:
    """Build the create-dialog prompt: project, priority, labels, "why similar".

    Args:
        title: Title being typed.
        description: Description typed so far.
        project: The project currently picked.
        matches: Similar tasks (with ``project`` loaded), closest first.
        user: The person filing it, for the answer language.

    Returns:
        The prepared prompt, or ``None`` when the title is too short.
    """
    if len(title.strip()) < 8:
        return None
    workspace_id = project.workspace_id
    projects = list(
        Project.objects.filter(workspace_id=workspace_id, archived=False).order_by("slug_prefix")[:60],
    )
    labels = list(Label.objects.filter(workspace_id=workspace_id).order_by("name").values_list("name", flat=True)[:150])
    lines = [
        f"New task title: {_clip(title, 200)}",
        f"Description: {_clip(description, 800) or '(none yet)'}",
        f"Current project: {project.slug_prefix}",
        "",
        "Projects:",
    ] + [f"{p.slug_prefix}: {p.name}" + (f" — {_clip(p.description, 160)}" if p.description else "") for p in projects]
    if labels:
        lines += ["", "Labels: " + ", ".join(labels)]
    if matches:
        lines += ["", "Similar existing tasks:"] + [
            f"{t.slug} [{_status(t.status)}] {_clip(t.title, 160)} (project {t.project.slug_prefix})" for t in matches
        ]
    messages = _messages(CREATE_INSTRUCTIONS + "\n\n" + "\n".join(lines), user)
    known_prefixes = {p.slug_prefix for p in projects}
    known_labels = {name.lower(): name for name in labels}
    known_slugs = {t.slug for t in matches}
    current_prefix = project.slug_prefix

    def job() -> dict:
        """Ask the model and keep only answers that name real things."""
        answer = client.parse_json(client.complete(messages, think=False))
        prefix = str(answer.get("project") or "").strip().upper()
        try:
            priority = int(answer.get("priority") or 0)
        except (TypeError, ValueError):
            priority = 0
        raw_labels = answer.get("labels") if isinstance(answer.get("labels"), list) else []
        why = answer.get("why") if isinstance(answer.get("why"), dict) else {}
        return {
            "project": prefix if prefix in known_prefixes and prefix != current_prefix else "",
            "priority": priority if 1 <= priority <= 4 else 0,
            "labels": [
                known_labels[str(n).strip().lower()] for n in raw_labels if str(n).strip().lower() in known_labels
            ][:3],
            "why": {
                slug: _clip(str(reason), 140)
                for slug, reason in why.items()
                if slug in known_slugs and reason and str(reason).strip().lower() != "null"
            },
        }

    return Prepared(runner.key_for("create", messages), job)


# ---------------------------------------------------------------- search


SEARCH_INSTRUCTIONS = (
    "Turn the request into task-list filters. Answer with a JSON object only, no code fence, with "
    "any of these keys (omit what the request does not ask for): "
    '"projects": [PREFIX...], "assignees": [username, "me" or "unassigned"], "labels": [label name...], '
    '"status": [planned|ready|to-do|in-progress|in-review|done|cancelled], "priority": [1-4], '
    '"due": [overdue|soon|none], "date_field": created|updated|completed|due, '
    '"date_after": "YYYY-MM-DD", "date_before": "YYYY-MM-DD", "text": "words to match in titles", '
    '"sizes": [1|2|3|5|8|13], "milestones": [milestone id or "none"], "epics": [epic KEY], '
    '"exclude_projects": [PREFIX], "exclude_assignees": [username or "me"], "exclude_labels": [name], '
    '"exclude_status": [status], "reporters": [username or "me"] (who created the task), '
    '"missing": [size|assignee|due|description|labels|epic|milestone|priority] (all must be empty), '
    '"has": [subtasks|parent|blockers|blocking|comments] (blockers = waits on an open task, blocking = '
    'an open task waits on it), "commented_by": [username or "me"], "comments_min": N (a long '
    'discussion is 5+), "touched_by": [username or "me"] (changed or commented the task), "agent": '
    'true (changed by an AI agent), "touched_after": "YYYY-MM-DD" (limits touched_by and agent), '
    '"order": id|title|status|priority|size|assignee|project|due|updated, "-" in front for descending, '
    '"explain": "one short sentence restating the filters". '
    "'Stuck' or 'stalled' work means status in-progress or in-review with date_field updated and "
    "date_before 7 days ago. 'Open' means every status except done and cancelled. Unless the "
    "request asks about finished, closed or all work, list only the open statuses. Match people by "
    "name, nickname or diminutive, in any language. A subject ('по работникам', 'about admissions') "
    "usually names a project: pick it by the project's name and description, whatever language "
    "either is in. Use 'text' only for a subject no project or label covers; it is matched as one "
    "literal substring of task titles, so give a single word stem in the language the projects and "
    "tasks are written in (translate it if the request is in another language)."
)


def prepare_search(query: str, *, workspace, user) -> Prepared | None:
    """Build the "search in plain words" prompt for one workspace.

    Args:
        query: What the person typed.
        workspace: The active workspace.
        user: The person asking (for ``me``).

    Returns:
        The prepared prompt, or ``None`` for an empty query.
    """
    query = (query or "").strip()
    if len(query) < 3:
        return None
    today = timezone.localdate()
    projects = list(
        Project.objects.filter(workspace=workspace, archived=False)
        .order_by("slug_prefix")
        .values_list("id", "slug_prefix", "name", "description")[:80],
    )
    members = list(
        User.objects.filter(workspace_memberships__workspace=workspace)
        .annotate(n=Count("assigned_tasks", filter=Q(assigned_tasks__project__workspace=workspace)))
        .order_by("-n")
        .distinct()[:80],
    )
    labels = list(Label.objects.filter(workspace=workspace).order_by("name").values_list("id", "name")[:150])
    milestones = list(
        Milestone.objects.filter(workspace=workspace, closed_at__isnull=True)
        .order_by("target_date")
        .values_list("id", "name", "target_date")[:40],
    )
    epics = list(
        Task.objects.epics()
        .filter(project__workspace=workspace, archived_at__isnull=True)
        .exclude(
            status__in=[
                Task.STATUS_DONE,
                Task.STATUS_CANCELLED,
            ],
        )
        .select_related("project")
        .order_by("-updated_at")[:60],
    )
    lines = [
        f"Today: {today.isoformat()} ({today.strftime('%A')})",
        f"The person asking: {user.username} ({_person(user)})",
        "",
        "Projects (PREFIX: name — description):",
        *(f"- {prefix}: {name}{_about(description)}" for _id, prefix, name, description in projects),
        "People (username: name): " + "; ".join(f"{m.username}: {m.display_name}" for m in members),
    ]
    if labels:
        lines.append("Labels: " + ", ".join(name for _id, name in labels))
    if milestones:
        lines.append(
            "Open milestones (id: name, target date): "
            + "; ".join(f"{pk}: {name}, {target}" for pk, name, target in milestones),
        )
    if epics:
        lines.append("Open epics (KEY: title): " + "; ".join(f"{e.slug}: {_clip(e.title, 80)}" for e in epics))
    lines += ["", f"Request: {_clip(query, 300)}"]
    messages = _messages(SEARCH_INSTRUCTIONS + "\n\n" + "\n".join(lines), user)
    by_prefix = {prefix.upper(): pk for pk, prefix, _name, _description in projects}
    by_username = {m.username.lower(): m.pk for m in members}
    by_label = {name.lower(): pk for pk, name in labels}
    by_epic = {e.slug.upper(): e.pk for e in epics}
    by_milestone = {pk for pk, _name, _target in milestones}

    def job() -> dict:
        """Ask the model and translate its answer into checked query params."""
        answer = client.parse_json(client.complete(messages, max_tokens=None))
        return search_params(
            answer,
            by_prefix=by_prefix,
            by_username=by_username,
            by_label=by_label,
            by_epic=by_epic,
            by_milestone=by_milestone,
        )

    return Prepared(runner.key_for("search", [messages, workspace.pk, user.pk]), job)


def _about(description: str) -> str:
    """Return a project's first description line as a `` — about`` suffix."""
    line = (description or "").strip().split("\n", 1)[0].strip()
    return f" — {_clip(line, 160)}" if line else ""


DATE_FIELDS = {
    "created",
    "updated",
    "completed",
    "due",
}


SEARCH_MISSING = {
    "size",
    "assignee",
    "due",
    "description",
    "labels",
    "epic",
    "milestone",
    "priority",
}
SEARCH_HAS = {
    "subtasks",
    "parent",
    "blockers",
    "blocking",
    "comments",
}
SEARCH_ORDER = {
    "id",
    "title",
    "status",
    "priority",
    "size",
    "assignee",
    "project",
    "due",
    "updated",
}


def search_params(
    answer: dict,
    *,
    by_prefix: dict,
    by_username: dict,
    by_label: dict,
    by_epic: dict | None = None,
    by_milestone: set | None = None,
) -> dict:
    """Validate a model's filter answer into All Tasks query parameters.

    Anything that does not name a real project, person, label or allowed
    value is dropped, so a confused model can narrow the list wrongly but
    never break the page or reach outside the workspace.

    Args:
        answer: The decoded JSON.
        by_prefix: ``PREFIX -> project id`` of the workspace.
        by_username: ``lowercase username -> user id`` of its members.
        by_label: ``lowercase label name -> label id``.
        by_epic: ``KEY -> epic id`` of the workspace's open epics.
        by_milestone: Ids of its open milestones.

    Returns:
        ``{"params": [(key, value), ...], "explain": str}``.
    """

    as_list = _as_list

    def people(key: str, *, unassigned: bool = False) -> list[str]:
        """Return ``me`` / user-id tokens for the usernames under ``key``."""
        return _people(answer.get(key), by_username, unassigned=unassigned)

    params: list[tuple[str, str]] = []
    for key, name in (("projects", "project"), ("exclude_projects", "xproject")):
        for prefix in as_list(answer.get(key)):
            if prefix.upper() in by_prefix:
                params.append((name, str(by_prefix[prefix.upper()])))
    params += [("assignee", v) for v in people("assignees", unassigned=True)]
    params += [("xassignee", v) for v in people("exclude_assignees", unassigned=True)]
    for key, name in (("labels", "label"), ("exclude_labels", "xlabel")):
        for label in as_list(answer.get(key)):
            if label.lower() in by_label:
                params.append((name, str(by_label[label.lower()])))
    statuses = [s for s in as_list(answer.get("status")) if s in Task.STATUS_VALUES]
    for status in statuses:
        params.append(("status", status))
    for status in as_list(answer.get("exclude_status")):
        if status in Task.STATUS_VALUES and status not in statuses:
            params.append(("xstatus", status))
    if any(s in (Task.STATUS_PLANNED, Task.STATUS_READY) for s in statuses):
        params.append(("show_backlog", "1"))
    for value in as_list(answer.get("priority")):
        if value.isdigit() and 1 <= int(value) <= 4:
            params.append(("priority", value))
    for value in as_list(answer.get("due")):
        if value in ("overdue", "soon", "none"):
            params.append(("due", value))
    after = _iso_date(answer.get("date_after"))
    before = _iso_date(answer.get("date_before"))
    field = str(answer.get("date_field") or "").strip()
    if (after or before) and field in DATE_FIELDS:
        params.append(("date_field", field))
        if after:
            params.append(("date_after", after))
        if before:
            params.append(("date_before", before))
    text = str(answer.get("text") or "").strip()
    if text:
        params.append(("q", text[:120]))
    params += _deeper_params(answer, by_username, by_epic or {}, by_milestone or set())
    return {"params": params, "explain": _clip(str(answer.get("explain") or ""), 200)}


def _as_list(value) -> list:
    """Return ``value`` as a list of stripped strings."""
    if value in (None, ""):
        return []
    values = value if isinstance(value, list) else [value]
    return [str(v).strip() for v in values if str(v).strip()]


def _people(value, by_username: dict, *, unassigned: bool = False) -> list[str]:
    """Return ``me`` / ``unassigned`` / user-id tokens for a list of usernames.

    Args:
        value: The model's list (or single value) of usernames.
        by_username: ``lowercase username -> user id``.
        unassigned: Whether ``unassigned`` is a valid token here.

    Returns:
        The tokens of the names that are real members.
    """
    out = []
    for name in _as_list(value):
        low = name.lower().lstrip("@")
        if low == "me" or (unassigned and low == "unassigned"):
            out.append(low)
        elif low in by_username:
            out.append(str(by_username[low]))
    return out


def _deeper_params(answer: dict, by_username: dict, by_epic: dict, by_milestone: set) -> list[tuple[str, str]]:
    """Validate the keys beyond the dock's chips: size, milestone, epic and the AI-only filters.

    Args:
        answer: The decoded JSON.
        by_username: ``lowercase username -> user id``.
        by_epic: ``KEY -> epic id`` of the open epics.
        by_milestone: Ids of the open milestones.

    Returns:
        Query parameters, in the order the keys are checked.
    """
    params = []
    for value in _as_list(answer.get("sizes")):
        if value.isdigit() and int(value) in (1, 2, 3, 5, 8, 13):
            params.append(("size", value))
    for value in _as_list(answer.get("milestones")):
        if value == "none" or (value.isdigit() and int(value) in by_milestone):
            params.append(("milestone", value))
    for key in _as_list(answer.get("epics")):
        if key.upper() in by_epic:
            params.append(("epic", str(by_epic[key.upper()])))
    params += [("reporter", v) for v in _people(answer.get("reporters"), by_username)]
    params += [("missing", v) for v in _as_list(answer.get("missing")) if v in SEARCH_MISSING]
    params += [("has", v) for v in _as_list(answer.get("has")) if v in SEARCH_HAS]
    params += [("commented_by", v) for v in _people(answer.get("commented_by"), by_username)]
    comments_min = str(answer.get("comments_min") or "").strip()
    if comments_min.isdigit() and 1 <= int(comments_min) <= 500:
        params.append(("comments_min", comments_min))
    params += [("touched_by", v) for v in _people(answer.get("touched_by"), by_username)]
    if answer.get("agent") is True or str(answer.get("agent")).lower() == "true":
        params.append(("agent", "1"))
    touched_after = _iso_date(answer.get("touched_after"))
    if touched_after and any(k in ("touched_by", "agent") for k, _v in params):
        params.append(("touched_after", touched_after))
    order = str(answer.get("order") or "").strip()
    if order.lstrip("-") in SEARCH_ORDER:
        params.append(("order", order))
    return params


def _iso_date(value) -> str:
    """Return ``value`` if it is a valid ``YYYY-MM-DD`` date, else ``""``."""
    try:
        return datetime.date.fromisoformat(str(value or "").strip()).isoformat()
    except ValueError:
        return ""
