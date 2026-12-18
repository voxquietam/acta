"""Turn GitHub pushes and pull requests into task links and status moves.

The team mostly rebases onto ``dev`` instead of opening pull requests, so
commits are the main signal and pull requests the occasional one:

* a commit or branch that names a task key (``ACTA-128``) links the
  commit to the task and moves a task that has not started to
  ``in-progress``;
* a commit with a closing keyword (``fixes ACTA-128``, ``closes``,
  ``resolves``) that lands on an integration branch (the repository's
  default branch plus ``ACTA_GITHUB_DONE_BRANCHES``) moves it to ``done``;
* a pull request that names a task links it; opening it for review moves
  the task to ``in-review``, a draft to ``in-progress``, merging it to
  ``done``.

A rebased commit has a new SHA but the same subject line, so a link is
matched on the subject and updated in place rather than duplicated. A
status never moves backwards, and a move the workspace's
required-field policy refuses is skipped (the link is still made).

Every write runs under :func:`apps.mcp.context.source_scope` so the
activity log records it ``via="github"`` with the repository's name.
"""

from __future__ import annotations

import re
from typing import Any

from django.conf import settings
from django.db import transaction

from apps.activity.models import ActivityLog
from apps.activity.services import log_event
from apps.mcp.context import source_scope
from apps.tasks.models import Task

from .models import CodeLink

KEY_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]{1,5})-(\d{1,7})(?![0-9])")
_CLOSING_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b\s*:?\s+"
    r"((?:[A-Za-z][A-Za-z0-9]{1,5}-\d{1,7})(?:\s*(?:,|and|&)\s*[A-Za-z][A-Za-z0-9]{1,5}-\d{1,7})*)",
    re.IGNORECASE,
)
# Anchored at the scheme: the URL comes from an agent and ends up in an href.
_PR_URL = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
_COMMIT_URL = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/commit/([0-9a-f]{7,40})", re.IGNORECASE)

#: Status order for "never move backwards". ``cancelled`` is terminal.
_RANK = {
    Task.STATUS_PLANNED: 0,
    Task.STATUS_READY: 1,
    Task.STATUS_TODO: 2,
    Task.STATUS_IN_PROGRESS: 3,
    Task.STATUS_IN_REVIEW: 4,
    Task.STATUS_DONE: 5,
    Task.STATUS_CANCELLED: 6,
}


def mentioned_keys(*texts: str) -> list[str]:
    """Return the task keys named in ``texts``, upper-cased, in order, once each.

    Args:
        *texts: Commit messages, titles, bodies, branch names.

    Returns:
        Keys such as ``["ACTA-128"]``.
    """
    seen: list[str] = []
    for text in texts:
        for prefix, number in KEY_RE.findall(text or ""):
            key = f"{prefix.upper()}-{int(number)}"
            if key not in seen:
                seen.append(key)
    return seen


def closing_keys(text: str) -> set[str]:
    """Return the keys a message closes (``fixes ACTA-1, ACTA-2``).

    Args:
        text: A commit message or pull request body.

    Returns:
        The closed keys, upper-cased.
    """
    keys: set[str] = set()
    for group in _CLOSING_RE.findall(text or ""):
        keys.update(mentioned_keys(group))
    return keys


def resolve_keys(keys: list[str], workspace_slug: str | None = None) -> dict[str, Task]:
    """Find the tasks the keys name.

    A key prefix is unique per workspace only. With ``workspace_slug`` the
    lookup stays in that workspace; without it a key that matches tasks in
    two workspaces is skipped rather than guessed.

    Args:
        keys: Keys from :func:`mentioned_keys`.
        workspace_slug: Optional workspace to look in.

    Returns:
        Key → task, for the keys that resolve to exactly one task.
    """
    found: dict[str, Task] = {}
    for key in keys:
        prefix, number = key.rsplit("-", 1)
        qs = Task.objects.filter(project__slug_prefix=prefix, number=int(number)).select_related(
            "project__workspace",
        )
        if workspace_slug:
            qs = qs.filter(project__workspace__slug=workspace_slug)
        matches = list(qs[:2])
        if len(matches) == 1:
            found[key] = matches[0]
    return found


