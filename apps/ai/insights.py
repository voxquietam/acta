"""AI insights on the Dashboard, My Work and the Inbox (ADR 0047).

The rule these follow: the model is asked only what plain code cannot
work out, which is what text *means*. Everything countable (which tasks
are stale, overdue, unassigned, how many per theme) is computed here
without it, and the model's answer is validated against real ids before
anyone sees it.

Each ``prepare_*`` takes the querysets or rows the view already scoped to
what the reader may see, builds one prompt, and returns a
:class:`~apps.ai.features.Prepared` (or ``None`` when there is nothing to
ask about). Nothing here runs the model inline; the runner does, on a
background thread, and the result is cached by the prompt.
"""

from __future__ import annotations

import datetime

from django.db.models import Count, Max, Prefetch, Q
from django.utils import timezone

from apps.ai import client, runner
from apps.ai.features import (
    DESCRIPTION_CHARS,
    Prepared,
    _clip,
    _comment_lines,
    _messages,
    _person,
    _status,
    _task_line,
    _text_job,
)
from apps.comments.models import Comment
from apps.tasks.models import Task

OPEN_STATUSES = [
    Task.STATUS_PLANNED,
    Task.STATUS_READY,
    Task.STATUS_TODO,
    Task.STATUS_IN_PROGRESS,
    Task.STATUS_IN_REVIEW,
]

#: Similarity above which two tasks in different projects are worth
#: showing the model as a possible hidden link.
LINK_MIN_SCORE = 0.68
LINK_PAIRS = 10
THEMES_MIN_TASKS = 8
THEMES_MAX_TASKS = 150
DRIFT_MILESTONES = 3
START_TASKS = 6
PREP_PAST_TASKS = 3
URGENT_NOTIFICATIONS = 25
QUESTION_COMMENTS = 30
QUESTION_DAYS = 7
DECISION_TASKS = 4
DECISION_DAYS = 14


def _one_line(text: str, limit: int) -> str:
    """Return ``text`` flattened to one line and clipped."""
    return _clip(" ".join((text or "").split()), limit)


def _json_job(messages: list[dict], validate, *, think: bool = False):
    """Return a runner job that asks for JSON and validates the answer.

    Args:
        messages: The prompt.
        validate: Callable turning the decoded JSON into what is cached.
        think: Let a thinking model reason first. Only the cards that weigh
            many facts against each other (hidden links, goal vs work) do.

    Returns:
        A zero-argument callable.
    """

    def job():
        """Ask the model and keep only what checks out."""
        return validate(client.parse_json(client.complete(messages, think=think)))

    return job


def _items(answer: dict, key: str) -> list[dict]:
    """Return ``answer[key]`` when it is a list of objects, else ``[]``."""
    value = answer.get(key) if isinstance(answer, dict) else None
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _strings(value, *, limit: int, chars: int) -> list[str]:
    """Return up to ``limit`` non-empty strings from a model list, clipped."""
    if not isinstance(value, list):
        return []
    out = [_one_line(str(v), chars) for v in value if str(v or "").strip() and str(v).strip().lower() != "null"]
    return out[:limit]


# ---------------------------------------------------------------- dashboard: hidden links

LINKS_INSTRUCTIONS = (
    "Each numbered pair below is two open tasks from different projects whose text is similar. "
    "Decide for each what the link really is: 'same' (the same work done twice), 'affects' (a "
    "change made in one will change what the other must do), 'related' (same subject, worth "
    "knowing about each other) or 'none' (only the words look alike). Answer with a JSON object "
    'only: {"pairs": [{"n": 1, "kind": "same|affects|related|none", "why": "one short sentence '
    'naming what links them"}]}.'
)
LINK_KINDS = {
    "same",
    "affects",
    "related",
}


