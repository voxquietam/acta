"""The MCP 2.0 tool catalogue: thirteen tools instead of forty-three.

Every tool listed to a client costs its schema in tokens, in every chat,
before the first question — and the team connects two Acta servers. The
old catalogue mirrored the web's buttons one tool each and weighed about
44 thousand characters. This one groups by object and outcome:

* reads — :data:`acta_context` (who am I, where can I work),
  :data:`acta_get` (one thing by key or URL), :data:`acta_search` (find
  tasks, comments, milestones, duplicates), :data:`acta_activity` (the
  log, raw or digested), :data:`acta_focus` and
  :data:`acta_project_health` (what Acta concludes from the rows);
* writes — :data:`acta_task_save` (create or change one task, its links
  and a note in one call), :data:`acta_tasks_bulk`, and one tool per
  remaining object with an ``action`` argument.

The rules an agent needs before writing (search first, fill the fields,
ask instead of guessing) live once in the server instructions
(:mod:`apps.mcp.prompts`) rather than in every description.

The handlers delegate to the per-button functions in
:mod:`apps.mcp.tools.read` and :mod:`apps.mcp.tools.write`, which keep
every validation rule they had. Those older tool names stay callable for
scripts that still use them; they are no longer listed. See
docs/decisions/0044-mcp-2.md.
"""

from __future__ import annotations

import re
from typing import Any, Callable

from django.db import transaction
from django.db.models import Q

from mcp.types import Tool, ToolAnnotations

from acta.version import get_version
from apps.accounts.models import User
from apps.mcp.tools import insights, read, write
from apps.mcp.tools._shared import resolve_task, serialize_task_summary, user_workspace_ids

_READ = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_WRITE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)
_WRITE_CAN_DELETE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=False,
)

_STATUSES = [
    "planned",
    "ready",
    "to-do",
    "in-progress",
    "in-review",
    "done",
    "cancelled",
]
_SIZES = [
    1,
    2,
    3,
    5,
    8,
    13,
]
_WORKSPACE_QUALIFIER = r"(?:([a-z0-9][a-z0-9_-]*)/)?"
_TASK_SLUG = re.compile(rf"^{_WORKSPACE_QUALIFIER}([A-Za-z][A-Za-z0-9]*)-(\d+)$")
_PROJECT_PREFIX = re.compile(rf"^{_WORKSPACE_QUALIFIER}([A-Za-z][A-Za-z0-9]{{1,9}})$")
_MILESTONE_REF = re.compile(r"^(?:milestone[:#-]?|m)(\d+)$", re.IGNORECASE)
_URL_TASK = re.compile(r"(?:/([a-z0-9][a-z0-9_-]*))?/projects/([A-Za-z0-9]+)/(\d+)/?(?:[?#].*)?$")
_URL_PROJECT = re.compile(r"(?:/([a-z0-9][a-z0-9_-]*))?/projects/([A-Za-z0-9]+)/?(?:[a-z-]+/?)?(?:[?#].*)?$")
_URL_MILESTONE = re.compile(r"/milestones/(\d+)/?")


def _only(name: str, args: dict[str, Any], allowed: set[str]) -> None:
    """Refuse arguments that do not apply to the chosen action or entity.

    The schemas of the multi-action tools list the union of every
    action's fields, so the transport-level check lets through a field
    that the chosen action would ignore. Ignoring it would answer success
    for work never done — the failure :func:`reject_unknown_arguments`
    exists to prevent.

    Args:
        name: What is being called, for the message (``acta_label/delete``).
        args: The arguments as sent.
        allowed: The arguments this action reads.

    Raises:
        ValueError: Naming the stray arguments and the accepted ones.
    """
    stray = sorted(set(args) - allowed)
    if stray:
        raise ValueError(f"{name} does not take {', '.join(stray)}. It takes: {', '.join(sorted(allowed))}.")


def _rename(args: dict[str, Any], mapping: dict[str, str]) -> dict[str, Any]:
    """Return ``args`` with keys renamed for the older handler.

    Args:
        args: Arguments in the new catalogue's names.
        mapping: New name → the name the delegate handler reads.

    Returns:
        A new dict; keys absent from ``mapping`` pass through unchanged.
    """
    return {mapping.get(key, key): value for key, value in args.items()}


def _action(args: dict[str, Any], choices: list[str], tool: str) -> str:
    """Pop and check the ``action`` argument of a multi-action tool.

    Args:
        args: The call's arguments; ``action`` is removed from it.
        choices: The actions the tool supports.
        tool: Tool name for the message.

    Returns:
        The chosen action.

    Raises:
        ValueError: When the action is missing or not one of ``choices``.
    """
    action = args.pop("action", None)
    if action not in choices:
        raise ValueError(f"{tool}: 'action' must be one of {', '.join(choices)}.")
    return action


# --------------------------------------------------------------------- reads


