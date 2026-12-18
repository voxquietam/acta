"""Agents page: questions waiting on people, agent sessions, and undo.

What AI agents did through the MCP server, seen from the human side
(docs/decisions/0045-agent-sessions.md): the open questions agents put
to the person, the sessions in the workspace with what each changed,
and the one button that undoes a session. The task page shows the same
sessions for one task through :func:`task_agent_work_fragment`.
"""

from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, render
from django.template.loader import render_to_string
from django.views.decorators.http import require_POST

from apps.activity.models import ActivityLog
from apps.agents.models import AgentDecision, AgentSession
from apps.agents.services import (
    answer_decision,
    can_answer,
    open_decisions_for,
    sessions_for_workspace,
    withdraw_decision,
)
from apps.agents.undo import build_plan, can_revert, revert_session
from apps.tasks.models import Task
from apps.web.nav import resolve_active_workspace
from apps.web.views_common import _get_user_task_or_404, _is_htmx_partial
from apps.web.views_task_detail import _enrich_activity_events, _group_events_by_task

_SESSION_FILTERS = [
    "all",
    "mine",
    "running",
    "undone",
]
_PAGE_SIZE = 50


def _workspace_or_404(request):
    """Return the active workspace, or 404 when the user has none.

    Args:
        request: The current request.

    Returns:
        The :class:`Workspace`.

    Raises:
        Http404: When the user belongs to no workspace.
    """
    workspace = resolve_active_workspace(request)
    if workspace is None:
        raise Http404
    return workspace


@login_required
def agents_overview(request):
    """Render the Agents page: questions for me, then the sessions list.

    Args:
        request: The current request. ``?filter=`` picks all / mine /
            running / undone sessions.

    Returns:
        The full page, or the sessions list alone for an HTMX filter swap.
    """
    workspace = _workspace_or_404(request)
    current = request.GET.get("filter", "all")
    if current not in _SESSION_FILTERS:
        current = "all"
    sessions = sessions_for_workspace(workspace.id)
    if current == "mine":
        sessions = sessions.filter(user=request.user)
    elif current == "running":
        sessions = sessions.filter(status=AgentSession.STATUS_RUNNING)
    elif current == "undone":
        sessions = sessions.filter(reverted_at__isnull=False)
    ctx = {
        "decisions": list(open_decisions_for(request.user, workspace.id)[:50]),
        "sessions": list(sessions[:_PAGE_SIZE]),
        "session_filter": current,
        "session_filters": _SESSION_FILTERS,
    }
    if _is_htmx_partial(request) and request.GET.get("part") == "sessions":
        return render(request, "web/agents/_sessions_list.html", ctx)
    return render(request, "web/agents/overview.html", ctx)


def _session_or_404(request, pk):
    """Look up a session in the active workspace.

    Args:
        request: The current request.
        pk: The session's id.

    Returns:
        The :class:`AgentSession`, task and people loaded.

    Raises:
        Http404: When it is missing or in another workspace.
    """
    workspace = _workspace_or_404(request)
    return get_object_or_404(
        AgentSession.objects.select_related("user", "task__project__workspace", "reverted_by"),
        pk=pk,
        workspace=workspace,
    )