def prepare_links(tasks, *, workspace, user) -> Prepared | None:
    """Find tasks in different projects that are about the same thing.

    Embeddings pick the candidate pairs (closest texts across projects,
    not already linked); the model reads them and says which are real and
    how. Pairs it calls ``none`` are dropped.

    Args:
        tasks: Task queryset the reader may see.
        workspace: The active workspace.
        user: The reader.

    Returns:
        The prepared prompt, or ``None`` without candidates.
    """
    from apps.tasks import similarity

    open_rows = (
        tasks.filter(project__workspace=workspace, archived_at__isnull=True, kind=Task.KIND_TASK)
        .filter(status__in=OPEN_STATUSES)
        .order_by("-updated_at")
        .values_list("id", "project_id")[:400]
    )
    among = dict(open_rows)
    if len(among) < 2:
        return None
    through_blocks = Task.blocks.through.objects.filter(from_task_id__in=among).values_list(
        "from_task_id", "to_task_id"
    )
    through_related = Task.related.through.objects.filter(from_task_id__in=among).values_list(
        "from_task_id",
        "to_task_id",
    )
    linked = {tuple(sorted(pair)) for pair in [*through_blocks, *through_related]}
    pairs = similarity.close_pairs(
        workspace.pk,
        among=among,
        min_score=LINK_MIN_SCORE,
        limit=LINK_PAIRS,
        skip=linked,
    )
    if not pairs:
        return None
    by_id = Task.objects.select_related("project").in_bulk({i for a, b, _s in pairs for i in (a, b)})
    lines = []
    for n, (a, b, _score) in enumerate(pairs, start=1):
        left, right = by_id[a], by_id[b]
        lines += [
            f"{n}. {left.slug} «{_clip(left.title, 140)}»: {_one_line(left.description, 300)}",
            f"   {right.slug} «{_clip(right.title, 140)}»: {_one_line(right.description, 300)}",
        ]
    messages = _messages(LINKS_INSTRUCTIONS + "\n\n" + "\n".join(lines), user)

    def validate(answer) -> list[dict]:
        """Keep the pairs the model calls real, by task id."""
        out = []
        for item in _items(answer, "pairs"):
            try:
                n = int(item.get("n"))
            except (TypeError, ValueError):
                continue
            kind = str(item.get("kind") or "").strip().lower()
            if 1 <= n <= len(pairs) and kind in LINK_KINDS:
                a, b, _score = pairs[n - 1]
                out.append({"a": a, "b": b, "kind": kind, "why": _one_line(str(item.get("why") or ""), 200)})
        return out

    return Prepared(runner.key_for("links", messages), _json_job(messages, validate, think=True))


# ---------------------------------------------------------------- dashboard: themes

THEMES_INSTRUCTIONS = (
    "Below is every task worked on in the period. Group them into 3 to 5 themes by what the work "
    "was really about (not by project or status). Each task goes into at most one theme; leave out "
    "tasks that fit nothing. Answer with a JSON object only: "
    '{"themes": [{"name": "2-5 words", "keys": ["KEY-1", ...], "note": "one short sentence on what '
    'happened in this theme"}]}.'
)


def prepare_themes(tasks, *, workspace, user, days: int) -> Prepared | None:
    """Cluster the period's work into themes by meaning.

    The model only names the groups; how many tasks each holds and its
    share of the period are counted here from the keys it returned.

    Args:
        tasks: Task queryset the reader may see.
        workspace: The active workspace.
        user: The reader.
        days: Length of the period, from the dashboard range.

    Returns:
        The prepared prompt, or ``None`` for a quiet period.
    """
    since = timezone.now() - datetime.timedelta(days=days)
    rows = list(
        tasks.filter(project__workspace=workspace, archived_at__isnull=True, kind=Task.KIND_TASK)
        .filter(Q(updated_at__gte=since) | Q(completed_at__gte=since))
        .exclude(status=Task.STATUS_CANCELLED)
        .select_related("project")
        .order_by("-updated_at")[:THEMES_MAX_TASKS],
    )
    if len(rows) < THEMES_MIN_TASKS:
        return None
    lines = [
        f"Period: the last {days} days",
        "",
        *(f"{t.slug} [{_status(t.status)}] {_clip(t.title, 140)}" for t in sorted(rows, key=lambda t: t.slug)),
    ]
    messages = _messages(THEMES_INSTRUCTIONS + "\n\n" + "\n".join(lines), user)
    known = {t.slug.upper(): t.pk for t in rows}
    total = len(rows)

    def validate(answer) -> dict:
        """Count each theme's real tasks and drop empty themes."""
        seen = set()
        themes = []
        for item in _items(answer, "themes"):
            ids = []
            for key in item.get("keys") or []:
                pk = known.get(str(key).strip().upper())
                if pk and pk not in seen:
                    seen.add(pk)
                    ids.append(pk)
            name = _one_line(str(item.get("name") or ""), 60)
            if ids and name:
                themes.append(
                    {
                        "name": name,
                        "note": _one_line(str(item.get("note") or ""), 200),
                        "ids": ids,
                        "count": len(ids),
                        "share": round(100 * len(ids) / total),
                    },
                )
        themes.sort(key=lambda theme: -theme["count"])
        return {"total": total, "themes": themes[:5]}

    return Prepared(runner.key_for("themes", messages), _json_job(messages, validate))