def context(user: User, arguments: dict[str, Any]) -> Any:
    """Return who is calling and where they can work.

    Without ``workspace``: the caller, the server version, and every
    workspace with its projects — enough to pick a project for a task.
    With ``workspace``: that one workspace, plus its members, labels,
    label groups and open milestones, which is what filling in a task
    needs.

    Args:
        user: The authenticated caller.
        arguments: ``workspace`` (slug) and ``include_archived``.

    Returns:
        ``{you, server_version, workspaces: [...]}``, plus
        ``questions_for_you`` and ``proposals_for_you`` when agents are
        waiting on the caller, and ``milestone_warnings`` when a forecast
        has slipped past a milestone's date.
    """
    from apps.agents.proposals import open_proposals_for, serialize_proposal
    from apps.agents.services import open_questions_for, serialize_decision
    from apps.milestones.services import milestone_warnings
    from apps.projects.models import Project

    args = arguments or {}
    only = args.get("workspace")
    workspaces = user.workspaces.order_by("name").distinct()
    if only:
        workspaces = workspaces.filter(slug=only)
        if not workspaces.exists():
            raise ValueError(f"Workspace {only!r} not found or not accessible to this user.")
    projects = Project.objects.filter(workspace_id__in=user_workspace_ids(user)).select_related("lead")
    if not args.get("include_archived"):
        projects = projects.filter(archived=False)
    by_workspace: dict[int, list] = {}
    for project in projects.order_by("name"):
        by_workspace.setdefault(project.workspace_id, []).append(
            {
                "prefix": project.slug_prefix,
                "name": project.name,
                # The first line only: enough to route a task to the right
                # project, which is what the list is for. acta_get has the rest.
                "about": (project.description or "").strip().split("\n", 1)[0][:200],
                "lead": project.lead.username if project.lead_id else None,
                **({"archived": True} if project.archived else {}),
            },
        )
    rows = []
    for workspace in workspaces:
        row = {
            "slug": workspace.slug,
            "name": workspace.name,
            "projects": by_workspace.get(workspace.id, []),
        }
        if only:
            row["members"] = [
                {key: member[key] for key in ("username", "display_name", "role", "is_you")}
                for member in read.workspace_members_list(user, {"workspace": workspace.slug})
                if member["is_active"]
            ]
            row["labels"] = [
                {"name": label["name"], "group": label.get("group_name")}
                for label in read.labels_list(user, {"workspace": workspace.slug})
            ]
            row["label_groups"] = [
                {"name": group["name"], "exclusive": group["is_exclusive"]}
                for group in read.label_groups_list(user, {"workspace": workspace.slug})
            ]
            row["milestones"] = [
                {key: milestone[key] for key in ("id", "name", "target_date", "state", "projects")}
                for milestone in read.milestones_list(user, {"workspace": workspace.slug})
                if milestone["state"] not in ("closed", "complete")
            ]
        rows.append(row)
    payload = {
        "you": {
            "username": user.username,
            "display_name": user.display_name,
        },
        "server_version": get_version(),
        "workspaces": rows,
    }
    # People answer agents' questions through their own AI client, never
    # in Acta, so the first call of every chat is where they surface.
    questions = [serialize_decision(decision) for decision in open_questions_for(user)[:10]]
    if questions:
        payload["questions_for_you"] = questions
    reviews = [serialize_proposal(row, detail=False) for row in open_proposals_for(user)[:10]]
    if reviews:
        payload["proposals_for_you"] = reviews
    # The early warning: a milestone whose forecast slipped past its date
    # surfaces here, at the start of the next chat, instead of as a push.
    warnings = milestone_warnings([row.id for row in workspaces])
    if warnings:
        payload["milestone_warnings"] = warnings
    return payload


def _qualified(workspace_slug: str | None, key: str) -> str:
    """Prefix a task key or project prefix with its workspace slug when one is known.

    Args:
        workspace_slug: The workspace slug from a URL or a ``ws/`` qualifier, or ``None``.
        key: A task key or project prefix.

    Returns:
        ``ws/KEY`` when the workspace is known, otherwise ``KEY``.
    """
    return f"{workspace_slug}/{key}" if workspace_slug else key


def parse_ref(ref: str) -> tuple[str, Any]:
    """Work out what a reference names: a task, a project or a milestone.

    Accepts what a person pastes: a task key (``ACTA-128``), a project
    prefix (``ACTA``), ``milestone:12``, or any Acta URL of those pages.

    Args:
        ref: The reference as given.

    Returns:
        ``("task", "ACTA-128")``, ``("project", "ACTA")`` or
        ``("milestone", 12)``.

    Raises:
        ValueError: When the reference matches none of them.
    """
    text = (ref or "").strip()
    if "://" in text or text.startswith("/"):
        path = re.sub(r"^[a-z]+://[^/]+", "", text)
        if match := _URL_TASK.search(path):
            return "task", _qualified(match.group(1), f"{match.group(2).upper()}-{match.group(3)}")
        if match := _URL_MILESTONE.search(path):
            return "milestone", int(match.group(1))
        if match := _URL_PROJECT.search(path):
            return "project", _qualified(match.group(1), match.group(2).upper())
        raise ValueError(f"Cannot tell what {ref!r} points at. Pass a task, project or milestone URL.")
    if match := _TASK_SLUG.match(text):
        return "task", _qualified(match.group(1), f"{match.group(2).upper()}-{match.group(3)}")
    if match := _MILESTONE_REF.match(text):
        return "milestone", int(match.group(1))
    if match := _PROJECT_PREFIX.match(text):
        return "project", _qualified(match.group(1), match.group(2).upper())
    raise ValueError(f"Cannot tell what {ref!r} is. Use ACTA-128, ACTA, milestone:12 or a URL.")


def get(user: User, arguments: dict[str, Any]) -> Any:
    """Read one task, project or milestone in full.

    Args:
        user: The authenticated caller.
        arguments: ``ref`` and, for a task, ``activity_limit``.

    Returns:
        The object's full payload, with ``type`` saying which it is.
    """
    args = arguments or {}
    kind, key = parse_ref(args.get("ref") or "")
    view = args.get("view")
    if view:
        return _get_view(user, kind, key, view, args)
    if kind == "task":
        _only("acta_get (task)", args, {"ref", "activity_limit"})
        payload = read.task_get(user, {"slug": key})
        limit = args.get("activity_limit", 20)
        activity = payload["activity"]
        keep = None if limit is None else max(0, int(limit))
        if keep is not None and len(activity) > keep:
            payload["activity"] = activity[-keep:] if keep else []
            payload["activity_omitted"] = len(activity) - keep
        payload.update(_task_agent_context(user, key))
        return {"type": "task", **payload}
    _only(f"acta_get ({kind})", args, {"ref"})
    if kind == "milestone":
        return {"type": "milestone", **read.milestone_get(user, {"milestone_id": key})}
    payload = read.project_get(user, {"slug_prefix": key})
    payload["updates"] = read.project_updates_list(user, {"project": key, "limit": 3})
    payload["milestones"] = [
        milestone
        for milestone in read.milestones_list(user, {"project": key})
        if milestone["state"] not in ("closed", "complete")
    ]
    return {"type": "project", **payload}


#: ``acta_get view=`` → the kind of object it reads and the brief it returns.
_GET_VIEWS = {
    "brief": "milestone",
    "release_notes": "milestone",
    "review": "task",
}


def _get_view(user: User, kind: str, key, view: str, args: dict[str, Any]) -> dict[str, Any]:
    """Return one of the briefs in :mod:`apps.mcp.tools.briefs` for ``acta_get``.

    Args:
        user: The caller.
        kind: What the reference named.
        key: The parsed reference.
        view: ``brief`` or ``release_notes`` (milestone), ``review`` (epic).
        args: All arguments, to refuse stray ones.

    Returns:
        The brief, with ``type`` and ``view``.

    Raises:
        ValueError: On an unknown view or one the object does not have.
    """
    from apps.mcp.tools import briefs

    _only("acta_get (view)", args, {"ref", "view"})
    wanted = _GET_VIEWS.get(view)
    if wanted is None:
        raise ValueError(f"'view' is one of {', '.join(_GET_VIEWS)}.")
    if wanted != kind:
        raise ValueError(f"view={view} is for a {'milestone' if wanted == 'milestone' else 'epic'}.")
    if view == "brief":
        payload = briefs.milestone_brief(user, key)
    elif view == "release_notes":
        payload = briefs.release_notes(user, key)
    else:
        payload = briefs.epic_review(user, key)
    return {"type": kind, "view": view, **payload}


