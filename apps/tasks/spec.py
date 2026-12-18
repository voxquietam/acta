"""A task as a spec: the plan to follow and the criteria for done.

A task carries two checklists besides its description (ADR 0046):

* ``plan`` — how the work should be done, step by step. Whoever picks
  the task up next, a person or an agent, follows it and ticks steps off;
  it outlives any single agent session (whose own ``plan`` is the
  session's working checklist).
* ``done_criteria`` — what must be true before the task counts as done.
  The project's ``definition_of_done`` adds the rules every task of the
  project shares.

:func:`readiness` answers "can an agent pick this up and finish it in
one sitting" without a language model: it checks what is missing, the
way Backlog.md's "one task, one context window, one PR" rule reads.
"""

from __future__ import annotations

from typing import Any

#: Most items one checklist holds. A plan longer than this is an epic.
CHECKLIST_LIMIT = 50

#: Longest checklist item, in characters.
ITEM_LIMIT = 300

#: Sizes past which a task is too big for one sitting and should be split.
SPLIT_FROM_SIZE = 13


def normalise_checklist(value, what: str = "plan") -> list[dict[str, Any]]:
    """Turn a checklist as sent into ``[{text, done}]``.

    Accepts plain strings (not done yet) and ``{text, done}`` objects; a
    ``None`` clears the list. Anything else is refused, so a malformed
    list is reported instead of being stored half-right.

    Args:
        value: The list as sent.
        what: Which checklist, for the error message.

    Returns:
        The checklist as a list of ``{"text": str, "done": bool}``.

    Raises:
        ValueError: When the value is not a list of strings or objects,
            an item is empty, or the list is too long.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"'{what}' is a list of items: strings, or {{text, done}} objects.")
    items = []
    for index, item in enumerate(value):
        if isinstance(item, str) and item.strip():
            items.append({"text": item.strip()[:ITEM_LIMIT], "done": False})
        elif isinstance(item, dict) and str(item.get("text") or "").strip():
            items.append({"text": str(item["text"]).strip()[:ITEM_LIMIT], "done": bool(item.get("done"))})
        else:
            raise ValueError(f"{what} item {index} is empty or not a string / {{text, done}} object.")
    if len(items) > CHECKLIST_LIMIT:
        raise ValueError(f"'{what}' has at most {CHECKLIST_LIMIT} items; split the work instead.")
    return items


def checklist_progress(items) -> dict[str, int]:
    """Count the ticked items of a checklist.

    Args:
        items: A normalised checklist.

    Returns:
        ``{"done": n, "total": m}``.
    """
    items = items or []
    return {"done": sum(1 for item in items if item.get("done")), "total": len(items)}


def readiness(task) -> dict[str, Any]:
    """Say whether a task is ready to hand to an agent, and what is missing.

    Ready means: a description, at least one done criterion, a size that
    fits one sitting, and nothing unfinished blocking it. A plan is
    recommended but not required — the agent may write it first.

    Args:
        task: The task, with ``project`` loaded.

    Returns:
        ``{"ready": bool, "missing": [...], "advice": [...]}``: ``missing``
        blocks readiness, ``advice`` does not.
    """
    missing: list[str] = []
    advice: list[str] = []
    if not (task.description or "").strip():
        missing.append("description: say what the work is and why")
    if not task.done_criteria:
        missing.append("done_criteria: list what must be true when it is done")
    if task.size is None:
        missing.append("size: estimate it (1, 2, 3, 5, 8 or 13)")
    elif task.size >= SPLIT_FROM_SIZE:
        missing.append(f"size {task.size}: too big for one sitting, split it into subtasks")
    if task.is_blocked:
        missing.append("blocked: finish or unlink the tasks blocking it first")
    if not task.plan:
        advice.append("plan: no steps yet; write them before starting so the next agent can follow")
    if task.assignee_id is None:
        advice.append("assignee: nobody owns it")
    return {"ready": not missing, "missing": missing, "advice": advice}


def spec_payload(task) -> dict[str, Any]:
    """Return a task's spec as an MCP payload.

    Args:
        task: The task, with ``project`` loaded.

    Returns:
        ``{plan, done_criteria, definition_of_done, progress, readiness}``.
    """
    return {
        "plan": task.plan or [],
        "done_criteria": task.done_criteria or [],
        "definition_of_done": (task.project.definition_of_done or "").strip() or None,
        "progress": {
            "plan": checklist_progress(task.plan),
            "done_criteria": checklist_progress(task.done_criteria),
        },
        "readiness": readiness(task),
    }