# ---------------------------------------------------------------- dashboard: plan vs reality

DRIFT_INSTRUCTIONS = (
    "For each milestone below, compare its stated goal with the work actually attached to it (task "
    "titles and statuses) and the recent commits logged against that work. Say whether the work "
    "serves the goal: 'on_goal', 'drifting' (much of the work is about something the goal does not "
    "ask for, or the goal's key part has no work) or 'unclear' (too little to tell). Answer with a "
    'JSON object only: {"milestones": [{"id": 1, "verdict": "on_goal|drifting|unclear", "note": "one '
    'or two short sentences: what the goal asks for and what the work is really about"}]}.'
)
DRIFT_VERDICTS = {
    "on_goal",
    "drifting",
    "unclear",
}


def prepare_drift(tasks, *, workspace, user) -> Prepared | None:
    """Compare each open milestone's goal with the work attached to it.

    Args:
        tasks: Task queryset the reader may see.
        workspace: The active workspace.
        user: The reader.

    Returns:
        The prepared prompt, or ``None`` when no milestone has a goal and
        enough work to compare.
    """
    from apps.agents.models import AgentSessionEntry
    from apps.milestones.models import Milestone

    milestones = list(
        Milestone.objects.filter(workspace=workspace, closed_at__isnull=True)
        .exclude(description="")
        .order_by("target_date")[:10],
    )
    blocks = []
    picked = {}
    since = timezone.now() - datetime.timedelta(days=30)
    for milestone in milestones:
        work = list(
            tasks.filter(milestone=milestone, archived_at__isnull=True)
            .exclude(status=Task.STATUS_CANCELLED)
            .select_related("assignee")
            .order_by("-updated_at")[:40],
        )
        if len(work) < 3:
            continue
        commits = list(
            AgentSessionEntry.objects.filter(
                kind=AgentSessionEntry.KIND_COMMIT,
                session__task__in=[t.pk for t in work],
                created_at__gte=since,
            )
            .order_by("-created_at")
            .values_list("text", flat=True)[:15],
        )
        picked[milestone.pk] = milestone
        today = timezone.localdate()
        blocks += [
            f"Milestone id {milestone.pk}: {milestone.name} (target {milestone.target_date.isoformat()})",
            "Goal: " + _clip(milestone.description, 800),
            "Work:",
            *(_task_line(t, today) for t in work),
        ]
        if commits:
            blocks += ["Recent commits:", *(f"- {_one_line(c, 140)}" for c in commits)]
        blocks.append("")
        if len(picked) >= DRIFT_MILESTONES:
            break
    if not picked:
        return None
    messages = _messages(DRIFT_INSTRUCTIONS + "\n\n" + "\n".join(blocks), user)

    def validate(answer) -> list[dict]:
        """Keep verdicts for the milestones that were asked about."""
        out = []
        for item in _items(answer, "milestones"):
            try:
                pk = int(item.get("id"))
            except (TypeError, ValueError):
                continue
            verdict = str(item.get("verdict") or "").strip().lower()
            if pk in picked and verdict in DRIFT_VERDICTS:
                out.append({"id": pk, "verdict": verdict, "note": _one_line(str(item.get("note") or ""), 300)})
        return out

    return Prepared(runner.key_for("drift", messages), _json_job(messages, validate, think=True))


# ---------------------------------------------------------------- my work: before you start

START_INSTRUCTIONS = (
    "These are tasks the reader is about to start. For each, read the description and say only "
    "what a person would need to ask before starting: missing acceptance criteria, unclear who it is "
    "for or what the input is, contradictions in the text. Do not invent problems: a clear task gets "
    "no gaps. Then say whether it should be split: only when the text plainly holds several "
    "independent pieces of work or far more than its size suggests, propose up to 5 subtask titles "
    "in the task's own language; otherwise an empty list. Answer with a JSON object only: "
    '{"tasks": [{"key": "KEY-1", "gaps": ["short question or gap", ...], "split": ["subtask title", '
    '...], "split_why": "one short sentence"}]}.'
)