def integration_branches(default_branch: str = "") -> set[str]:
    """Return the branches where a landed commit counts as shipped.

    Args:
        default_branch: The repository's default branch from the payload.

    Returns:
        ``ACTA_GITHUB_DONE_BRANCHES`` plus the default branch.
    """
    configured = getattr(settings, "ACTA_GITHUB_DONE_BRANCHES", "main,master,dev")
    branches = {name.strip() for name in configured.split(",") if name.strip()}
    if default_branch:
        branches.add(default_branch)
    return branches


def _advance(task: Task, target: str) -> bool:
    """Move a task forward to ``target`` unless it is already there or past it.

    Args:
        task: The task.
        target: The status to move to.

    Returns:
        Whether the status changed.
    """
    from apps.tasks.services import apply_task_changes
    from apps.tasks.transitions import validate_status_transition

    if _RANK.get(task.status, 0) >= _RANK[target]:
        return False
    if not task.project.workspace.offers_status(target):
        return False
    if validate_status_transition(task, target, task.project.workspace):
        return False
    apply_task_changes(task, actor=None, fields={"status": target})
    return True


def _upsert_link(task: Task, *, kind: str, repo: str, ref: str, url: str, title: str, actor=None, **fields) -> CodeLink:
    """Create or update the link of one commit or pull request to a task.

    A commit is matched on its subject line too, so the rebased copy of an
    already-linked commit updates that link instead of adding a second.
    The first sighting writes a ``task.code_linked`` activity row.

    Args:
        task: The task.
        kind: ``commit`` or ``pr``.
        repo: Repository full name.
        ref: SHA or PR number.
        url: Link.
        title: Subject or PR title.
        actor: Who the activity row is logged under; ``None`` for GitHub.
        **fields: ``branch``, ``state``, ``author``.

    Returns:
        The link.
    """
    title = (title or "")[:300]
    existing = CodeLink.objects.filter(task=task, kind=kind, repo=repo, ref=ref).first()
    if existing is None and kind == CodeLink.KIND_COMMIT and title:
        existing = CodeLink.objects.filter(task=task, kind=kind, repo=repo, title=title).first()
    if existing is not None:
        if existing.state == CodeLink.STATE_LANDED and fields.get("state") == CodeLink.STATE_PUSHED:
            fields.pop("state")
            fields.pop("branch", None)
        else:
            existing.ref = ref
            existing.url = url
        for name, value in fields.items():
            setattr(existing, name, value)
        existing.title = title or existing.title
        existing.save()
        return existing
    link = CodeLink.objects.create(task=task, kind=kind, repo=repo, ref=ref, url=url, title=title, **fields)
    log_event(
        workspace=task.project.workspace,
        project=task.project,
        actor=actor,
        event_type="task.code_linked",
        target_type=ActivityLog.TARGET_TASK,
        target_id=task.id,
        payload={
            "kind": kind,
            "repo": repo,
            "ref": link.short_ref,
            "url": url,
            "title": title,
        },
    )
    return link


def handle_push(payload: dict[str, Any], workspace_slug: str | None = None) -> dict[str, Any]:
    """Process a ``push`` webhook.

    Args:
        payload: The webhook body.
        workspace_slug: Optional workspace to resolve keys in.

    Returns:
        ``{linked: [...keys], moved: {key: status}}`` for the response body.
    """
    ref = payload.get("ref") or ""
    if not ref.startswith("refs/heads/") or payload.get("deleted"):
        return {"ignored": "not a branch push"}
    branch = ref.removeprefix("refs/heads/")
    repository = payload.get("repository") or {}
    repo = repository.get("full_name") or ""
    landed = branch in integration_branches(repository.get("default_branch") or "")
    branch_keys = mentioned_keys(branch)
    linked: list[str] = []
    moved: dict[str, str] = {}
    with source_scope(ActivityLog.VIA_GITHUB, repo), transaction.atomic():
        for commit in payload.get("commits") or []:
            message = commit.get("message") or ""
            keys = mentioned_keys(message, *branch_keys)
            if not keys:
                continue
            closes = closing_keys(message)
            author = (commit.get("author") or {}).get("username") or (commit.get("author") or {}).get("name") or ""
            for key, task in resolve_keys(keys, workspace_slug).items():
                _upsert_link(
                    task,
                    kind=CodeLink.KIND_COMMIT,
                    repo=repo,
                    ref=(commit.get("id") or "")[:64],
                    url=commit.get("url") or "",
                    title=message.split("\n", 1)[0],
                    branch=branch,
                    state=CodeLink.STATE_LANDED if landed else CodeLink.STATE_PUSHED,
                    author=author[:100],
                )
                linked.append(key)
                target = Task.STATUS_DONE if landed and key in closes else Task.STATUS_IN_PROGRESS
                if _advance(task, target):
                    moved[key] = target
    return {"linked": sorted(set(linked)), "moved": moved}


