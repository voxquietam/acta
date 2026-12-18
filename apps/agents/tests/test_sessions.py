"""Agent sessions: grouping an agent's writes, its work log, questions, and undo.

See docs/decisions/0045-agent-sessions.md.
"""

import datetime
import json
from unittest.mock import patch

from django.core.cache import cache
from django.test import Client
from django.utils import timezone

import pytest

from apps.accounts.models import ApiToken
from apps.accounts.tests.factories import UserFactory
from apps.activity.models import ActivityLog
from apps.agents.models import AgentDecision, AgentSession, AgentSessionEntry
from apps.agents.services import close_idle_sessions, finalize_scope
from apps.agents.undo import build_plan, revert_session
from apps.comments.models import Comment
from apps.labels.tests.factories import LabelFactory
from apps.mcp.context import mcp_request_scope
from apps.mcp.tools import CALLABLES
from apps.notifications.models import Notification
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.models import WorkspaceMember
from apps.workspaces.tests.factories import WorkspaceFactory


@pytest.fixture(autouse=True)
def _clear_cache():
    """The MCP rate limiter counts in the cache; keep tests apart."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def setup(db):
    """A member with a token, a colleague, and one project."""
    user = UserFactory(username="vox")
    colleague = UserFactory(username="kate")
    ws = WorkspaceFactory(slug="team")
    WorkspaceMember.objects.create(user=user, workspace=ws)
    WorkspaceMember.objects.create(user=colleague, workspace=ws)
    project = ProjectFactory(workspace=ws, slug_prefix="ACTA")
    token, secret = ApiToken.generate(user=user, name="Claude Code")
    return user, colleague, ws, project, token, secret


def call(user, token, tool, connection="conn-1", **arguments):
    """Call a tool inside an MCP scope, the way the transports do."""
    with mcp_request_scope(client=token.name, user=user, token=token, connection=connection) as scope:
        result = CALLABLES[tool](user, arguments)
        finalize_scope(scope)
    return result


def rpc(client, secret, method, params=None, session_id=None):
    """POST one JSON-RPC envelope to /mcp/ and return the response."""
    headers = {"HTTP_AUTHORIZATION": f"Token {secret}"}
    if session_id:
        headers["HTTP_MCP_SESSION_ID"] = session_id
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp/", data=json.dumps(body), content_type="application/json", **headers)


class TestGrouping:
    def test_first_change_opens_an_implicit_session_and_later_changes_join_it(self, setup):
        user, _colleague, ws, project, token, _secret = setup
        a = call(user, token, "acta_task_save", project="ACTA", title="One")
        call(user, token, "acta_task_save", slug=a["slug"], status="in-progress")
        session = AgentSession.objects.get()
        assert session.implicit
        assert session.client == "Claude Code"
        rows = ActivityLog.objects.filter(target_id=Task.objects.get().id)
        assert rows.count() >= 2
        assert set(rows.values_list("agent_session_id", flat=True)) == {session.id}

    def test_web_writes_have_no_session(self, setup):
        _user, _colleague, ws, project, _token, _secret = setup
        task = TaskFactory(project=project)
        row = ActivityLog.objects.create(
            workspace=ws,
            target_type="task",
            target_id=task.id,
            event_type="task.updated",
        )
        assert row.agent_session_id is None

    def test_two_connections_with_one_token_get_two_sessions(self, setup):
        user, _colleague, _ws, _project, token, _secret = setup
        call(user, token, "acta_task_save", connection="a", project="ACTA", title="From window A")
        call(user, token, "acta_task_save", connection="b", project="ACTA", title="From window B")
        assert AgentSession.objects.count() == 2

    def test_an_idle_session_is_not_reused(self, setup, settings):
        user, _colleague, _ws, _project, token, _secret = setup
        call(user, token, "acta_task_save", project="ACTA", title="Before lunch")
        AgentSession.objects.update(last_activity_at=timezone.now() - datetime.timedelta(hours=5))
        call(user, token, "acta_task_save", project="ACTA", title="After lunch")
        assert AgentSession.objects.count() == 2
        assert close_idle_sessions() == 1
        assert AgentSession.objects.filter(status=AgentSession.STATUS_RUNNING).count() == 1

    def test_http_hands_out_a_connection_id_and_groups_by_it(self, setup):
        user, _colleague, ws, _project, token, secret = setup
        client = Client()
        init = rpc(client, secret, "initialize", {"protocolVersion": "2025-11-25"})
        sid = init["Mcp-Session-Id"]
        assert sid
        call_params = {"name": "acta_task_save", "arguments": {"project": "ACTA", "title": "Over HTTP"}}
        assert rpc(client, secret, "tools/call", call_params, session_id=sid).json()["result"]["isError"] is False
        assert rpc(client, secret, "tools/call", call_params, session_id=sid).json()["result"]["isError"] is False
        session = AgentSession.objects.get()
        assert session.connection == sid
        assert session.workspace_id == ws.id
        assert session.activity.count() >= 2


class TestWorkLog:
    def test_start_adopts_the_implicit_session_and_log_finish_check(self, setup):
        user, _colleague, _ws, project, token, _secret = setup
        task = TaskFactory(project=project, title="Fix login")
        call(user, token, "acta_task_save", slug=task.slug, status="in-progress")
        started = call(user, token, "acta_session", action="start", task=task.slug, plan=["Read", "Fix", "Test"])
        assert AgentSession.objects.count() == 1
        session = AgentSession.objects.get()
        assert not session.implicit
        assert session.task == task
        assert started["plan"][0] == {"text": "Read", "done": False}

        call(
            user,
            token,
            "acta_session",
            action="log",
            kind="test",
            text="42 passed",
            ok=True,
            plan=[{"text": "Read", "done": True}, "Fix", "Test"],
        )
        call(user, token, "acta_session", action="finish", summary="Fixed the redirect.")
        report = call(user, token, "acta_session", action="check", session=session.id)
        assert report["status"] == "done"
        assert report["summary"] == "Fixed the redirect."
        assert report["plan"][0]["done"] is True
        assert report["log"][0] == {"kind": "test", "text": "42 passed", "ok": True, "at": report["log"][0]["at"]}

    def test_start_on_a_running_explicit_session_finishes_it(self, setup):
        user, _colleague, _ws, project, token, _secret = setup
        first = TaskFactory(project=project)
        second = TaskFactory(project=project)
        call(user, token, "acta_session", action="start", task=first.slug)
        call(user, token, "acta_session", action="start", task=second.slug)
        statuses = dict(AgentSession.objects.values_list("task_id", "status"))
        assert statuses == {first.id: "done", second.id: "running"}

    def test_log_refuses_an_unknown_kind_and_stray_fields(self, setup):
        user, _colleague, _ws, _project, token, _secret = setup
        with pytest.raises(ValueError):
            call(user, token, "acta_session", action="log", kind="poem", text="x")
        with pytest.raises(ValueError, match="does not take"):
            call(user, token, "acta_session", action="finish", text="x")

    def test_logged_commits_show_on_the_task_for_the_next_agent(self, setup):
        user, _colleague, _ws, project, token, _secret = setup
        task = TaskFactory(project=project)
        call(user, token, "acta_session", action="start", task=task.slug)
        call(
            user,
            token,
            "acta_session",
            action="log",
            kind="commit",
            text="abc1234 add login redirect",
            url="https://github.com/acme/app/commit/abc1234",
        )
        call(user, token, "acta_session", action="log", kind="step", text="Read the code")
        code = call(user, token, "acta_get", ref=task.slug)["code"]
        assert [(c["kind"], c["text"], c["url"]) for c in code] == [
            ("commit", "abc1234 add login redirect", "https://github.com/acme/app/commit/abc1234"),
        ]

    def test_another_persons_session_is_out_of_reach(self, setup):
        user, colleague, _ws, project, token, _secret = setup
        call(user, token, "acta_session", action="start", task=TaskFactory(project=project).slug)
        session = AgentSession.objects.get()
        other_token, _ = ApiToken.generate(user=colleague, name="Cursor")
        with pytest.raises(ValueError, match="not found"):
            call(colleague, other_token, "acta_session", action="check", session=session.id)


class TestDecisions:
    def test_ask_reaches_the_colleagues_ai_client_and_the_answer_comes_back(self, setup):
        user, colleague, _ws, project, token, _secret = setup
        task = TaskFactory(project=project)
        call(user, token, "acta_session", action="start", task=task.slug)
        asked = call(
            user,
            token,
            "acta_session",
            action="ask",
            question="Archive the 12 stale tasks?",
            options=["Archive", "Keep"],
            to="kate",
        )
        decision = AgentDecision.objects.get(pk=asked["id"])
        assert decision.addressed_to == colleague
        assert not Notification.objects.exists()
        colleague_token = ApiToken.generate(user=colleague, name="Desktop")[0]
        waiting = call(colleague, colleague_token, "acta_context")["questions_for_you"]
        assert [(q["id"], q["asked_by"], q["task"], q["options"]) for q in waiting] == [
            (decision.id, "vox", task.slug, ["Archive", "Keep"]),
        ]
        assert "questions_for_you" not in call(user, token, "acta_context")

        call(colleague, colleague_token, "acta_session", action="answer", decision=decision.id, answer="Keep")
        report = call(user, token, "acta_session", action="check")
        assert report["questions"][0]["answer"] == "Keep"
        assert report["questions"][0]["answered_by"] == "kate"
        assert any(line["kind"] == "answer" for line in report["log"])
        assert "questions_for_you" not in call(colleague, colleague_token, "acta_context")

    def test_a_question_to_yourself_waits_in_your_next_chat_until_withdrawn(self, setup):
        user, _colleague, _ws, project, token, _secret = setup
        call(user, token, "acta_session", action="start", task=TaskFactory(project=project).slug)
        asked = call(user, token, "acta_session", action="ask", question="Which branch?")
        assert call(user, token, "acta_context")["questions_for_you"][0]["id"] == asked["id"]
        call(user, token, "acta_session", action="withdraw", decision=asked["id"])
        assert AgentDecision.objects.get().status == AgentDecision.STATUS_WITHDRAWN
        assert "questions_for_you" not in call(user, token, "acta_context")

    def test_a_stranger_cannot_answer(self, setup):
        user, _colleague, _ws, project, token, _secret = setup
        call(user, token, "acta_session", action="start", task=TaskFactory(project=project).slug)
        asked = call(user, token, "acta_session", action="ask", question="Which branch?")
        stranger = UserFactory()
        WorkspaceMember.objects.create(user=stranger, workspace=project.workspace)
        stranger_token, _ = ApiToken.generate(user=stranger, name="x")
        with pytest.raises(ValueError, match="Only"):
            call(stranger, stranger_token, "acta_session", action="answer", decision=asked["id"], answer="main")


class TestUndo:
    def test_undo_puts_fields_labels_and_comments_back_and_archives_created_tasks(self, setup):
        user, _colleague, ws, project, token, _secret = setup
        bug = LabelFactory(workspace=ws, name="bug")
        task = TaskFactory(project=project, title="Old title", status="to-do", priority=3, description="Spec v1")
        task.labels.add(bug)
        call(
            user,
            token,
            "acta_task_save",
            slug=task.slug,
            title="New title",
            status="in-progress",
            priority=1,
            description="Spec v2",
            labels=[],
            comment="Rewrote the spec",
        )
        created = call(user, token, "acta_task_save", project="ACTA", title="Spawned by the agent")
        session = AgentSession.objects.get()

        plan = build_plan(session, user).as_dict()
        assert len(plan["steps"]) == 3

        revert_session(session, user)
        task.refresh_from_db()
        assert (task.title, task.status, task.priority, task.description) == ("Old title", "to-do", 3, "Spec v1")
        assert list(task.labels.all()) == [bug]
        assert not Comment.objects.filter(task=task).exists()
        assert Task.objects.get(number=int(created["slug"].split("-")[1]), project=project).archived_at is not None
        session.refresh_from_db()
        assert session.reverted_by == user
        assert session.status == AgentSession.STATUS_CANCELLED
        undo_rows = ActivityLog.objects.filter(target_id=task.id, agent_session__isnull=True, actor=user)
        assert undo_rows.filter(event_type="task.status_changed").exists()

    def test_a_field_changed_again_by_a_person_is_left_alone(self, setup):
        user, colleague, _ws, project, token, _secret = setup
        task = TaskFactory(project=project, status="to-do", priority=3)
        call(user, token, "acta_task_save", slug=task.slug, status="in-progress", priority=1)
        task.refresh_from_db()
        task.status = "in-review"
        task.save()
        plan = build_plan(AgentSession.objects.get(), user).as_dict()
        assert any("status" in step["label"] for step in plan["skipped"])
        revert_session(AgentSession.objects.get(), user)
        task.refresh_from_db()
        assert (task.status, task.priority) == ("in-review", 3)

    def test_links_and_comment_edits_are_reversed(self, setup):
        user, _colleague, _ws, project, token, _secret = setup
        a = TaskFactory(project=project)
        b = TaskFactory(project=project)
        comment = Comment.objects.create(task=a, author=user, body="first")
        call(user, token, "acta_task_save", slug=a.slug, link=[{"kind": "blocks", "slug": b.slug}])
        call(user, token, "acta_comment", action="update", id=comment.id, body="second")
        revert_session(AgentSession.objects.get(), user)
        assert not a.blocks.filter(pk=b.pk).exists()
        comment.refresh_from_db()
        assert comment.body == "first"

    def test_only_the_owner_or_an_admin_may_undo_and_only_once(self, setup):
        user, colleague, _ws, project, token, _secret = setup
        call(user, token, "acta_task_save", project="ACTA", title="x")
        session = AgentSession.objects.get()
        with pytest.raises(PermissionError):
            revert_session(session, colleague)
        revert_session(session, user)
        with pytest.raises(ValueError):
            revert_session(session, user)

    def test_a_deleted_comment_is_posted_again(self, setup):
        user, _colleague, _ws, project, token, _secret = setup
        task = TaskFactory(project=project)
        comment = Comment.objects.create(task=task, author=user, body="keep me")
        call(user, token, "acta_comment", action="delete", id=comment.id)
        revert_session(AgentSession.objects.get(), user)
        assert Comment.objects.get(task=task).body == "keep me"


@pytest.mark.django_db
def test_session_entries_order_oldest_first(setup):
    user, _colleague, _ws, project, token, _secret = setup
    call(user, token, "acta_session", action="start", task=TaskFactory(project=project).slug)
    call(user, token, "acta_session", action="log", text="one")
    call(user, token, "acta_session", action="log", text="two")
    assert list(AgentSessionEntry.objects.values_list("text", flat=True)) == ["one", "two"]


class TestLiveUpdates:
    """Open pages learn about agent work from an ``agent.session`` SSE event."""

    def _events(self, sent):
        """Return the ``agent.session`` broadcasts as (workspace id, payload) pairs."""
        return [(call.args[0], call.args[2]) for call in sent.call_args_list if call.args[1] == "agent.session"]

    def test_each_call_that_writes_under_a_session_announces_it(self, setup, django_capture_on_commit_callbacks):
        user, _colleague, ws, project, token, _secret = setup
        task = TaskFactory(project=project)
        with patch("apps.activity.services.broadcast_event") as sent:
            with django_capture_on_commit_callbacks(execute=True):
                call(user, token, "acta_task_save", slug=task.slug, status="in-progress")
                call(user, token, "acta_session", action="log", kind="step", text="Read the code")
                call(user, token, "acta_session", action="finish", summary="Done.")
        session = AgentSession.objects.get()
        events = self._events(sent)
        assert len(events) == 3
        assert {workspace_id for workspace_id, _ in events} == {
            ws.id,
        }
        assert events[-1][1] == {"session_id": session.id, "task_id": None, "status": "done"}

    def test_reads_announce_nothing(self, setup, django_capture_on_commit_callbacks):
        user, _colleague, _ws, project, token, _secret = setup
        task = TaskFactory(project=project)
        with patch("apps.activity.services.broadcast_event") as sent:
            with django_capture_on_commit_callbacks(execute=True):
                call(user, token, "acta_get", ref=task.slug)
        assert self._events(sent) == []

    def test_undo_and_idle_close_announce_the_session(self, setup, django_capture_on_commit_callbacks):
        user, _colleague, _ws, _project, token, _secret = setup
        call(user, token, "acta_task_save", project="ACTA", title="x")
        session = AgentSession.objects.get()
        with patch("apps.activity.services.broadcast_event") as sent:
            with django_capture_on_commit_callbacks(execute=True):
                close_idle_sessions(now=timezone.now() + datetime.timedelta(days=1))
                revert_session(session, user)
        assert [payload["session_id"] for _, payload in self._events(sent)] == [
            session.id,
            session.id,
        ]