def prepare_before_start(tasks, *, user) -> Prepared | None:
    """Check the reader's next tasks for gaps and for work that should be split.

    Args:
        tasks: Task queryset the reader may see.
        user: The reader, whose to-do and ready tasks are checked.

    Returns:
        The prepared prompt, or ``None`` with nothing queued.
    """
    queued = list(
        tasks.filter(
            assignee=user,
            archived_at__isnull=True,
            kind=Task.KIND_TASK,
            status__in=[
                Task.STATUS_TODO,
                Task.STATUS_READY,
            ],
        )
        .select_related("project")
        .annotate(subtask_count=Count("subtasks"))
        .order_by("due_date", "priority", "-updated_at")[: START_TASKS * 2],
    )
    queued.sort(key=lambda t: (t.priority == Task.NO_PRIORITY, t.priority, t.due_date or datetime.date.max))
    queued = queued[:START_TASKS]
    if not queued:
        return None
    lines = []
    for task in queued:
        criteria = [str(c.get("text") or c) for c in (task.done_criteria or []) if c]
        lines += [
            f"{task.slug}: {_clip(task.title, 160)}",
            f"Size: {task.size or 'not set'}; subtasks: {task.subtask_count}",
            "Description: " + (_clip(task.description, DESCRIPTION_CHARS) or "(none)"),
        ]
        if criteria:
            lines.append("Done criteria: " + "; ".join(_clip(c, 120) for c in criteria[:8]))
        lines.append("")
    messages = _messages(START_INSTRUCTIONS + "\n\n" + "\n".join(lines), user)
    known = {t.slug.upper(): t for t in queued}

    def validate(answer) -> list[dict]:
        """Keep tasks that have a gap or a split, in queue order."""
        found = {}
        for item in _items(answer, "tasks"):
            task = known.get(str(item.get("key") or "").strip().upper())
            if task is None:
                continue
            gaps = _strings(item.get("gaps"), limit=3, chars=160)
            split = [] if task.subtask_count else _strings(item.get("split"), limit=5, chars=120)
            if len(split) < 2:
                split = []
            if gaps or split:
                found[task.pk] = {
                    "id": task.pk,
                    "gaps": gaps,
                    "split": split,
                    "split_why": _one_line(str(item.get("split_why") or ""), 200) if split else "",
                }
        return [found[t.pk] for t in queued if t.pk in found]

    return Prepared(runner.key_for("start", messages), _json_job(messages, validate))


# ---------------------------------------------------------------- task: how was this done before

PREP_INSTRUCTIONS = (
    "The reader is about to work on the task below. Under it are finished tasks that are similar. "
    "From them, write what is useful before starting: how similar work was done, decisions already "
    "made, and the traps people hit. Only what the material shows; if the past tasks do not "
    "really help, say so in one line. Otherwise answer with 2-5 Markdown bullets, one point "
    "each, 30 words at most: '- KEY-1: the point', starting with the key of the task the point "
    "comes from. No headings, no other text."
)


def prepare_prep(task, past: list, *, user) -> Prepared | None:
    """Brief the reader from similar finished tasks and their comments.

    Args:
        task: The task about to be worked on.
        past: Similar finished tasks, best first, with ``comments`` loaded
            oldest first.
        user: The reader.

    Returns:
        The prepared prompt, or ``None`` without past tasks.
    """
    if not past:
        return None
    lines = [
        f"Task: {task.slug} {_clip(task.title, 160)}",
        "Description: " + (_clip(task.description, 800) or "(none)"),
        "",
        "Finished similar tasks:",
    ]
    for done in past[:PREP_PAST_TASKS]:
        comments = list(done.comments.all())[-6:]
        lines += [
            f"{done.slug}: {_clip(done.title, 160)}",
            "Description: " + (_clip(done.description, 600) or "(none)"),
        ]
        if comments:
            lines += ["Comments:", *_comment_lines(comments)]
        lines.append("")
    messages = _messages(PREP_INSTRUCTIONS + "\n\n" + "\n".join(lines), user)
    return Prepared(runner.key_for("prep", messages), _text_job(messages, max_chars=1100))