def handle_pull_request(payload: dict[str, Any], workspace_slug: str | None = None) -> dict[str, Any]:
    """Process a ``pull_request`` webhook.

    Args:
        payload: The webhook body.
        workspace_slug: Optional workspace to resolve keys in.

    Returns:
        ``{linked: [...keys], moved: {key: status}}`` for the response body.
    """
    action = payload.get("action") or ""
    pr = payload.get("pull_request") or {}
    repo = (payload.get("repository") or {}).get("full_name") or ""
    head = (pr.get("head") or {}).get("ref") or ""
    keys = mentioned_keys(pr.get("title") or "", head, pr.get("body") or "")
    if not keys:
        return {"linked": [], "moved": {}}
    if pr.get("merged"):
        state, target = CodeLink.STATE_MERGED, Task.STATUS_DONE
    elif pr.get("state") == "closed":
        state, target = CodeLink.STATE_CLOSED, None
    elif pr.get("draft"):
        state, target = CodeLink.STATE_DRAFT, Task.STATUS_IN_PROGRESS
    else:
        state, target = CodeLink.STATE_OPEN, Task.STATUS_IN_REVIEW
    if action not in ("opened", "reopened", "ready_for_review", "converted_to_draft", "closed", "edited"):
        target = None
    linked: list[str] = []
    moved: dict[str, str] = {}
    with source_scope(ActivityLog.VIA_GITHUB, repo), transaction.atomic():
        for key, task in resolve_keys(keys, workspace_slug).items():
            _upsert_link(
                task,
                kind=CodeLink.KIND_PR,
                repo=repo,
                ref=str(pr.get("number") or ""),
                url=pr.get("html_url") or "",
                title=pr.get("title") or "",
                branch=head[:200],
                state=state,
                author=((pr.get("user") or {}).get("login") or "")[:100],
            )
            linked.append(key)
            if target and _advance(task, target):
                moved[key] = target
    return {"linked": linked, "moved": moved}


def link_url(task: Task, url: str, *, title: str = "", actor=None) -> CodeLink | None:
    """Link a GitHub pull request or commit URL an agent reported to a task.

    Status is left alone: the webhook moves it when GitHub reports the
    push or the pull request, and an agent can set it itself.

    Args:
        task: The task.
        url: The URL as the agent wrote it.
        title: What the agent said about it.
        actor: The person whose agent reported it.

    Returns:
        The link, or ``None`` when the URL is not a GitHub PR or commit.
    """
    if match := _PR_URL.search(url):
        repo, ref, kind, state = match.group(1), match.group(2), CodeLink.KIND_PR, CodeLink.STATE_OPEN
    elif match := _COMMIT_URL.search(url):
        repo, ref, kind, state = match.group(1), match.group(2).lower(), CodeLink.KIND_COMMIT, CodeLink.STATE_PUSHED
    else:
        return None
    existing = CodeLink.objects.filter(task=task, kind=kind, repo=repo, ref=ref).first()
    if existing is not None:
        return existing
    return _upsert_link(task, kind=kind, repo=repo, ref=ref, url=url, title=title, actor=actor, state=state)
