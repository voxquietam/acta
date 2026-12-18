"""Server instructions and prompts for the Acta MCP server.

Two things a client gets besides tools:

* :data:`SERVER_INSTRUCTIONS` — sent once in the ``initialize`` answer.
  Claude Code, Claude Desktop and Cursor put it in the model's context
  for the whole session, so the working rules (search before creating,
  fill the fields, ask instead of guessing, archive rather than delete)
  are said once here instead of in every tool description.
* :data:`PROMPTS` — named workflows. Claude Code shows them as slash
  commands (``/mcp__acta__standup``), Claude Desktop in its prompt
  picker. Each expands into instructions for the user's own model,
  which does the reading and the writing with its own tokens: the
  server needs no language model of its own (ADR 0044).
"""

from __future__ import annotations

import json
from typing import Any

from mcp.types import GetPromptResult, Prompt, PromptArgument, PromptMessage, TextContent

from apps.accounts.models import User
from apps.mcp.tools import briefs, insights

SERVER_INSTRUCTIONS = """\
Acta is the team's task tracker and the shared record of who did what, people and AI agents alike. \
Everything you change is logged under the user's name with via=mcp, and they will see it.

Keys: a task is PREFIX-NUMBER (ACTA-128), a project is its prefix (ACTA). acta_get also takes Acta URLs.
Prefixes are unique per workspace only: when one is ambiguous, qualify it with the workspace slug \
(team/SER, team/SER-12); the error names the options.

Working rules:
- Start with acta_context to learn who the user is and which projects exist; pick the project from its \
name and "about" line. If two could fit, ask.
- Before creating a task, run acta_search similar_to=<title>. If the same work exists, update or comment on it \
instead; if it is related, create and link it (related) or make it a subtask (parent).
- A task needs size, assignee and priority. Ask the person who owns it and how urgent it is rather than \
guessing; "me" means the user. Estimate size yourself if they did not give one (leave size_from_user unset). \
Set due date, epic and milestone when the work plainly has them.
- Archive rather than delete. Delete only when asked; it is a dry run until confirm=true.
- When you change a task for a reason, say why in the same acta_task_save call (comment).
- For "what should I do", "how is X going" and "what happened" use acta_focus, acta_project_health and \
acta_activity summary=true; they already apply Acta's own ranking, forecast and grouping.
- When you work on a task (code, research, a plan), keep a work log with acta_session: start with the task \
and a short plan, log steps, test runs and commits or PRs, finish with a summary. People read it on the task, \
and your changes are grouped so they can undo them. Log each commit's hash with acta_session action=log \
kind=commit. Never put task keys or tracker links in commit messages, branch names or code.
- When a decision is the person's (scope, deleting, anything risky or ambiguous), ask instead of guessing. \
Ask the person you are talking to in the chat. When someone else must decide, or you run unattended, use acta_session \
action=ask (to=<username>), go on with other work, and read the answer later with action=check.
- If acta_context returns questions_for_you, show them to the person (who asks, the task, the options) \
and record each answer they give with acta_session action=answer. Show proposals_for_you (acta_proposal \
action=get for the diff) and milestone_warnings the same way.
- Changes that touch many tasks or are the person's call (re-planning, triage, scope cuts, an epic from a \
spec) go through acta_proposal action=create, not straight into the tasks. Apply a proposal only after the \
person approved it, in this chat or in its review card; never approve one on your own.
- A task can be a spec: acta_get shows its plan, done_criteria, readiness and its epic's context. Follow the \
plan, tick steps and criteria with acta_task_save as they are met, and do not call a task done while a \
criterion is open. When you plan work for someone else (or another agent), write plan and done_criteria.
- Statuses: planned, ready, to-do, in-progress, in-review, done, cancelled (won't do). Priority 1 urgent .. 4 low, \
0 none. Size is 1, 2, 3, 5, 8 or 13.
"""


def _arg(name: str, description: str, required: bool = False) -> PromptArgument:
    """Build one prompt argument.

    Args:
        name: Argument name.
        description: What the user should pass.
        required: Whether the prompt needs it.

    Returns:
        The :class:`PromptArgument`.
    """
    return PromptArgument(name=name, description=description, required=required)


