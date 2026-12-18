"""The Agents page, the session page and its Undo, questions, and the task panel.

See docs/decisions/0045-agent-sessions.md.
"""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

import pytest

from apps.accounts.models import ApiToken
from apps.accounts.tests.factories import UserFactory
from apps.agents.models import AgentDecision, AgentSession
from apps.agents.services import finalize_scope
from apps.github.models import CodeLink
from apps.mcp.context import mcp_request_scope
from apps.mcp.tools import CALLABLES
from apps.notifications.models import Notification
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.models import WorkspaceMember
from apps.workspaces.tests.factories import WorkspaceFactory


@pytest.fixture
def setup(db):
    """The workspace owner with a token, a project and a task."""
    ws = WorkspaceFactory(slug="team")
    user = ws.owner
    project = ProjectFactory(workspace=ws, slug_prefix="ACTA")
    task = TaskFactory(project=project, title="Fix login", status="to-do")
    token, _ = ApiToken.generate(user=user, name="Claude Code")
    return ws, user, project, task, token


def agent(user, token, tool, **arguments):
    """Call a tool as the agent would."""
    with mcp_request_scope(client=token.name, user=user, token=token, connection="c1") as scope:
        result = CALLABLES[tool](user, arguments)
        finalize_scope(scope)
    return result


def url(name, **kwargs):
    """Reverse a workspace-scoped web URL in the test workspace."""
    return reverse(f"web_ws:{name}", kwargs={"workspace": "team", **kwargs})


def test_overview_lists_questions_and_sessions_without_n_plus_one(client, setup):
    ws, user, project, task, token = setup
    for index in range(3):
        agent(user, token, "acta_session", action="start", task=TaskFactory(project=project).slug, title=f"Job {index}")
        agent(user, token, "acta_task_save", slug=task.slug, priority=index + 1)
    agent(user, token, "acta_session", action="ask", question="Ship it on Friday?", options=["Yes", "No"])
    client.force_login(user)
    client.get(url("agents_overview"))
    with CaptureQueriesContext(connection) as few:
        response = client.get(url("agents_overview"))
    assert response.status_code == 200
    body = response.content.decode()
    assert "Ship it on Friday?" in body
    assert "Job 2" in body
    for index in range(3, 8):
        agent(user, token, "acta_session", action="start", task=TaskFactory(project=project).slug, title=f"Job {index}")
    with CaptureQueriesContext(connection) as many:
        assert "Job 7" in client.get(url("agents_overview")).content.decode()
    assert len(many.captured_queries) == len(few.captured_queries)


def test_sessions_filter_swaps_the_list(client, setup):
    ws, user, project, task, token = setup
    agent(user, token, "acta_task_save", slug=task.slug, status="in-progress")
    client.force_login(user)
    response = client.get(url("agents_overview"), {"filter": "running", "part": "sessions"}, HTTP_HX_REQUEST="true")
    assert response.status_code == 200
    assert 'id="agent-sessions"' in response.content.decode()


def test_session_page_shows_log_changes_and_undo_preview(client, setup):
    ws, user, project, task, token = setup
    agent(user, token, "acta_session", action="start", task=task.slug, plan=["Fix it"])
    agent(user, token, "acta_task_save", slug=task.slug, status="in-progress")
    agent(user, token, "acta_session", action="log", kind="test", text="All green", ok=True)
    session = AgentSession.objects.get()
    client.force_login(user)
    response = client.get(url("agent_session_detail", pk=session.id))
    body = response.content.decode()
    assert response.status_code == 200
    assert "All green" in body
    assert "Undo this session" in body
    assert task.slug in body


def test_undo_button_reverts_and_a_colleague_cannot(client, setup):
    ws, user, project, task, token = setup
    agent(user, token, "acta_task_save", slug=task.slug, status="in-progress")
    session = AgentSession.objects.get()
    colleague = UserFactory()
    WorkspaceMember.objects.create(user=colleague, workspace=ws)
    client.force_login(colleague)
    assert client.post(url("agent_session_revert", pk=session.id)).status_code == 403
    client.force_login(user)
    response = client.post(url("agent_session_revert", pk=session.id))
    assert response.status_code == 200
    task.refresh_from_db()
    assert task.status == "to-do"
    assert client.post(url("agent_session_revert", pk=session.id)).status_code == 400


def test_a_session_in_another_workspace_is_not_found(client, setup):
    ws, user, project, task, token = setup
    agent(user, token, "acta_task_save", slug=task.slug, status="in-progress")
    session = AgentSession.objects.get()
    stranger = UserFactory()
    other = WorkspaceFactory(owner=stranger, slug="other")
    client.force_login(stranger)
    response = client.get(reverse("web_ws:agent_session_detail", kwargs={"workspace": other.slug, "pk": session.id}))
    assert response.status_code == 404


def test_answering_from_the_page_and_from_the_inbox(client, setup):
    ws, user, project, task, token = setup
    agent(user, token, "acta_session", action="start", task=task.slug)
    agent(user, token, "acta_session", action="ask", question="Which branch?", options=["dev", "main"])
    decision = AgentDecision.objects.get()
    client.force_login(user)
    note = Notification.objects.get(kind=Notification.Kind.DECISION)
    preview = client.post(reverse("web:notification_open", kwargs={"pk": note.id}))
    assert "Which branch?" in preview.content.decode()
    response = client.post(url("agent_decision_answer", pk=decision.id), {"answer": "dev"})
    assert response.status_code == 200
    decision.refresh_from_db()
    assert (decision.status, decision.answer) == ("answered", "dev")
    assert client.post(url("agent_decision_answer", pk=decision.id), {"answer": "main"}).status_code == 400


def test_task_panel_is_empty_without_agent_work_and_lists_it_with(client, setup):
    ws, user, project, task, token = setup
    client.force_login(user)
    fragment = reverse(
        "web:task_agent_work_fragment",
        kwargs={"slug_prefix": task.project.slug_prefix, "number": task.number},
    )
    assert client.get(fragment).content == b""
    agent(user, token, "acta_session", action="start", task=task.slug, title="Fixing the login redirect")
    CodeLink.objects.create(
        task=task,
        kind="commit",
        repo="acme/app",
        ref="abc1234def",
        url="https://github.com/acme/app/commit/abc1234def",
        title="fix: redirect",
        state="landed",
    )
    body = client.get(fragment).content.decode()
    assert "Fixing the login redirect" in body
    assert "abc1234" in body


def test_task_panel_shows_an_open_question_and_the_typed_answer_wins_only_without_an_option(client, setup):
    ws, user, project, task, token = setup
    client.force_login(user)
    agent(user, token, "acta_session", action="ask", task=task.slug, question="Which branch?", options=["dev", "main"])
    decision = AgentDecision.objects.get()
    fragment = reverse(
        "web:task_agent_work_fragment",
        kwargs={"slug_prefix": task.project.slug_prefix, "number": task.number},
    )
    body = client.get(fragment).content.decode()
    assert "Which branch?" in body
    assert 'name="answer_text"' in body
    response = client.post(url("agent_decision_answer", pk=decision.id), {"answer_text": "release/2"})
    assert response.status_code == 200
    decision.refresh_from_db()
    assert decision.answer == "release/2"
    assert "Which branch?" not in client.get(fragment).content.decode()
