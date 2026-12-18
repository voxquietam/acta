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
        description="Break a spec, brief or meeting notes into an epic and sized, owned tasks.",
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
        name="weekly-update",
        title="Weekly project update",
        description="Draft the project's status post from the last week of activity and its health numbers.",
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
            "1. Read the description, comments and links; if it is blocked by unfinished work, tell me before "
            "anything else.\n"
            "2. If it is not assigned to me or not in progress, set assignee=me and status=in-progress with "
            "acta_task_save, and say so.\n"
            "3. If we are in a code repository, find the code this touches.\n"
            "4. Propose a short plan (steps and how we will know it is done). After I agree, open your work log "
            f"with acta_session action=start task={task} plan=[...the steps...], and log progress there as you go "
            "(steps, test runs, commits) rather than in comments."
        )
    if name == "finish-task":
        task = _text(arguments, "task")
        return (
            f"I have finished working on {task}. Its current record:\n\n```json\n{_task_context(user, task)}\n```\n\n"
            "1. Summarise what was done in this session: changes, decisions, tests run, links (PR, commits).\n"
            "2. Show me the summary and the status you would set (in-review if someone should check it, done "
            "otherwise).\n"
            "3. After I agree, make one acta_task_save call with the status and the summary as comment, then "
            "close your work log with acta_session action=finish summary=<the same summary>. If work is left "
            "over, offer to file it as a linked task."
        )
    if name == "plan-from-spec":
        project = _text(arguments, "project")
        spec = _text(arguments, "spec")
        source = f"The spec:\n\n{spec}\n\n" if spec else "Ask me for the spec if it is not already in our chat.\n\n"
        return (
            f"Plan work in Acta project {project} from a spec. {source}"
            f"1. Call acta_context workspace=<{project}'s workspace> for people, labels and milestones.\n"
            "2. Break the spec into tasks a person or an agent can finish in one sitting, each with a title, a "
            "short description with acceptance criteria, size and priority. Group them under one epic if there "
            "are more than three.\n"
            "3. Run acta_search similar_to for each title and mark what already exists.\n"
            "4. Show me the plan as a table (title, size, priority, owner, existing match). Ask who owns what "
            "if I have not said.\n"
            "5. After I approve, create it with one acta_tasks_bulk action=create call (the epic first with "
            "acta_task_save kind=epic if needed) and give me the keys."
        )
    if name == "triage":
        project = _text(arguments, "project")
        return (
            f"Triage open work in Acta project {project}.\n"
            f'1. Call acta_project_health project="{project}" and acta_search project="{project}" '
            "status=[planned, ready, to-do] limit=100.\n"
            "2. List the tasks missing an assignee, size or priority, and anything that looks like a duplicate "
            "or is stale.\n"
            "3. Propose the missing values in one table. Do not guess owners: leave a question where you cannot "
            "tell.\n"
            "4. After I confirm, apply it with one acta_tasks_bulk action=update call."
        )
    if name == "weekly-update":
        project = _text(arguments, "project")
        return (
            f"Draft this week's status update for Acta project {project}.\n"
            f'1. Call acta_activity summary=true project="{project}" (last 7 days) and acta_project_health '
            f'project="{project}". Read the latest update in acta_get ref="{project}" to keep the format.\n'
            "2. Write the update: health (on_track, at_risk, off_track or completed) with one sentence of why, "
            "what shipped, what moved, risks (milestone forecasts below 50%, overdue and blocked work), and next "
            "week. Mention people by name only for credit. Use the language of the previous updates.\n"
            "3. Show me the draft. Post it with acta_project action=post_update only after I approve."
        )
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