def _task_agent_context(user: User, slug: str) -> dict[str, Any]:
    """Return the task's spec, its epic's context, and what agents did on it.

    An agent picking a task up reads the plan and the done criteria it
    must follow, what the epic is for and what its siblings did, and what
    earlier sessions tried and which commits they logged, instead of
    starting from zero.

    Args:
        user: The caller.
        slug: The task key.

    Returns:
        ``{spec, epic_context?, agent_sessions?, code?, proposals?}``: the
        task's plan and done criteria with its readiness, what its epic
        says, and what agents did and proposed on it.
    """
    from apps.mcp.tools.briefs import epic_context
    from apps.tasks.spec import spec_payload

    task = resolve_task(user, slug)
    extra: dict[str, Any] = {"spec": spec_payload(task)}
    context = epic_context(task)
    if context is not None:
        extra["epic_context"] = context
    sessions = [
        {
            "session": session.id,
            "status": session.status,
            "title": session.title or None,
            "by": session.user.username,
            "client": session.client or None,
            "started_at": session.started_at.isoformat(),
            "summary": (session.summary or "")[:500] or None,
            **({"undone": True} if session.reverted_at else {}),
        }
        for session in task.agent_sessions.select_related("user").order_by("-started_at")[:5]
    ]
    if sessions:
        extra["agent_sessions"] = sessions
    from apps.agents.services import code_entries_for

    code = [
        {
            "kind": entry.kind,
            "text": entry.text,
            **({"url": entry.url} if entry.url else {}),
            "session": entry.session_id,
            "at": entry.created_at.isoformat(),
        }
        for entry in code_entries_for(task)
    ]
    if code:
        extra["code"] = code
    return extra


_SEARCH_FIELDS = {
    "tasks": {
        "entity",
        "workspace",
        "project",
        "q",
        "status",
        "priority",
        "assignee",
        "kind",
        "epic",
        "milestone",
        "label",
        "updated_since",
        "include_archived",
        "limit",
    },
    "similar": {
        "entity",
        "similar_to",
        "workspace",
        "project",
        "limit",
    },
    "comments": {
        "entity",
        "workspace",
        "project",
        "task",
        "author",
        "q",
        "since",
        "until",
        "limit",
    },
    "milestones": {
        "entity",
        "workspace",
        "project",
        "state",
    },
}


def search(user: User, arguments: dict[str, Any]) -> Any:
    """Find tasks, comments or milestones, or the tasks a text duplicates.

    Args:
        user: The authenticated caller.
        arguments: ``entity`` (default ``tasks``), ``similar_to`` for the
            duplicate check, and the filters that entity takes.

    Returns:
        A list of rows, or ``{matches, note?}`` for ``similar_to``.
    """
    args = dict(arguments or {})
    entity = args.get("entity") or "tasks"
    if args.get("similar_to"):
        _only("acta_search (similar_to)", args, _SEARCH_FIELDS["similar"])
        text = args["similar_to"].strip()
        if match := _TASK_SLUG.match(text):
            query = {"slug": _qualified(match.group(1), f"{match.group(2).upper()}-{match.group(3)}")}
        else:
            query = {"text": text}
        for key in ("workspace", "project", "limit"):
            if key in args:
                query[key] = args[key]
        return read.tasks_find_similar(user, query)
    if entity not in ("tasks", "comments", "milestones"):
        raise ValueError("'entity' must be one of tasks, comments, milestones.")
    _only(f"acta_search ({entity})", args, _SEARCH_FIELDS[entity])
    args.pop("entity", None)
    if entity == "comments":
        return read.comments_list(user, args)
    if entity == "milestones":
        return read.milestones_list(user, args)
    return read.tasks_list(user, _rename(args, {"milestone": "milestone_id"}))


def activity(user: User, arguments: dict[str, Any]) -> Any:
    """Read the activity log, as events, as a digest, or as the pulse.

    Args:
        user: The authenticated caller.
        arguments: Filters, plus ``summary`` for the digest or ``pulse``
            (with ``period``) for the team digest.

    Returns:
        The event list, the digest from :func:`insights.activity_digest`,
        or the pulse from :func:`insights.pulse`.
    """
    args = dict(arguments or {})
    if args.pop("pulse", False):
        _only("acta_activity (pulse)", args, {"workspace", "project", "period"})
        return insights.pulse(user, args)
    if args.pop("summary", False):
        _only(
            "acta_activity (summary)",
            args,
            {"workspace", "project", "actor", "via", "since", "until"},
        )
        return insights.activity_digest(user, args)
    return read.activity_list(user, args)


# -------------------------------------------------------------------- writes

#: New argument name → the name :func:`write.task_create` /
#: :func:`write.task_update` read. Short names keep the schema small and
#: match the filters of ``acta_search``.
_TASK_RENAMES = {
    "assignee": "assignee_username",
    "parent": "parent_slug",
    "epic": "epic_slug",
    "labels": "label_names",
    "milestone": "milestone_id",
}
_TASK_CREATE_FIELDS = {
    "project",
    "title",
    "description",
    "status",
    "priority",
    "size",
    "size_from_user",
    "start_date",
    "end_date",
    "due_date",
    "assignee",
    "parent",
    "epic",
    "milestone",
    "kind",
    "labels",
    "plan",
    "done_criteria",
}
_TASK_UPDATE_FIELDS = {
    "title",
    "description",
    "status",
    "priority",
    "size",
    "size_from_user",
    "start_date",
    "end_date",
    "due_date",
    "assignee",
    "labels",
    "project",
    "cycle",
    "parent",
    "epic",
    "plan",
    "done_criteria",
}
_TASK_EXTRAS = {
    "link",
    "unlink",
    "comment",
}


def _apply_links(user: User, slug: str, links, handler) -> None:
    """Add or remove each link in ``links`` from the task ``slug``.

    Args:
        user: The caller.
        slug: The task the links hang off.
        links: ``[{kind, slug}, ...]`` as sent.
        handler: :func:`write.task_link` or :func:`write.task_unlink`.

    Raises:
        ValueError: On a malformed entry, or whatever the handler refuses.
    """
    for entry in links or []:
        if not isinstance(entry, dict) or not entry.get("slug") or not entry.get("kind"):
            raise ValueError("Each link is {kind: blocks|blocked_by|related, slug: OTHER-12}.")
        handler(user, {"slug": slug, "target_slug": entry["slug"], "kind": entry["kind"]})


