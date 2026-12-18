"""Opening, writing to and closing agent sessions; asking and answering questions.

The MCP transports put an :class:`AgentScope` in
:data:`apps.mcp.context.AGENT_SCOPE` for every call. The first activity
row written under it asks :func:`current_session_id` for the agent's
running session — found by token and connection, or opened on the spot —
so an agent that never calls ``acta_session`` still gets its changes
grouped and undoable. ``acta_session`` (in :mod:`apps.agents.tools`) adds
the rest: what the agent is working on, its plan and steps, its result,
and questions for a person.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from .models import AgentDecision, AgentSession, AgentSessionEntry


@dataclass
class AgentScope:
    """Who is calling, for the duration of one MCP request.

    Attributes:
        user: The token's owner.
        token: The :class:`ApiToken` used.
        connection: The MCP connection id, ``""`` when the client sends none.
        client: The client's name.
        session_id: The running session, once looked up or opened.
        looked_up: Whether the running session has been searched for yet.
        touched: Whether ``last_activity_at`` was bumped in this request.
    """

    user: Any
    token: Any
    connection: str = ""
    client: str = ""
    session_id: int | None = None
    looked_up: bool = False
    touched: bool = False


def idle_after() -> timedelta:
    """Return how long a session may go quiet before it counts as finished.

    Returns:
        ``ACTA_AGENT_SESSION_IDLE_MINUTES`` (default two hours).
    """
    return timedelta(minutes=getattr(settings, "ACTA_AGENT_SESSION_IDLE_MINUTES", 120))


def current_scope() -> AgentScope | None:
    """Return the agent scope of the current MCP call, if any.

    Returns:
        The :class:`AgentScope`, or ``None`` outside an MCP call.
    """
    from apps.mcp.context import AGENT_SCOPE

    return AGENT_SCOPE.get()


def find_running(scope: AgentScope) -> AgentSession | None:
    """Return the caller's running session on this connection, if any.

    Args:
        scope: The caller.

    Returns:
        The most recently active running session that has not gone idle.
    """
    return (
        AgentSession.objects.filter(
            user=scope.user,
            token=scope.token,
            connection=scope.connection,
            status=AgentSession.STATUS_RUNNING,
            last_activity_at__gte=timezone.now() - idle_after(),
        )
        .order_by("-last_activity_at", "-id")
        .first()
    )


def _open(scope: AgentScope, **fields) -> AgentSession:
    """Create a session for the caller and make it the scope's current one.

    Args:
        scope: The caller.
        **fields: Extra model fields (task, title, plan, implicit).

    Returns:
        The new session.
    """
    session = AgentSession.objects.create(
        user=scope.user,
        token=scope.token,
        connection=scope.connection,
        client=scope.client,
        **fields,
    )
    scope.session_id = session.id
    scope.looked_up = True
    scope.touched = True
    return session


def current_session_id(create: bool = True) -> int | None:
    """Return the session the current MCP call writes under.

    Called from the ``ActivityLog.agent_session`` field default, so it
    runs once per row the agent writes; the lookup and the
    ``last_activity_at`` bump happen once per request.

    Args:
        create: Open an implicit session when none is running.

    Returns:
        The session's id, or ``None`` outside an MCP call.
    """
    scope = current_scope()
    if scope is None or scope.user is None:
        return None
    if scope.session_id is None and not scope.looked_up:
        running = find_running(scope)
        scope.looked_up = True
        if running is not None:
            scope.session_id = running.id
    if scope.session_id is None:
        if not create:
            return None
        _open(scope, implicit=True)
    if not scope.touched:
        AgentSession.objects.filter(pk=scope.session_id).update(last_activity_at=timezone.now())
        scope.touched = True
    return scope.session_id


def broadcast_session_changed(session_id: int | None) -> None:
    """Tell open pages that an agent session changed, once the transaction commits.

    The Agents page, a session's page and a task's "Agent work" panel
    refresh themselves on the ``agent.session`` event, so people see an
    agent's work as it happens instead of after a reload. The event goes
    to the session's workspace channel; a session that has no workspace
    yet (opened implicitly, before its first change) sends nothing.

    Args:
        session_id: The session that started, logged, finished, asked or was undone.
    """
    if session_id is None:
        return

    def send() -> None:
        """Look the session up and push the event."""
        from apps.activity.services import broadcast_event

        row = (
            AgentSession.objects.filter(pk=session_id)
            .values(
                "workspace_id",
                "task_id",
                "status",
                "user_id",
            )
            .first()
        )
        if row is None or row["workspace_id"] is None:
            return
        broadcast_event(
            row["workspace_id"],
            "agent.session",
            {
                "session_id": session_id,
                "task_id": row["task_id"],
                "status": row["status"],
            },
            row["user_id"],
        )

    transaction.on_commit(send)


def finalize_scope(scope: AgentScope | None) -> None:
    """Fill in the workspace of a session opened by its first change, and announce the call.

    An implicit session is opened from a field default, which does not
    know the row's workspace; this copies it from the session's first
    activity row once the call is over. Every call that wrote under a
    session (a change, a log line, a question) ends with one
    ``agent.session`` event, so open pages catch up.

    Args:
        scope: The scope of the call that just ended.
    """
    if scope is None or scope.session_id is None:
        return
    from apps.activity.models import ActivityLog

    first = (
        ActivityLog.objects.filter(agent_session_id=scope.session_id)
        .order_by("created_at", "id")
        .values_list("workspace_id", flat=True)
        .first()
    )
    if first is not None:
        AgentSession.objects.filter(pk=scope.session_id, workspace__isnull=True).update(workspace_id=first)
    broadcast_session_changed(scope.session_id)


def close_idle_sessions(now=None) -> int:
    """Finish every running session that has gone quiet.

    Run on a schedule. A session the agent never finished ends as
    ``done`` at the time of its last activity.

    Args:
        now: Current time, for tests.

    Returns:
        How many sessions were closed.
    """
    now = now or timezone.now()
    stale = AgentSession.objects.filter(
        status=AgentSession.STATUS_RUNNING,
        last_activity_at__lt=now - idle_after(),
    )
    closed = 0
    for session in stale.only("id", "last_activity_at"):
        changed = AgentSession.objects.filter(pk=session.pk, status=AgentSession.STATUS_RUNNING).update(
            status=AgentSession.STATUS_DONE,
            finished_at=session.last_activity_at,
        )
        if changed:
            broadcast_session_changed(session.pk)
        closed += changed
    return closed


# ------------------------------------------------------------- plans


def normalise_plan(plan) -> list[dict[str, Any]]:
    """Turn what an agent sent as a plan into ``[{text, done}]``.

    Accepts plain strings (not done yet) and ``{text, done}`` objects,
    and refuses anything else, so a malformed plan is reported instead of
    being stored half-right.

    Args:
        plan: The ``plan`` argument as sent.

    Returns:
        The plan as a list of ``{"text": str, "done": bool}``.

    Raises:
        ValueError: When the plan is not a list of strings or objects.
    """
    if not isinstance(plan, list):
        raise ValueError("'plan' is a list of steps: strings, or {text, done} objects.")
    items = []
    for index, item in enumerate(plan):
        if isinstance(item, str) and item.strip():
            items.append({"text": item.strip()[:300], "done": False})
        elif isinstance(item, dict) and str(item.get("text") or "").strip():
            items.append({"text": str(item["text"]).strip()[:300], "done": bool(item.get("done"))})
        else:
            raise ValueError(f"Plan step {index} is empty or not a string / {{text, done}} object.")
    if len(items) > 50:
        raise ValueError("A plan has at most 50 steps.")
    return items


# ------------------------------------------------------------ serialise


def session_url(session: AgentSession) -> str | None:
    """Return the absolute URL of the session's page, when one can be built.

    Args:
        session: The session.

    Returns:
        The URL, or ``None`` without ``ACTA_PUBLIC_BASE_URL`` or a workspace.
    """
    from apps.web.url_scoping import section_path

    base = getattr(settings, "ACTA_PUBLIC_BASE_URL", "")
    if not base or session.workspace_id is None:
        return None
    return base.rstrip("/") + section_path("agent_session_detail", session.workspace, pk=session.pk)


def serialize_decision(decision: AgentDecision) -> dict[str, Any]:
    """Return a question as an MCP payload.

    Args:
        decision: The question.

    Returns:
        ``{id, question, options, status, asked_by, to, answer, ...}``.
    """
    return {
        "id": decision.id,
        "question": decision.question,
        "asked_by": decision.asked_by.username if decision.asked_by_id else None,
        "asked_at": decision.created_at.isoformat() if decision.created_at else None,
        "options": decision.options,
        "status": decision.status,
        "to": decision.addressed_to.username if decision.addressed_to_id else None,
        "answer": decision.answer or None,
        "answered_by": decision.answered_by.username if decision.answered_by_id else None,
        "answered_at": decision.answered_at.isoformat() if decision.answered_at else None,
        "task": decision.task.slug if decision.task_id else None,
    }


def serialize_session(session: AgentSession, *, detail: bool = False) -> dict[str, Any]:
    """Return a session as an MCP payload.

    Args:
        session: The session, with ``task__project`` loaded.
        detail: Include the work log and the questions.

    Returns:
        The session's fields, its change count and, with ``detail``, its
        entries and questions.
    """
    payload: dict[str, Any] = {
        "session": session.id,
        "status": session.status,
        "title": session.title or None,
        "task": session.task.slug if session.task_id else None,
        "client": session.client or None,
        "started_at": session.started_at.isoformat(),
        "plan": session.plan,
        "changes": session.activity.count(),
        "url": session_url(session),
    }
    if session.reverted_at:
        payload["reverted_at"] = session.reverted_at.isoformat()
    if detail:
        payload["summary"] = session.summary or None
        payload["log"] = [
            {
                "kind": entry.kind,
                "text": entry.text,
                **({"url": entry.url} if entry.url else {}),
                **({"ok": entry.ok} if entry.ok is not None else {}),
                "at": entry.created_at.isoformat(),
            }
            for entry in session.entries.all()
        ]
        payload["questions"] = [
            serialize_decision(decision)
            for decision in session.decisions.select_related("addressed_to", "answered_by", "task__project")
        ]
    return payload


# ------------------------------------------------------------ actions


def start_session(scope: AgentScope, *, task=None, title: str = "", plan=None) -> AgentSession:
    """Open a session for the work the agent is about to do.

    A session the server opened implicitly on this connection (changes
    made before the agent said what it was doing) is adopted rather than
    left behind, so those changes stay with the work they belong to. A
    running explicit session is finished first: one connection works on
    one thing at a time.

    Args:
        scope: The caller.
        task: The :class:`Task` being worked on, if any.
        title: What the agent is doing.
        plan: Its plan, as accepted by :func:`normalise_plan`.

    Returns:
        The running session.
    """
    steps = normalise_plan(plan) if plan is not None else []
    with transaction.atomic():
        running = find_running(scope)
        if running is not None and running.implicit:
            running.implicit = False
            running.task = task
            running.title = title[:200]
            running.plan = steps
            if task is not None:
                running.workspace_id = task.project.workspace_id
            running.last_activity_at = timezone.now()
            running.save()
            scope.session_id = running.id
            scope.looked_up = True
            scope.touched = True
            return running
        if running is not None:
            finish_session(running, status=AgentSession.STATUS_DONE)
        return _open(
            scope,
            task=task,
            title=title[:200],
            plan=steps,
            workspace_id=task.project.workspace_id if task is not None else None,
        )


def session_for(scope: AgentScope, session_id=None, *, create: bool = True) -> AgentSession | None:
    """Return the session an ``acta_session`` call is about.

    Args:
        scope: The caller.
        session_id: An explicit session id; must belong to the caller.
        create: Open one when the connection has none running.

    Returns:
        The session, or ``None`` when there is none and ``create`` is off.

    Raises:
        ValueError: When ``session_id`` is not one of the caller's sessions.
    """
    qs = AgentSession.objects.select_related("task__project__workspace", "workspace")
    if session_id is not None:
        try:
            session = qs.get(pk=int(session_id), user=scope.user)
        except (AgentSession.DoesNotExist, TypeError, ValueError):
            raise ValueError(f"Session {session_id!r} not found among your agent sessions.")
        scope.session_id = session.id
        scope.looked_up = True
        return session
    sid = current_session_id(create=create)
    if sid is None:
        return None
    return qs.get(pk=sid)


def log_entry(session: AgentSession, *, kind: str, text: str, url: str = "", ok=None, plan=None) -> AgentSessionEntry:
    """Add one line to a session's work log, and optionally replace its plan.

    A ``pr`` or ``commit`` line with a URL on a session tied to a task also
    links that pull request or commit to the task, the same link the
    GitHub webhook makes.

    Args:
        session: The session.
        kind: One of :data:`AgentSessionEntry.LOGGABLE_KINDS`.
        text: The line.
        url: Optional link.
        ok: Optional pass/fail.
        plan: Optional new plan.

    Returns:
        The new entry.

    Raises:
        ValueError: On an unknown kind or an empty line.
    """
    if kind not in AgentSessionEntry.LOGGABLE_KINDS:
        raise ValueError(f"'kind' must be one of {', '.join(AgentSessionEntry.LOGGABLE_KINDS)}.")
    text = (text or "").strip()
    if not text:
        raise ValueError("'text' is required: what happened, in a sentence or two.")
    url = (url or "").strip()
    if url and not url.startswith(("https://", "http://")):
        raise ValueError("'url' must be an http(s) link.")
    with transaction.atomic():
        entry = AgentSessionEntry.objects.create(
            session=session,
            kind=kind,
            text=text[:10000],
            url=(url or "")[:500],
            ok=ok if ok is None else bool(ok),
        )
        fields = ["last_activity_at"]
        session.last_activity_at = timezone.now()
        if plan is not None:
            session.plan = normalise_plan(plan)
            fields.append("plan")
        session.save(update_fields=fields)
    return entry


def finish_session(session: AgentSession, *, status: str = AgentSession.STATUS_DONE, summary: str = "") -> None:
    """Close a session with its outcome.

    Args:
        session: The session.
        status: ``done``, ``failed`` or ``cancelled``.
        summary: What the agent did, in Markdown.

    Raises:
        ValueError: On an unknown status.
    """
    if status not in AgentSession.FINISHED_STATUSES:
        raise ValueError(f"'status' must be one of {', '.join(AgentSession.FINISHED_STATUSES)}.")
    session.status = status
    session.finished_at = timezone.now()
    session.last_activity_at = session.finished_at
    fields = ["status", "finished_at", "last_activity_at"]
    if summary:
        session.summary = summary.strip()[:20000]
        fields.append("summary")
    session.save(update_fields=fields)


def ask(session: AgentSession, *, question: str, options=None, to=None, task=None) -> AgentDecision:
    """Put a question to a person, to be answered through their AI client.

    No notification is sent: people work in their AI client, not in Acta.
    The question is listed in ``acta_context`` (``questions_for_you``) the
    next time the person's own assistant opens Acta, and that assistant
    records the answer with ``acta_session action=answer``.

    Args:
        session: The asking session.
        question: The question.
        options: Up to six suggested answers.
        to: The :class:`User` who should answer; the session's owner when
            ``None``.
        task: The task it is about; the session's task when ``None``.

    Returns:
        The open question.

    Raises:
        ValueError: On an empty question, bad options, or no workspace to
            file the question in.
    """
    question = (question or "").strip()
    if not question:
        raise ValueError("'question' is required.")
    options = options or []
    if not isinstance(options, list) or not all(isinstance(o, str) and o.strip() for o in options):
        raise ValueError("'options' is a list of short answers, e.g. ['Archive them', 'Keep them'].")
    if len(options) > 6:
        raise ValueError("Offer at most six options.")
    task = task or session.task
    workspace_id = task.project.workspace_id if task is not None else session.workspace_id
    if workspace_id is None:
        raise ValueError("Say which task the question is about ('task'), so it lands in the right workspace.")
    recipient = to or session.user
    with transaction.atomic():
        decision = AgentDecision.objects.create(
            workspace_id=workspace_id,
            session=session,
            task=task,
            asked_by=session.user,
            addressed_to=recipient,
            question=question[:5000],
            options=[o.strip()[:200] for o in options],
        )
        AgentSessionEntry.objects.create(
            session=session,
            kind=AgentSessionEntry.KIND_QUESTION,
            text=question[:5000],
        )
        session.last_activity_at = timezone.now()
        update = ["last_activity_at"]
        if session.workspace_id is None:
            session.workspace_id = workspace_id
            update.append("workspace")
        session.save(update_fields=update)
    return decision


def can_answer(user, decision: AgentDecision) -> bool:
    """Return whether ``user`` may answer or withdraw a question.

    The person it is addressed to, the person whose agent asked, and the
    workspace's admins may.

    Args:
        user: The person.
        decision: The question.

    Returns:
        ``True`` when allowed.
    """
    from apps.workspaces.models import WorkspaceMember

    if user.id in (decision.addressed_to_id, decision.asked_by_id):
        return True
    return WorkspaceMember.objects.filter(
        user=user,
        workspace_id=decision.workspace_id,
        role__in=[
            WorkspaceMember.OWNER,
            WorkspaceMember.ADMIN,
        ],
    ).exists()


def answer_decision(decision: AgentDecision, *, user, answer: str) -> AgentDecision:
    """Record a person's answer to an open question.

    The answer is also written to the asking session's log, so the agent
    sees it with ``acta_session action=check`` and so does anyone reading
    the task later.

    Args:
        decision: The question.
        user: The person answering.
        answer: The chosen option or their own words.

    Returns:
        The answered question.

    Raises:
        PermissionError: When ``user`` may not answer it.
        ValueError: When it is no longer open or the answer is empty.
    """
    if not can_answer(user, decision):
        raise PermissionError("Only the person asked, the person whose agent asked, or an admin can answer.")
    if decision.status != AgentDecision.STATUS_OPEN:
        raise ValueError("This question has already been answered or withdrawn.")
    answer = (answer or "").strip()
    if not answer:
        raise ValueError("The answer is empty.")
    with transaction.atomic():
        decision.status = AgentDecision.STATUS_ANSWERED
        decision.answer = answer[:5000]
        decision.answered_by = user
        decision.answered_at = timezone.now()
        decision.save(update_fields=["status", "answer", "answered_by", "answered_at"])
        broadcast_session_changed(decision.session_id)
        if decision.session_id:
            AgentSessionEntry.objects.create(
                session_id=decision.session_id,
                kind=AgentSessionEntry.KIND_ANSWER,
                text=f"{user.display_name}: {decision.answer}",
            )
    return decision


def withdraw_decision(decision: AgentDecision, *, user) -> AgentDecision:
    """Close a question nobody needs to answer any more.

    Args:
        decision: The question.
        user: The person withdrawing it.

    Returns:
        The withdrawn question.

    Raises:
        PermissionError: When ``user`` may not withdraw it.
    """
    if not can_answer(user, decision):
        raise PermissionError("Only the person asked, the person whose agent asked, or an admin can withdraw.")
    if decision.status == AgentDecision.STATUS_OPEN:
        decision.status = AgentDecision.STATUS_WITHDRAWN
        decision.answered_by = user
        decision.answered_at = timezone.now()
        decision.save(update_fields=["status", "answered_by", "answered_at"])
        broadcast_session_changed(decision.session_id)
    return decision


def code_entries_for(task, limit: int = 10):
    """Return the commits and pull requests agents logged while working on a task.

    The link between code and task lives only here, in Acta: commit
    messages and branch names never carry task keys (ADR 0045).

    Args:
        task: The task.
        limit: How many to return.

    Returns:
        A list of :class:`AgentSessionEntry`, newest first.
    """
    return list(
        AgentSessionEntry.objects.filter(
            session__task=task,
            kind__in=[
                AgentSessionEntry.KIND_COMMIT,
                AgentSessionEntry.KIND_PR,
            ],
        ).order_by("-created_at")[:limit],
    )


def open_questions_for(user):
    """Return the open questions waiting on ``user`` in any of their workspaces.

    Args:
        user: The person.

    Returns:
        A queryset, newest first.
    """
    return (
        AgentDecision.objects.filter(
            workspace__memberships__user=user,
            status=AgentDecision.STATUS_OPEN,
        )
        .filter(Q(addressed_to=user) | Q(addressed_to__isnull=True, asked_by=user))
        .select_related("task__project", "asked_by", "addressed_to", "answered_by", "session")
        .order_by("-created_at")
    )


def sessions_for_workspace(workspace_id: int):
    """Return the agent sessions of a workspace, with their change counts.

    Args:
        workspace_id: The workspace.

    Returns:
        A queryset annotated with ``change_count`` and
        ``open_questions``, newest first.
    """
    return (
        AgentSession.objects.filter(workspace_id=workspace_id)
        .select_related("user", "task__project__workspace", "reverted_by")
        .annotate(
            change_count=Count("activity", distinct=True),
            open_questions=Count(
                "decisions",
                filter=Q(decisions__status=AgentDecision.STATUS_OPEN),
                distinct=True,
            ),
        )
    )