PROMPTS: list[Prompt] = [
    Prompt(
        name="standup",
        title="Stand-up",
        description="What I did since the last working day, what I am doing next, and what blocks me.",
        arguments=[
            _arg("workspace", "Workspace slug, if you belong to more than one"),
        ],
    ),
    Prompt(
        name="start-task",
        title="Start a task",
        description="Load a task with its context, take it into progress and plan the work.",
        arguments=[
            _arg("task", "Task key, e.g. ACTA-128, or its URL", required=True),
        ],
    ),
    Prompt(
        name="finish-task",
        title="Finish a task",
        description="Write up what was done on a task and move it to review or done.",
        arguments=[
            _arg("task", "Task key, e.g. ACTA-128", required=True),
        ],
    ),
    Prompt(
        name="plan-from-spec",
        title="Plan from a spec",
        description="Break a spec or brief into an epic and sized tasks with done criteria, approved as one batch.",
        arguments=[
            _arg("project", "Project prefix the work belongs to", required=True),
            _arg("spec", "The text to plan from (or say where it is)"),
        ],
    ),
    Prompt(
        name="triage",
        title="Triage",
        description="Go through unowned, unsized or unprioritised work in a project and propose the missing fields.",
        arguments=[
            _arg("project", "Project prefix", required=True),
        ],
    ),
    Prompt(
        name="pulse",
        title="Pulse",
        description="The team digest: what moved, what is stuck, milestones at risk, what agents did, what waits.",
        arguments=[
            _arg("scope", "Project prefix or workspace slug", required=True),
            _arg("period", "day or week (default week)"),
        ],
    ),
    Prompt(
        name="milestone",
        title="Milestone briefing",
        description="What is left, what blocks it, the forecast date and the risk; scope trade-offs if it slips.",
        arguments=[
            _arg("milestone", "Milestone id, milestone:12, its URL or its name", required=True),
        ],
    ),
    Prompt(
        name="release-notes",
        title="Release notes",
        description="Draft release notes from a milestone's finished tasks and the agents' summaries.",
        arguments=[
            _arg("milestone", "Milestone id, milestone:12, its URL or its name", required=True),
        ],
    ),
    Prompt(
        name="epic-review",
        title="Epic review",
        description="How far an epic really is against its goal, and what is missing (tests, migrations, docs).",
        arguments=[
            _arg("epic", "Epic key, e.g. ACTA-40", required=True),
        ],
    ),
    Prompt(
        name="update",
        title="Project update",
        description="Write and publish the project's status update: only what changed since the previous one.",
        arguments=[
            _arg("project", "Project prefix", required=True),
        ],
    ),
]

_PROMPTS_BY_NAME = {prompt.name: prompt for prompt in PROMPTS}


def _text(arguments: dict[str, str], name: str) -> str:
    """Return a prompt argument stripped, or an empty string.

    Args:
        arguments: The arguments the client sent.
        name: Which one.

    Returns:
        The value, stripped.
    """
    return (arguments.get(name) or "").strip()


def _task_context(user: User, ref: str) -> str:
    """Return a task's record as a JSON block to open a prompt with.

    Embedding it saves the model a round trip before it can say anything
    useful, and a reference that does not resolve fails here, where the
    person can see it, rather than three steps into the workflow.

    Args:
        user: The caller.
        ref: Task key or URL.

    Returns:
        The task as indented JSON.
    """
    from apps.mcp.tools.catalog import get

    payload = get(user, {"ref": ref, "activity_limit": 10})
    if payload.get("type") != "task":
        raise ValueError(f"{ref!r} is not a task.")
    return json.dumps(payload, ensure_ascii=False, indent=1, default=str)


def _json(payload: Any) -> str:
    """Return a payload as a fenced JSON block for a prompt.

    Args:
        payload: What a tool would have returned.

    Returns:
        The block, compact enough not to waste the model's context.
    """
    return "```json\n" + json.dumps(payload, ensure_ascii=False, indent=1, default=str) + "\n```"