def _set_archived(user: User, slug: str, archived: bool) -> None:
    """Archive or restore one task, logging the change.

    Args:
        user: The caller.
        slug: The task.
        archived: ``True`` to archive, ``False`` to restore.
    """
    from django.utils import timezone

    from apps.tasks.events import emit_task_diff_events, snapshot_task

    if archived:
        write.task_archive(user, {"slug": slug})
        return
    task = resolve_task(user, slug)
    if task.archived_at is None:
        return
    old_state = snapshot_task(task)
    task.archived_at = None
    task.updated_at = timezone.now()
    task.save(update_fields=["archived_at", "updated_at"])
    emit_task_diff_events(old_state=old_state, task=task, actor=user)


def task_save(user: User, arguments: dict[str, Any]) -> Any:
    """Create a task (no ``slug``) or change one (with ``slug``).

    One call carries what used to take four: the fields, the milestone,
    links to other tasks, and a comment explaining the change. The whole
    call is one transaction — a link that is refused rolls back the
    field changes that came with it.

    ``kind`` on an existing task converts it between task and epic. That
    conversion moves subtasks and drops fields, so it stands alone and,
    without ``confirm``, only reports what it would do.

    Args:
        user: The authenticated caller.
        arguments: The task's fields in the new catalogue's names.

    Returns:
        The task summary, plus ``comment_id`` when a comment was posted,
        or ``{would: ...}`` for an unconfirmed conversion.
    """
    args = dict(arguments or {})
    slug = args.pop("slug", None)
    extras = {key: args.pop(key) for key in list(args) if key in _TASK_EXTRAS}

    if slug is None:
        _only("acta_task_save (create)", args, _TASK_CREATE_FIELDS | {"cycle"})
        with transaction.atomic():
            cycle = args.pop("cycle", None)
            summary = write.task_create(user, _rename(args, _TASK_RENAMES))
            slug = summary["slug"]
            if cycle is not None:
                write.task_update(user, {"slug": slug, "cycle": cycle})
            return _finish(user, slug, extras)

    if "kind" in args:
        _only("acta_task_save (kind change)", args, {"kind", "confirm"})
        if extras:
            raise ValueError("Change 'kind' on its own; send links and comments in a separate call.")
        task = resolve_task(user, slug)
        if args["kind"] == task.kind:
            return serialize_task_summary(task)
        handler = write.task_turn_into_epic if args["kind"] == "epic" else write.task_turn_into_task
        return handler(user, {"slug": slug, "confirm": bool(args.get("confirm"))})

    _only("acta_task_save (update)", args, _TASK_UPDATE_FIELDS | {"milestone", "archived"})
    for key in ("plan", "done_criteria"):
        if key in args and args[key] is None:
            args[key] = []
    with transaction.atomic():
        fields = {key: value for key, value in args.items() if key not in ("milestone", "archived")}
        if fields:
            slug = write.task_update(user, {"slug": slug, **_rename(fields, _TASK_RENAMES)})["slug"]
        if "milestone" in args:
            write.tasks_set_milestone(user, {"tasks": [slug], "milestone_id": args["milestone"]})
        if "archived" in args:
            _set_archived(user, slug, bool(args["archived"]))
        if not fields and "milestone" not in args and "archived" not in args and not extras:
            raise ValueError("Nothing to change. Pass at least one field, a link or a comment.")
        return _finish(user, slug, extras)


def _finish(user: User, slug: str, extras: dict[str, Any]) -> dict[str, Any]:
    """Apply links and the comment, then return the fresh summary.

    Args:
        user: The caller.
        slug: The task, under its current key.
        extras: ``link``, ``unlink`` and ``comment`` as sent.

    Returns:
        The task summary, with ``comment_id`` when one was posted.
    """
    _apply_links(user, slug, extras.get("link"), write.task_link)
    _apply_links(user, slug, extras.get("unlink"), write.task_unlink)
    comment_id = None
    if extras.get("comment"):
        comment_id = write.comment_create(user, {"task": slug, "body": extras["comment"]})["id"]
    summary = serialize_task_summary(resolve_task(user, slug))
    if comment_id is not None:
        summary["comment_id"] = comment_id
    return summary


def tasks_bulk(user: User, arguments: dict[str, Any]) -> Any:
    """Apply one action to many tasks, all or nothing.

    Args:
        user: The authenticated caller.
        arguments: ``action`` and either ``items`` (create, update) or
            ``slugs`` (archive, delete, set_milestone).

    Returns:
        ``{count, <action result list>}``, or a dry run for an unconfirmed
        delete.
    """
    args = dict(arguments or {})
    action = _action(args, ["create", "update", "archive", "delete", "set_milestone"], "acta_tasks_bulk")
    if action in ("create", "update"):
        _only(f"acta_tasks_bulk/{action}", args, {"items"})
        items = args.get("items") or []
        if not isinstance(items, list) or not items:
            raise ValueError("'items' must be a non-empty list of task specs.")
        results = []
        with transaction.atomic():
            for index, item in enumerate(items):
                if not isinstance(item, dict):
                    raise ValueError(f"Item {index} is not an object.")
                if action == "create" and "slug" in item:
                    raise ValueError(f"Item {index} has a slug; use action=update to change existing tasks.")
                if action == "update" and not item.get("slug"):
                    raise ValueError(f"Item {index} has no slug; action=update needs one per item.")
                try:
                    results.append(task_save(user, item))
                except Exception as exc:
                    raise ValueError(f"Bulk {action} failed at item {index}: {exc}") from exc
        return {"count": len(results), ("created" if action == "create" else "updated"): results}

    slugs = args.get("slugs") or []
    if not isinstance(slugs, list) or not slugs:
        raise ValueError("'slugs' must be a non-empty list of task keys.")
    if action == "archive":
        _only("acta_tasks_bulk/archive", args, {"slugs"})
        return write.tasks_bulk_archive(user, {"slugs": slugs})
    if action == "set_milestone":
        _only("acta_tasks_bulk/set_milestone", args, {"slugs", "milestone"})
        if "milestone" not in args:
            raise ValueError("Pass 'milestone' (an id, or null to take the tasks out of their milestone).")
        return write.tasks_set_milestone(user, {"tasks": slugs, "milestone_id": args["milestone"]})
    _only("acta_tasks_bulk/delete", args, {"slugs", "confirm"})
    if not args.get("confirm"):
        tasks = [resolve_task(user, slug) for slug in slugs]
        return {
            "would_delete": [
                {
                    "slug": task.slug,
                    "title": task.title,
                    "status": task.status,
                }
                for task in tasks
            ],
            "note": "Nothing deleted. Deleting is permanent; archive unless the person asked to delete. "
            "Call again with confirm=true to delete.",
        }
    return write.tasks_bulk_delete(user, {"slugs": slugs})