def past_tasks_for(task, *, visible) -> list:
    """Return similar finished tasks for :func:`prepare_prep`, best first.

    Reads stored vectors only, so it never waits on the embedding host.

    Args:
        task: The task.
        visible: Task queryset the reader may see.

    Returns:
        Up to :data:`PREP_PAST_TASKS` done tasks with comments prefetched.
    """
    from apps.tasks import similarity

    found = similarity.stored_neighbours_of_task(task, limit=12)
    if not found:
        return []
    order = {pk: rank for rank, (pk, _score) in enumerate(found)}
    done = list(
        visible.filter(pk__in=order, status=Task.STATUS_DONE)
        .select_related("project")
        .prefetch_related(
            Prefetch(
                "comments",
                queryset=Comment.objects.select_related("author").order_by("created_at"),
            ),
        ),
    )
    done.sort(key=lambda t: order[t.pk])
    return done[:PREP_PAST_TASKS]


# ---------------------------------------------------------------- inbox: urgent by text

URGENT_INSTRUCTIONS = (
    "Below are the reader's unread notifications with their text. Pick only the ones whose words "
    "show real urgency: something is broken for users, a deadline is today or past, someone is "
    "blocked and waiting on the reader, money or data is at risk. A polite 'when you have time' is "
    "not urgent. Usually none or one or two are. Answer with a JSON object only: "
    '{"urgent": [{"id": 1, "why": "a few words"}]}.'
)


def prepare_urgent(notifications: list, *, user) -> Prepared | None:
    """Pick unread notifications that are urgent by their wording.

    Args:
        notifications: Unread notifications with ``actor``, ``task`` and
            ``comment`` loaded, newest first.
        user: The reader.

    Returns:
        The prepared prompt, or ``None`` with nothing to read.
    """
    rows = []
    for item in notifications[:URGENT_NOTIFICATIONS]:
        text = item.comment.body if item.comment_id else item.preview
        if not (text or "").strip():
            continue
        where = item.task.slug if item.task_id else ""
        rows.append((item.pk, f"id {item.pk} · {item.kind} · {_person(item.actor)} {where}: {_one_line(text, 400)}"))
    if not rows:
        return None
    messages = _messages(URGENT_INSTRUCTIONS + "\n\n" + "\n".join(line for _pk, line in rows), user)
    known = {pk for pk, _line in rows}

    def validate(answer) -> list[dict]:
        """Keep urgent picks that are real notification ids."""
        out = []
        for item in _items(answer, "urgent"):
            try:
                pk = int(item.get("id"))
            except (TypeError, ValueError):
                continue
            if pk in known:
                out.append({"id": pk, "why": _one_line(str(item.get("why") or ""), 120)})
        return out[:5]

    return Prepared(runner.key_for("urgent", messages), _json_job(messages, validate))


# ---------------------------------------------------------------- inbox: questions for you

QUESTIONS_INSTRUCTIONS = (
    "Below is what the reader works on, then recent comments by other people that did not mention "
    "the reader. Pick only comments that ask a question or need a decision that falls in the "
    "reader's area, judging by what they work on, so the reader should answer even though nobody "
    "tagged them. Usually there are few or none. Answer with a JSON object only: "
    '{"questions": [{"id": 1, "why": "a few words on why it is theirs"}]}.'
)


def question_candidates(comments, *, user) -> list:
    """Narrow recent comments to those that ask something and skip the reader.

    Plain code does the cheap part: a question mark, not written by the
    reader, no ``@mention`` of them, no mention notification for them.

    Args:
        comments: Comment queryset on tasks the reader may see.
        user: The reader.

    Returns:
        Comments, newest first, with ``author`` and ``task__project``
        loaded.
    """
    from apps.notifications.models import Notification

    since = timezone.now() - datetime.timedelta(days=QUESTION_DAYS)
    mentioned = Notification.objects.filter(
        recipient=user,
        kind=Notification.Kind.MENTION,
        comment_id__isnull=False,
    ).values("comment_id")
    rows = (
        comments.filter(created_at__gte=since, task__isnull=False, body__contains="?")
        .exclude(author=user)
        .exclude(pk__in=mentioned)
        .select_related("author", "task__project")
        .order_by("-created_at")[: QUESTION_COMMENTS * 2]
    )
    handle = f"@{user.username}".lower()
    return [c for c in rows if handle not in c.body.lower()][:QUESTION_COMMENTS]