def _session_context(request, session) -> dict:
    """Build what the session page shows.

    Args:
        request: The current request.
        session: The session.

    Returns:
        The template context: log, questions, changes grouped by task,
        and the undo preview when the person may undo.
    """
    events = list(session.activity.select_related("actor", "project").order_by("-created_at", "-id"))
    task_ids = set()
    for event in events:
        if event.target_type == ActivityLog.TARGET_TASK:
            task_ids.add(event.target_id)
        elif event.target_type == ActivityLog.TARGET_COMMENT and (event.payload or {}).get("task_id"):
            task_ids.add(event.payload["task_id"])
    tasks = {task.id: task for task in Task.objects.filter(id__in=task_ids).select_related("project__workspace")}
    for event in events:
        if event.target_type == ActivityLog.TARGET_TASK:
            event.linked_task = tasks.get(event.target_id)
        else:
            event.linked_task = tasks.get((event.payload or {}).get("task_id"))
    _enrich_activity_events(events)
    may_revert = can_revert(request.user, session)
    plan = None
    if may_revert and session.reverted_at is None and events:
        plan = build_plan(session, request.user).as_dict()
    plan_done = sum(1 for step in session.plan if step.get("done"))
    return {
        "session": session,
        "entries": list(session.entries.all()),
        "session_decisions": list(
            session.decisions.select_related("task__project__workspace", "asked_by", "answered_by", "addressed_to"),
        ),
        "change_count": len(events),
        "event_groups": _group_events_by_task(events),
        "may_revert": may_revert,
        "revert_plan": plan,
        "plan_done": plan_done,
        "status_labels": Task.STATUS_LABELS,
        "priority_labels": dict(Task.PRIORITY_CHOICES),
    }


@login_required
def agent_session_detail(request, pk):
    """Render one agent session: plan, work log, questions, changes, undo.

    Args:
        request: The current request.
        pk: The session's id.

    Returns:
        The session page.
    """
    session = _session_or_404(request, pk)
    return render(request, "web/agents/session_detail.html", _session_context(request, session))


@require_POST
@login_required
def agent_session_revert(request, pk):
    """Undo everything the session changed, then show the session again.

    Args:
        request: The current request.
        pk: The session's id.

    Returns:
        The session page with the outcome, or 403 / 400 with the reason.
    """
    session = _session_or_404(request, pk)
    try:
        plan = revert_session(session, request.user)
    except PermissionError as exc:
        return HttpResponse(str(exc), status=403)
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))
    ctx = _session_context(request, session)
    ctx["revert_done"] = plan.as_dict()
    return render(request, "web/agents/session_detail.html", ctx)


@require_POST
@login_required
def agent_decision_answer(request, pk):
    """Answer or withdraw an agent's question; return the updated card.

    Args:
        request: The current request. ``answer`` carries the option button
            pressed, ``answer_text`` the typed answer (used when no option
            was pressed); ``withdraw=1`` withdraws the question instead.
        pk: The question's id.

    Returns:
        The re-rendered question card.
    """
    decision = get_object_or_404(
        AgentDecision.objects.select_related("task__project__workspace", "asked_by", "session"),
        pk=pk,
        workspace__memberships__user=request.user,
    )
    if not can_answer(request.user, decision):
        return HttpResponse(status=403)
    try:
        if request.POST.get("withdraw") == "1":
            withdraw_decision(decision, user=request.user)
        else:
            answer_decision(
                decision, user=request.user, answer=request.POST.get("answer") or request.POST.get("answer_text", "")
            )
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))
    html = render_to_string("web/agents/_decision_card.html", {"decision": decision, "user": request.user}, request)
    return HttpResponse(html)


@login_required
def task_agent_work_fragment(request, slug_prefix, number):
    """Render the task rail's "Agent work" panel: questions, sessions, code.

    Empty when no agent worked on the task, asked about it, and no commit
    names it, so the
    lazy shell removes itself instead of showing an empty card.

    Args:
        request: The current request.
        slug_prefix: Project prefix from the URL.
        number: Task number.

    Returns:
        The panel, or an empty response.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    sessions = list(
        AgentSession.objects.filter(task=task)
        .select_related("user")
        .prefetch_related("entries")
        .order_by(
            "-started_at",
        )[:5],
    )
    code_links = list(task.code_links.all()[:10])
    questions = list(
        AgentDecision.objects.filter(
            task=task,
            status=AgentDecision.STATUS_OPEN,
        ).select_related("task__project__workspace", "asked_by", "session"),
    )
    if not sessions and not code_links and not questions:
        return HttpResponse("")
    return render(
        request,
        "web/agents/_task_agent_work.html",
        {
            "task": task,
            "agent_sessions": sessions,
            "code_links": code_links,
            "questions": questions,
        },
    )