def comment(user: User, arguments: dict[str, Any]) -> Any:
    """Post, edit or delete a task comment.

    Args:
        user: The authenticated caller.
        arguments: ``action`` plus ``task``/``body`` or ``id``/``body``.

    Returns:
        What the delegate handler returns.
    """
    args = dict(arguments or {})
    action = _action(args, ["create", "update", "delete"], "acta_comment")
    if action == "create":
        _only("acta_comment/create", args, {"task", "body"})
        return write.comment_create(user, args)
    if action == "update":
        _only("acta_comment/update", args, {"id", "body"})
        return write.comment_update(user, args)
    _only("acta_comment/delete", args, {"id"})
    return write.comment_delete(user, args)


_MILESTONE_ACTIONS: dict[str, tuple[set[str], Callable]] = {
    "create": (
        {"name", "target_date", "projects", "goal", "description", "owner"},
        write.milestone_create,
    ),
    "update": (
        {"id", "name", "target_date", "projects", "goal", "description", "owner"},
        write.milestone_update,
    ),
    "close": (
        {"id", "move_open_to", "detach_open"},
        write.milestone_close,
    ),
    "reopen": (
        {"id"},
        write.milestone_reopen,
    ),
    "delete": (
        {"id", "confirm"},
        write.milestone_delete,
    ),
}


def milestone(user: User, arguments: dict[str, Any]) -> Any:
    """Create, edit, close, reopen or delete a milestone.

    Args:
        user: The authenticated caller.
        arguments: ``action`` plus the fields that action takes.

    Returns:
        The milestone payload, or the delete result.
    """
    args = dict(arguments or {})
    action = _action(args, list(_MILESTONE_ACTIONS), "acta_milestone")
    allowed, handler = _MILESTONE_ACTIONS[action]
    _only(f"acta_milestone/{action}", args, allowed)
    return handler(user, _rename(args, {"id": "milestone_id", "owner": "owner_username"}))


def project(user: User, arguments: dict[str, Any]) -> Any:
    """Create or edit a project, or post a status update on it.

    Args:
        user: The authenticated caller.
        arguments: ``action`` plus the fields that action takes.

    Returns:
        The project payload, or the posted update.
    """
    args = dict(arguments or {})
    action = _action(args, ["create", "update", "post_update"], "acta_project")
    people = {"lead": "lead_username", "members": "member_usernames"}
    if action == "create":
        _only(
            "acta_project/create",
            args,
            {"workspace", "name", "prefix", "description", "icon", "icon_color", "lead", "members"},
        )
        return write.project_create(user, _rename(args, {**people, "prefix": "slug_prefix"}))
    if action == "update":
        _only(
            "acta_project/update",
            args,
            {
                "project",
                "name",
                "description",
                "definition_of_done",
                "icon",
                "icon_color",
                "lead",
                "archived",
                "notify_members_only",
            },
        )
        return write.project_update(user, _rename(args, {**people, "project": "slug_prefix"}))
    _only("acta_project/post_update", args, {"project", "health", "body"})
    return write.project_post_update(user, args)


_LABEL_ACTIONS: dict[str, tuple[set[str], Callable]] = {
    "create": (
        {"workspace", "name", "color", "group"},
        write.label_create,
    ),
    "update": (
        {"id", "name", "color", "group"},
        write.label_update,
    ),
    "delete": (
        {"id"},
        write.label_delete,
    ),
    "create_group": (
        {"workspace", "name", "description", "exclusive"},
        write.label_group_create,
    ),
}


def label(user: User, arguments: dict[str, Any]) -> Any:
    """Create, edit or delete a label, or create a label group.

    Args:
        user: The authenticated caller.
        arguments: ``action`` plus the fields that action takes.

    Returns:
        What the delegate handler returns.
    """
    args = dict(arguments or {})
    action = _action(args, list(_LABEL_ACTIONS), "acta_label")
    allowed, handler = _LABEL_ACTIONS[action]
    _only(f"acta_label/{action}", args, allowed)
    return handler(user, _rename(args, {"exclusive": "is_exclusive"}))


_SESSION_ACTIONS = {
    "start": {"task", "title", "plan"},
    "log": {"session", "text", "kind", "url", "ok", "plan"},
    "finish": {"session", "status", "summary"},
    "ask": {"session", "question", "options", "to", "task"},
    "check": {"session"},
    "answer": {"decision", "answer"},
    "withdraw": {"decision"},
}


def agent_session(user: User, arguments: dict[str, Any]) -> Any:
    """Write to the caller's agent session: start, log, finish, ask, check, answer, withdraw.

    Every change an agent makes already lands in a session the transport
    opens for it (:mod:`apps.agents.services`); this tool lets the agent
    say what the work is, keep a plan and a log, ask a person something
    and read the answer. See docs/decisions/0045-agent-sessions.md.

    Args:
        user: The authenticated caller.
        arguments: ``action`` plus the fields that action takes.

    Returns:
        The session payload, or the question for ``ask`` / ``answer``.
    """
    from apps.agents import services
    from apps.agents.models import AgentDecision, AgentSession, AgentSessionEntry
    from apps.mcp.tools._shared import resolve_user_reference

    args = dict(arguments or {})
    action = _action(args, list(_SESSION_ACTIONS), "acta_session")
    _only(f"acta_session/{action}", args, _SESSION_ACTIONS[action])
    scope = services.current_scope() or services.AgentScope(user=user, token=None)

    if action in ("answer", "withdraw"):
        try:
            decision = AgentDecision.objects.select_related("task__project", "addressed_to").get(
                pk=int(args.get("decision")),
                workspace_id__in=user_workspace_ids(user),
            )
        except (AgentDecision.DoesNotExist, TypeError, ValueError):
            raise ValueError(f"Question {args.get('decision')!r} not found.")
        try:
            if action == "withdraw":
                services.withdraw_decision(decision, user=user)
            else:
                services.answer_decision(decision, user=user, answer=args.get("answer") or "")
        except PermissionError as exc:
            raise ValueError(str(exc)) from exc
        return services.serialize_decision(decision)

    task = resolve_task(user, args["task"]) if args.get("task") else None
    if action == "start":
        session = services.start_session(scope, task=task, title=args.get("title") or "", plan=args.get("plan"))
        return services.serialize_session(session)

    session = services.session_for(scope, args.get("session"), create=action != "check")
    if session is None:
        return {"session": None, "note": "No session is running on this connection yet; start one or make a change."}
    if action == "log":
        services.log_entry(
            session,
            kind=args.get("kind") or AgentSessionEntry.KIND_NOTE,
            text=args.get("text") or "",
            url=args.get("url") or "",
            ok=args.get("ok"),
            plan=args.get("plan"),
        )
    elif action == "finish":
        services.finish_session(
            session,
            status=args.get("status") or AgentSession.STATUS_DONE,
            summary=args.get("summary") or "",
        )
    elif action == "ask":
        to = resolve_user_reference(user, args["to"]) if args.get("to") else None
        decision = services.ask(
            session,
            question=args.get("question") or "",
            options=args.get("options"),
            to=to,
            task=task,
        )
        return {
            **services.serialize_decision(decision),
            "note": "Recorded. The person sees it the next time their own AI client opens Acta "
            "(acta_context), and their assistant records the answer. Carry on with what does not depend "
            "on it, or end your turn; read the answer with action=check.",
        }
    session.refresh_from_db()
    return services.serialize_session(session, detail=action == "check")