def prepare_questions(comments: list, *, user, tasks) -> Prepared | None:
    """Find comments that ask the reader's area something without tagging them.

    Args:
        comments: From :func:`question_candidates`.
        user: The reader.
        tasks: Task queryset the reader may see, for their area.

    Returns:
        The prepared prompt, or ``None`` without candidates.
    """
    if not comments:
        return None
    mine = list(
        tasks.filter(assignee=user, archived_at__isnull=True)
        .exclude(status=Task.STATUS_CANCELLED)
        .select_related("project")
        .order_by("-updated_at")
        .values_list("project__slug_prefix", "title")[:30],
    )
    lines = [
        f"Reader: {_person(user)}",
        "Their tasks (open and recent): " + "; ".join(f"{prefix}: {_clip(title, 90)}" for prefix, title in mine),
        "",
        "Comments:",
        *(
            f"id {c.pk} · {_person(c.author)} on {c.task.slug} «{_clip(c.task.title, 90)}»: {_one_line(c.body, 400)}"
            for c in comments
        ),
    ]
    messages = _messages(QUESTIONS_INSTRUCTIONS + "\n\n" + "\n".join(lines), user)
    known = {c.pk for c in comments}

    def validate(answer) -> list[dict]:
        """Keep picks that are real candidate comment ids."""
        out = []
        for item in _items(answer, "questions"):
            try:
                pk = int(item.get("id"))
            except (TypeError, ValueError):
                continue
            if pk in known:
                out.append({"id": pk, "why": _one_line(str(item.get("why") or ""), 140)})
        return out[:5]

    return Prepared(runner.key_for("questions", messages), _json_job(messages, validate))


# ---------------------------------------------------------------- inbox: decisions not in the task

DECISIONS_INSTRUCTIONS = (
    "For each task below, compare its description with its comments. List only decisions the "
    "comments clearly agreed on (a choice made, scope changed, a date or approach fixed) that the "
    "description does not reflect yet. Not open questions, not opinions. Most tasks have none. "
    'Answer with a JSON object only: {"tasks": [{"key": "KEY-1", "decisions": ["short sentence", ...]}]}.'
)


def decision_candidates(tasks, *, user) -> list:
    """Return the reader's tasks with a recent, real discussion.

    Args:
        tasks: Task queryset the reader may see.
        user: The reader (assignee or reporter).

    Returns:
        Up to :data:`DECISION_TASKS` tasks, most recently discussed first,
        with comments loaded oldest first.
    """
    since = timezone.now() - datetime.timedelta(days=DECISION_DAYS)
    return list(
        tasks.filter(Q(assignee=user) | Q(reporter=user), archived_at__isnull=True)
        .exclude(status=Task.STATUS_CANCELLED)
        .annotate(comment_count=Count("comments", distinct=True), last_comment=Max("comments__created_at"))
        .filter(comment_count__gte=3, last_comment__gte=since)
        .select_related("project")
        .prefetch_related(
            Prefetch(
                "comments",
                queryset=Comment.objects.select_related("author").order_by("created_at"),
            ),
        )
        .order_by("-last_comment")[:DECISION_TASKS],
    )


def prepare_decisions(candidates: list, *, user) -> Prepared | None:
    """Find what discussions agreed on that the task text does not say.

    Args:
        candidates: From :func:`decision_candidates`.
        user: The reader.

    Returns:
        The prepared prompt, or ``None`` without candidates.
    """
    if not candidates:
        return None
    lines = []
    for task in candidates:
        comments = list(task.comments.all())[-12:]
        lines += [
            f"{task.slug}: {_clip(task.title, 160)}",
            "Description: " + (_clip(task.description, DESCRIPTION_CHARS) or "(none)"),
            "Comments:",
            *_comment_lines(comments),
            "",
        ]
    messages = _messages(DECISIONS_INSTRUCTIONS + "\n\n" + "\n".join(lines), user)
    known = {t.slug.upper(): t.pk for t in candidates}

    def validate(answer) -> list[dict]:
        """Keep tasks that really have unrecorded decisions."""
        out = []
        for item in _items(answer, "tasks"):
            pk = known.get(str(item.get("key") or "").strip().upper())
            decisions = _strings(item.get("decisions"), limit=4, chars=200)
            if pk and decisions:
                out.append({"id": pk, "decisions": decisions})
        return out

    return Prepared(runner.key_for("decisions", messages), _json_job(messages, validate))