def _milestone_id(user: User, ref: str) -> int:
    """Resolve what a person types for a milestone to its id.

    Takes ``12``, ``milestone:12``, a milestone URL, or a name (matched
    case-insensitively among the caller's open milestones).

    Args:
        user: The caller.
        ref: What they typed.

    Returns:
        The milestone's id.

    Raises:
        ValueError: When nothing or more than one milestone matches.
    """
    from apps.mcp.tools._shared import user_workspace_ids
    from apps.mcp.tools.catalog import parse_ref
    from apps.milestones.models import Milestone

    text = ref.strip()
    if text.isdigit():
        return int(text)
    try:
        kind, key = parse_ref(text)
    except ValueError:
        kind, key = None, None
    if kind == "milestone":
        return key
    matches = list(
        Milestone.objects.filter(
            workspace_id__in=user_workspace_ids(user),
            closed_at__isnull=True,
            name__icontains=text,
        ).values_list("id", "name")[:5],
    )
    exact = [row for row in matches if row[1].lower() == text.lower()]
    if len(exact) == 1 or len(matches) == 1:
        return (exact or matches)[0][0]
    if not matches:
        raise ValueError(f"No open milestone matches {ref!r}.")
    raise ValueError(f"{ref!r} matches several milestones: " + ", ".join(f"{name} ({pk})" for pk, name in matches))


def _scope_args(user: User, scope: str) -> dict[str, str]:
    """Tell a project prefix from a workspace slug.

    Args:
        user: The caller.
        scope: What the person typed.

    Returns:
        ``{"project": ...}`` when it names a project the caller can see,
        ``{"workspace": ...}`` otherwise.
    """
    from apps.mcp.tools._shared import resolve_project

    text = scope.strip()
    try:
        resolve_project(user, text.upper() if "/" not in text else text)
    except ValueError:
        return {"workspace": text}
    return {"project": text.upper() if "/" not in text else text}


def _update_body(user: User, ref: str) -> str:
    """Return the ``update`` prompt: the same facts the server's own weekly update is written from.

    Args:
        user: The caller.
        ref: The project prefix.

    Returns:
        The instruction text.
    """
    from django.utils import timezone

    from apps.ai import project_updates
    from apps.mcp.tools._shared import resolve_project

    text = ref.strip()
    project = resolve_project(user, text.upper() if "/" not in text else text)
    now = timezone.now()
    material = project_updates.gather(project, project_updates.window_start(project, now), now)
    if not material.events:
        return (
            f"Nothing happened in Acta project {project.slug_prefix} since its previous update "
            f"({material.since:%Y-%m-%d}): no task finished, moved, was added or discussed, and no agent "
            "worked on it. Tell me so in one line and post nothing unless I ask for an update anyway."
        )
    health, reasons = project_updates.project_health(project)
    return (
        f"{project_updates.weekly_prompt(project, material, health, reasons)}\n"
        "- The readers are mostly not technical: no function, file or variable names, code, commit hashes or "
        "jargon; say in everyday words what changed for the people who use the work.\n"
        "- Write it in the language of the previous update, or in the language I write to you in.\n\n"
        "Then publish it right away with acta_project action=post_update "
        f'project="{project.slug_prefix}" health="{health}" body=<the update>. Keep the health exactly as '
        "Acta set it: it comes from the milestone forecasts, not from the wording. After posting, show me "
        "the update and say that I can edit it on the project page."
    )