_PROPOSAL_ACTIONS = {
    "create": {"title", "items", "summary", "to", "task"},
    "list": {"status", "workspace"},
    "get": {"id"},
    "apply": {"id", "items", "force", "note"},
    "reject": {"id", "note"},
    "withdraw": {"id", "note"},
}


def proposal(user: User, arguments: dict[str, Any]) -> Any:
    """Propose a batch of task changes, or review, apply or reject one.

    See :mod:`apps.agents.proposals` and docs/decisions/0046-mcp-phase-3.md.

    Args:
        user: The authenticated caller.
        arguments: ``action`` plus the fields that action takes.

    Returns:
        The proposal with its diff, a list of proposals, or the apply result.
    """
    from apps.agents import proposals as service
    from apps.agents import services
    from apps.agents.models import AgentProposal
    from apps.mcp.tools._shared import resolve_user_reference

    args = dict(arguments or {})
    action = _action(args, list(_PROPOSAL_ACTIONS), "acta_proposal")
    _only(f"acta_proposal/{action}", args, _PROPOSAL_ACTIONS[action])
    if action == "create":
        scope = services.current_scope() or services.AgentScope(user=user, token=None)
        created = service.create_proposal(
            scope,
            title=args.get("title") or "",
            items=args.get("items"),
            summary=args.get("summary") or "",
            to=resolve_user_reference(user, args["to"]) if args.get("to") else None,
            task=resolve_task(user, args["task"]) if args.get("task") else None,
        )
        return {
            **service.serialize_proposal(created),
            "note": "Nothing changed yet. Show the person this diff; apply only after they approve it "
            "(acta_proposal action=apply id=..., items=[...] for part of it). If someone else reviews it, "
            "they see it in their own AI client.",
        }
    workspaces = user_workspace_ids(user)
    if action == "list":
        rows = AgentProposal.objects.filter(workspace_id__in=workspaces).select_related(
            "proposed_by",
            "addressed_to",
            "task__project",
            "decided_by",
        )
        rows = rows.filter(Q(addressed_to=user) | Q(proposed_by=user))
        if args.get("workspace"):
            rows = rows.filter(workspace__slug=args["workspace"])
        rows = rows.filter(status=args.get("status") or AgentProposal.STATUS_OPEN)
        return [service.serialize_proposal(row, detail=False) for row in rows.order_by("-created_at")[:50]]
    try:
        found = AgentProposal.objects.select_related(
            "proposed_by",
            "addressed_to",
            "task__project",
            "decided_by",
        ).get(pk=int(args.get("id")), workspace_id__in=workspaces)
    except (AgentProposal.DoesNotExist, TypeError, ValueError):
        raise ValueError(f"Proposal {args.get('id')!r} not found.")
    if action == "get":
        return service.serialize_proposal(found)
    try:
        if action == "apply":
            result = service.apply_proposal(
                found,
                user=user,
                indexes=args.get("items"),
                force=bool(args.get("force")),
                note=args.get("note") or "",
            )
            return {**result, "proposal": service.serialize_proposal(found, detail=False)}
        service.reject_proposal(found, user=user, note=args.get("note") or "", withdraw=action == "withdraw")
    except PermissionError as exc:
        raise ValueError(str(exc)) from exc
    return service.serialize_proposal(found, detail=False)


# ------------------------------------------------------------------- schemas

_STR = {"type": "string"}
_INT = {"type": "integer"}
_BOOL = {"type": "boolean"}
_STR_LIST = {"type": "array", "items": _STR}
_CHECKLIST = {
    "type": ["array", "null"],
    "items": {"type": ["string", "object"]},
}
_LINKS = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["blocks", "blocked_by", "related"]},
            "slug": _STR,
        },
        "required": ["kind", "slug"],
    },
}


def _obj(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    """Build a closed object schema.

    Args:
        properties: Property name → schema.
        required: Names that must be present.

    Returns:
        A JSON Schema object with ``additionalProperties: false``.
    """
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = required
    return schema


TOOLS: list[Tool] = [
    Tool(
        name="acta_context",
        title="Who am I, where can I work",
        description=(
            "The caller, server version and every workspace with its projects (prefix, name, one-line about, "
            "lead). Pass workspace for its members (is_you marks the caller), labels, label groups and open "
            "milestones. Call first in a session, and to pick a project for new work. questions_for_you, "
            "proposals_for_you and milestone_warnings are waiting on the caller: show them to the person."
        ),
        inputSchema=_obj({"workspace": _STR, "include_archived": _BOOL}),
        annotations=_READ,
    ),
    Tool(
        name="acta_get",
        title="Read one task, project or milestone",
        description=(
            "Full record of one object. ref: task key (ACTA-128), project prefix (ACTA), milestone:12, or any "
            "Acta URL. A task comes with description, spec (plan, done_criteria, readiness for an agent), "
            "subtasks, links, comments, its epic's context, agent sessions and the last activity_limit events "
            "(default 20). A project comes with members, counts, latest updates and open milestones; a "
            "milestone with its breakdown and at-risk tasks. view: brief or release_notes (milestone), review "
            "(epic: progress against its goal, gap signals)."
        ),
        inputSchema=_obj(
            {
                "ref": _STR,
                "activity_limit": _INT,
                "view": {"type": "string", "enum": list(_GET_VIEWS)},
            },
            ["ref"],
        ),
        annotations=_READ,
    ),
    Tool(
        name="acta_search",
        title="Find tasks, comments, milestones or duplicates",
        description=(
            "entity=tasks (default; epics left out unless kind=epic|all, cancelled unless named in status), "
            "comments, or milestones. similar_to=<text or task key> instead runs the duplicate check by "
            "meaning and by words: call it before creating tasks. An empty match list with a note means the "
            "check could not run, not that there are no duplicates. Filters apply to the entities that have "
            "them; assignee/actor/author take a username or me."
        ),
        inputSchema=_obj(
            {
                "entity": {"type": "string", "enum": ["tasks", "comments", "milestones"]},
                "similar_to": _STR,
                "workspace": _STR,
                "project": {"type": "string", "description": "Project prefix"},
                "q": {"type": "string", "description": "Substring in title/description (tasks) or body (comments)"},
                "status": {"oneOf": [{"type": "string", "enum": _STATUSES}, {"type": "array", "items": _STR}]},
                "priority": {"oneOf": [_INT, {"type": "array", "items": _INT}]},
                "assignee": {"type": "string", "description": "Username, me, or unassigned"},
                "kind": {"type": "string", "enum": ["task", "epic", "all"]},
                "epic": {"type": "string", "description": "Epic key; its tasks"},
                "milestone": _INT,
                "label": _STR,
                "updated_since": _STR,
                "task": {"type": "string", "description": "Task key (comments)"},
                "author": _STR,
                "state": {"type": "string", "enum": ["open", "today", "overdue", "complete", "closed"]},
                "since": _STR,
                "until": _STR,
                "include_archived": _BOOL,
                "limit": _INT,
            },
        ),
        annotations=_READ,
    ),
    Tool(
        name="acta_activity",
        title="What happened",
        description=(
            "The audit log, newest first. summary=true returns a digest instead: counts by type, person and "
            "via, and the tasks created, completed, moved and discussed (since defaults to 7 days ago). "
            "pulse=true (project or workspace, period day|week): what moved, what is stuck, milestones at risk, "
            "what agents did, what waits on people. via=mcp narrows to AI agents. Times are ISO 8601."
        ),
        inputSchema=_obj(
            {
                "summary": _BOOL,
                "pulse": _BOOL,
                "period": {"type": "string", "enum": ["day", "week"]},
                "workspace": _STR,
                "project": _STR,
                "task": _STR,
                "actor": {"type": "string", "description": "Username or me"},
                "via": {"type": "string", "enum": ["web", "mcp"]},
                "event_type": {"oneOf": [_STR, _STR_LIST]},
                "target_type": _STR,
                "since": _STR,
                "until": _STR,
                "limit": _INT,
            },
        ),
        annotations=_READ,
    ),
    Tool(
        name="acta_focus",
        title="What to do next",
        description=(
            "Someone's open work ranked the way My Work ranks it, with the reasons (overdue, blocking a "
            "colleague, due soon, urgent, past its milestone, stalled), then what is free to pick up next, "
            "milestones their work endangers and housekeeping counts. username defaults to me."
        ),
        inputSchema=_obj({"workspace": _STR, "username": _STR}),
        annotations=_READ,
    ),
    Tool(
        name="acta_project_health",
        title="How a project is doing",
        description=(
            "For a project (or a whole workspace): open work by status with overdue/unassigned/unsized counts, "
            "cycle and lead time, weekly throughput, hours spent per status and WIP, reopen rate, the latest "
            "status post, and a Monte Carlo forecast (chance, p50, p85 dates) for each open milestone."
        ),
        inputSchema=_obj({"project": _STR, "workspace": _STR, "weeks": _INT}),
        annotations=_READ,
    ),
    Tool(
        name="acta_task_save",
        title="Create or change a task",
        description=(
            "Without slug: create (project and title required). With slug: change only the fields sent; null "
            "clears. Also adds/removes links and posts a comment in the same transaction. project on an "
            "existing task moves it (new key). archived=true archives (prefer to deleting). kind changes task "
            "<-> epic; sent alone, it is a dry run until confirm=true. plan and done_criteria make the task a "
            "spec the next agent follows: tick items by sending the list back with done=true. Returns the summary."
        ),
        inputSchema=_obj(
            {
                "slug": {"type": "string", "description": "Existing task key; omit to create"},
                "project": {"type": "string", "description": "Prefix; on create, where; on update, move to"},
                "title": _STR,
                "description": {"type": "string", "description": "Markdown"},
                "plan": {**_CHECKLIST, "description": "Steps to follow; strings or {text, done}; replaces the list"},
                "done_criteria": {**_CHECKLIST, "description": "What must be true when done; same shape"},
                "status": {"type": "string", "enum": _STATUSES},
                "priority": {"type": "integer", "description": "0 none, 1 urgent, 2 high, 3 medium, 4 low"},
                "size": {"type": ["integer", "null"], "enum": [*_SIZES, None]},
                "size_from_user": {"type": "boolean", "description": "True only if the person gave the size"},
                "assignee": {"type": ["string", "null"], "description": "Username or me"},
                "due_date": {"type": ["string", "null"], "description": "ISO date"},
                "start_date": {"type": ["string", "null"]},
                "end_date": {"type": ["string", "null"]},
                "labels": {"type": "array", "items": _STR, "description": "Replaces the set; new names created"},
                "parent": {"type": ["string", "null"], "description": "Parent task key (subtask, depth 1)"},
                "epic": {"type": ["string", "null"], "description": "Epic key, any project of the workspace"},
                "milestone": {"type": ["integer", "null"]},
                "cycle": {"type": ["integer", "string", "null"], "description": "Number, current, or null"},
                "kind": {"type": "string", "enum": ["task", "epic"]},
                "confirm": _BOOL,
                "archived": _BOOL,
                "link": _LINKS,
                "unlink": _LINKS,
                "comment": {"type": "string", "description": "Markdown note posted on the task"},
            },
        ),
        annotations=_WRITE,
    ),
    Tool(
        name="acta_tasks_bulk",
        title="Change many tasks at once",
        description=(
            "All or nothing. create/update: items are acta_task_save argument objects (update items need slug). "
            "archive, delete, set_milestone: slugs (+ milestone id or null). delete is permanent and a dry run "
            "until confirm=true."
        ),
        inputSchema=_obj(
            {
                "action": {"type": "string", "enum": ["create", "update", "archive", "delete", "set_milestone"]},
                "items": {"type": "array", "items": {"type": "object"}},
                "slugs": _STR_LIST,
                "milestone": {"type": ["integer", "null"]},
                "confirm": _BOOL,
            },
            ["action"],
        ),
        annotations=_WRITE_CAN_DELETE,
    ),
    Tool(
        name="acta_comment",
        title="Comment on a task",
        description=(
            "create: task + body (Markdown). update: id + body. delete: id. Editing and deleting is for the "
            "author or a workspace admin."
        ),
        inputSchema=_obj(
            {
                "action": {"type": "string", "enum": ["create", "update", "delete"]},
                "task": _STR,
                "id": _INT,
                "body": _STR,
            },
            ["action"],
        ),
        annotations=_WRITE_CAN_DELETE,
    ),
    Tool(
        name="acta_milestone",
        title="Manage a milestone",
        description=(
            "A milestone is a target date for one or more projects of a workspace; tasks join it only when "
            "told to (acta_task_save milestone, or acta_tasks_bulk set_milestone). create: name, target_date, "
            "projects. update: id + fields (projects replaces the scope and detaches dropped work). close: id, "
            "optional move_open_to / detach_open. reopen: id. delete: id + confirm=true (tasks are kept)."
        ),
        inputSchema=_obj(
            {
                "action": {"type": "string", "enum": list(_MILESTONE_ACTIONS)},
                "id": _INT,
                "name": _STR,
                "target_date": {"type": "string", "description": "ISO date"},
                "projects": _STR_LIST,
                "goal": _STR,
                "description": _STR,
                "owner": _STR,
                "move_open_to": _INT,
                "detach_open": _BOOL,
                "confirm": _BOOL,
            },
            ["action"],
        ),
        annotations=_WRITE_CAN_DELETE,
    ),
    Tool(
        name="acta_project",
        title="Manage a project",
        description=(
            "create (workspace admin): workspace, name, prefix (2-6 capital letters, permanent). update: project "
            "+ fields; name, lead, archived and notify_members_only need a workspace admin. post_update: a "
            "status post with health (on_track, at_risk, off_track, completed) and a Markdown body. "
            "definition_of_done: rules every task of the project must meet, shown with each task's spec."
        ),
        inputSchema=_obj(
            {
                "action": {"type": "string", "enum": ["create", "update", "post_update"]},
                "project": {"type": "string", "description": "Prefix of an existing project"},
                "workspace": _STR,
                "prefix": _STR,
                "name": _STR,
                "description": _STR,
                "definition_of_done": {"type": "string", "description": "Markdown rules every task must meet"},
                "icon": _STR,
                "icon_color": _STR,
                "lead": {"type": ["string", "null"]},
                "members": _STR_LIST,
                "archived": _BOOL,
                "notify_members_only": _BOOL,
                "health": {"type": "string", "enum": ["on_track", "at_risk", "off_track", "completed"]},
                "body": _STR,
            },
            ["action"],
        ),
        annotations=_WRITE,
    ),
    Tool(
        name="acta_label",
        title="Manage labels",
        description=(
            "Labels are per workspace; acta_task_save creates missing ones on the fly, so use this to pick a "
            "colour or group, rename or delete. create: workspace, name, color (#hex), group. update: id + "
            "fields. delete: id. create_group: workspace, name, exclusive (a task takes one label of the group)."
        ),
        inputSchema=_obj(
            {
                "action": {"type": "string", "enum": list(_LABEL_ACTIONS)},
                "workspace": _STR,
                "id": _INT,
                "name": _STR,
                "color": _STR,
                "group": {"type": ["string", "null"]},
                "description": _STR,
                "exclusive": _BOOL,
            },
            ["action"],
        ),
        annotations=_WRITE_CAN_DELETE,
    ),
    Tool(
        name="acta_session",
        title="Your work log",
        description=(
            "Your work log, shown on the task; your changes are already grouped into an undoable session. "
            "start: task, title, plan (steps). log: text, kind, url, ok, plan (whole list, {text, done}). "
            "finish: status, summary. ask: question, options, to, task, when someone not in this chat must "
            "decide; carry on and read the answer with check. check: log, plan, answers (session: another of "
            "yours). answer: decision, answer, for questions_for_you. withdraw: decision."
        ),
        inputSchema=_obj(
            {
                "action": {"type": "string", "enum": list(_SESSION_ACTIONS)},
                "session": _INT,
                "task": _STR,
                "title": _STR,
                "plan": {"type": "array", "items": {"type": ["string", "object"]}},
                "text": _STR,
                "kind": {"type": "string", "enum": ["step", "note", "pr", "commit", "test", "result", "error"]},
                "url": _STR,
                "ok": _BOOL,
                "status": {"type": "string", "enum": ["done", "failed", "cancelled"]},
                "summary": _STR,
                "question": _STR,
                "options": _STR_LIST,
                "to": _STR,
                "decision": _INT,
                "answer": _STR,
            },
            ["action"],
        ),
        annotations=_WRITE,
    ),
    Tool(
        name="acta_proposal",
        title="Propose changes for a person to approve",
        description=(
            "For changes across many tasks or that are the person's call (re-planning, triage, scope cuts, an "
            "epic from a spec): propose, do not apply. create: title, summary, items (acta_task_save argument "
            "objects; '$0' in parent/epic/link = the task item 0 creates), to, task; returns the diff. list "
            "(status), get: id. apply: id, items (numbers, default all; the rest is rejected), force, note: only "
            "after the person approved. reject / withdraw: id, note."
        ),
        inputSchema=_obj(
            {
                "action": {"type": "string", "enum": list(_PROPOSAL_ACTIONS)},
                "id": _INT,
                "title": _STR,
                "summary": _STR,
                "items": {"type": "array", "items": {"type": ["object", "integer"]}},
                "to": _STR,
                "task": _STR,
                "status": {"type": "string", "enum": ["open", "applied", "partial", "rejected", "withdrawn"]},
                "workspace": _STR,
                "force": _BOOL,
                "note": _STR,
            },
            ["action"],
        ),
        annotations=_WRITE,
    ),
]


CALLABLES: dict[str, Callable[[User, dict[str, Any]], Any]] = {
    "acta_context": context,
    "acta_get": get,
    "acta_search": search,
    "acta_activity": activity,
    "acta_focus": insights.focus,
    "acta_project_health": insights.project_health,
    "acta_task_save": task_save,
    "acta_tasks_bulk": tasks_bulk,
    "acta_comment": comment,
    "acta_milestone": milestone,
    "acta_project": project,
    "acta_label": label,
    "acta_session": agent_session,
    "acta_proposal": proposal,
}