def _body(user: User, name: str, arguments: dict[str, str]) -> str:
    """Return the instruction text a prompt expands into.

    Args:
        user: The caller.
        name: The prompt's name.
        arguments: Its arguments.

    Returns:
        The text of the single user message.
    """
    workspace = _text(arguments, "workspace")
    scope = f' workspace="{workspace}"' if workspace else ""
    if name == "standup":
        return (
            "Prepare my stand-up from Acta.\n"
            f"1. Call acta_activity summary=true actor=me{scope} with since = the start of my previous working "
            "day (Friday if today is Monday).\n"
            f"2. Call acta_focus{scope}.\n"
            "3. Write three short sections: Done (tasks completed or moved forward, with keys), Next (the top "
            "of do_first, then pick_next), Blocked (anything waiting on someone, and on whom). Keep it under "
            "120 words, in the language I write to you in. Do not change anything in Acta."
        )
    if name == "start-task":
        task = _text(arguments, "task")
        return (
            f"I am starting work on {task}. Its current record:\n\n```json\n{_task_context(user, task)}\n```\n\n"
            "1. Read the description, the spec (plan, done_criteria, the project's definition_of_done), "
            "epic_context (the epic's goal, decisions already made, what the finished sibling tasks did) and the "
            "comments. If it is blocked by unfinished work, or spec.readiness says it is not ready, tell me what "
            "is missing before anything else.\n"
            "2. If it is not assigned to me or not in progress, set assignee=me and status=in-progress with "
            "acta_task_save, and say so.\n"
            "3. If we are in a code repository, find the code this touches.\n"
            "4. If the task has a plan, follow it; otherwise propose a short plan and done criteria. After I agree, "
            "save them on the task (acta_task_save plan=[...] done_criteria=[...]) so the next agent can follow "
            f"them, open your work log with acta_session action=start task={task} plan=[...the steps...], and "
            "log progress there as you go (steps, test runs, commits) rather than in comments. Tick plan steps "
            "on the task as they are done."
        )
    if name == "finish-task":
        task = _text(arguments, "task")
        return (
            f"I have finished working on {task}. Its current record:\n\n```json\n{_task_context(user, task)}\n```\n\n"
            "1. Check every done criterion and the project's definition_of_done against what was actually done; "
            "say which are met, with the evidence (tests, commits), and which are not.\n"
            "2. Summarise what was done in this session: changes, decisions, tests run, links (PR, commits).\n"
            "3. Show me the summary and the status you would set: done only when every criterion is met, "
            "in-review if someone should check it, otherwise leave it in progress and say what is left.\n"
            "4. After I agree, make one acta_task_save call with the status, the ticked plan and done_criteria, "
            "and the summary as comment, then close your work log with acta_session action=finish "
            "summary=<the same summary>. If work is left over, offer to file it as a linked task."
        )
    if name == "plan-from-spec":
        project = _text(arguments, "project")
        spec = _text(arguments, "spec")
        source = f"The spec:\n\n{spec}\n\n" if spec else "Ask me for the spec if it is not already in our chat.\n\n"
        return (
            f"Plan work in Acta project {project} from a spec. {source}"
            f"1. Call acta_context workspace=<{project}'s workspace> for people, labels and milestones, and "
            f'acta_get ref="{project}" for its definition_of_done.\n'
            "2. Break the spec into one epic (its description is the goal, its done_criteria the outcomes the "
            "spec asks for) and tasks a person or an agent can finish in one sitting. Each task gets a title, a "
            "short description, done_criteria (checkable statements), a plan when the steps are clear, size and "
            "priority. Do not forget tests, migrations, docs and rollout when the spec implies them.\n"
            "3. Run acta_search similar_to for each title and leave out or link what already exists.\n"
            "4. File it as one proposal: acta_proposal action=create, the epic as item 0 (kind=epic) and every "
            'task with epic="$0". Ask who owns what if I have not said; leave assignee out rather than guess.\n'
            "5. Show me the proposal as a table (title, size, priority, owner, criteria count, existing match). "
            "Apply it with acta_proposal action=apply only after I approve, or only the items I pick, then give "
            "me the keys."
        )
    if name == "triage":
        project = _text(arguments, "project")
        return (
            f"Triage open work in Acta project {project}.\n"
            f'1. Call acta_project_health project="{project}" and acta_search project="{project}" '
            "status=[planned, ready, to-do] limit=100.\n"
            "2. List the tasks missing an assignee, size, priority or done criteria, and anything that looks "
            "like a duplicate or is stale.\n"
            "3. File the missing values as one acta_proposal action=create (one item per task). Do not guess "
            "owners: leave a question where you cannot tell.\n"
            "4. Show me the proposal as a table; apply it, or the items I pick, only after I confirm."
        )
    if name == "pulse":
        scope = _text(arguments, "scope")
        period = _text(arguments, "period") or "week"
        data = insights.pulse(user, {**_scope_args(user, scope), "period": period})
        return (
            f"Here is Acta's pulse for {scope} over the last {period}:\n\n{_json(data)}\n\n"
            "Write the digest for me, in the language I write to you in, under 250 words:\n"
            "- one line on how it went overall;\n"
            "- what moved (finished and started work, by whom; keys);\n"
            "- what is stuck (stalled, blocked, overdue) and who can unstick it;\n"
            "- milestones at risk, with the forecast date against the target;\n"
            "- what agents did, separately from people, and anything undone;\n"
            "- what waits on people: open questions and proposals to review.\n"
            "Skip empty sections. Do not change anything in Acta. Offer to open a milestone briefing or a "
            "proposal if one needs attention."
        )
    if name == "milestone":
        milestone_id = _milestone_id(user, _text(arguments, "milestone"))
        data = briefs.milestone_brief(user, milestone_id)
        return (
            f"Brief me on this Acta milestone:\n\n{_json(data)}\n\n"
            "1. In a few lines: what is left (count and points), what blocks it, the forecast (p50 and p85 "
            "against the target date, from the real pace) and how risky it is. Name the warning if there is one.\n"
            "2. If it is likely to slip, propose a scope trade-off: which open tasks to move out (low priority, "
            "big, unstarted, not blocking others) so the rest can make the date, and what that buys. File it as "
            "one acta_proposal action=create (milestone=null, or the next milestone's id, per task) and show me "
            "the table. Apply nothing without my approval.\n"
            "3. Otherwise say what to watch, and stop."
        )
    if name == "release-notes":
        milestone_id = _milestone_id(user, _text(arguments, "milestone"))
        data = briefs.release_notes(user, milestone_id)
        return (
            f"Draft release notes for this Acta milestone:\n\n{_json(data)}\n\n"
            "Write them in Keep a Changelog style (Added, Changed, Fixed), one bullet per user-visible change, "
            "grouping tasks of one epic into one bullet where that reads better. Use the agents' summaries and "
            "descriptions for what changed, in plain words for the people who use the product; leave internal "
            "chores out. Do not put task keys in the notes. Mention still_open_important if it is not zero. Show "
            "me the draft; do not post it anywhere."
        )
    if name == "epic-review":
        epic = _text(arguments, "epic")
        data = briefs.epic_review(user, epic)
        return (
            f"Review this Acta epic against its goal:\n\n{_json(data)}\n\n"
            "1. Progress by meaning, not by count: for each goal or done criterion of the epic, say whether it "
            "already works (from finished tasks, their done criteria and the agents' summaries), is under way, "
            "or has no task at all.\n"
            "2. Gaps: what the goal needs that no task covers. Read gap_signals (tests, migration, docs, deploy) "
            "and without_done_criteria, and think about what else this kind of work usually needs.\n"
            "3. Propose the missing tasks (with done criteria) and the criteria the listed tasks lack as one "
            f"acta_proposal action=create task={epic}, show me the table, and apply only what I approve."
        )
    if name == "update":
        return _update_body(user, _text(arguments, "project"))
    raise ValueError(f"Unknown prompt: {name!r}")


def get_prompt(user: User, name: str, arguments: dict[str, Any] | None) -> GetPromptResult:
    """Expand a prompt for the caller.

    Args:
        user: The authenticated caller.
        name: The prompt's name.
        arguments: The arguments the client sent.

    Returns:
        The prompt's description and its single user message.

    Raises:
        ValueError: On an unknown prompt or a missing required argument.
    """
    prompt = _PROMPTS_BY_NAME.get(name)
    if prompt is None:
        raise ValueError(f"Unknown prompt: {name!r}")
    arguments = {key: str(value) for key, value in (arguments or {}).items() if value is not None}
    missing = [arg.name for arg in prompt.arguments or [] if arg.required and not _text(arguments, arg.name)]
    if missing:
        raise ValueError(f"Prompt {name!r} needs: {', '.join(missing)}.")
    return GetPromptResult(
        description=prompt.description,
        messages=[
            PromptMessage(
                role="user",
                content=TextContent(type="text", text=_body(user, name, arguments)),
            ),
        ],
    )
