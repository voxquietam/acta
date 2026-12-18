"""Task as a spec: plan, done criteria, readiness, epic context (ADR 0046)."""

from django.core.cache import cache
from django.test import Client
from django.urls import reverse

import pytest

from apps.accounts.models import ApiToken
from apps.accounts.tests.factories import UserFactory
from apps.activity.models import ActivityLog
from apps.agents.models import AgentDecision, AgentSession
from apps.agents.services import finalize_scope
from apps.agents.undo import revert_session
from apps.mcp.context import mcp_request_scope
from apps.mcp.tools import CALLABLES
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.spec import normalise_checklist, readiness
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
    """A member with a token, a colleague and one project."""
    user = UserFactory(username="vox")
    colleague = UserFactory(username="kate")
    ws = WorkspaceFactory(slug="team")
    WorkspaceMember.objects.create(user=user, workspace=ws)
    WorkspaceMember.objects.create(user=colleague, workspace=ws)
    project = ProjectFactory(workspace=ws, slug_prefix="ACTA")
    token, _ = ApiToken.generate(user=user, name="Claude Code")
    return user, colleague, ws, project, token


def call(user, token, tool, **arguments):
    """Call a catalogue tool inside an MCP scope, the way the transports do."""
    with mcp_request_scope(client=token.name, user=user, token=token, connection="c1") as scope:
        result = CALLABLES[tool](user, arguments)
        finalize_scope(scope)
    return result


class TestChecklist:
    def test_strings_and_objects_become_items(self):
        assert normalise_checklist([" Write it ", {"text": "Test it", "done": True}]) == [
            {"text": "Write it", "done": False},
            {"text": "Test it", "done": True},
        ]

    def test_null_clears(self):
        assert normalise_checklist(None) == []

    @pytest.mark.parametrize("value", ["a string", [""], [{"done": True}], [3]])
    def test_malformed_lists_are_refused(self, value):
        with pytest.raises(ValueError):
            normalise_checklist(value, "done_criteria")


@pytest.mark.django_db
class TestSpecThroughMcp:
    def test_create_with_a_spec_and_read_it_back(self, setup):
        user, _, _, project, token = setup
        project.definition_of_done = "- tests pass\n- docs updated"
        project.save()
        slug = call(
            user,
            token,
            "acta_task_save",
            project="ACTA",
            title="Add export",
            description="CSV export of the task list",
            size=3,
            plan=["Write the view", "Add a button"],
            done_criteria=["The file opens in a spreadsheet"],
        )["slug"]

        spec = call(user, token, "acta_get", ref=slug)["spec"]

        assert [item["text"] for item in spec["plan"]] == ["Write the view", "Add a button"]
        assert spec["done_criteria"] == [{"text": "The file opens in a spreadsheet", "done": False}]
        assert spec["definition_of_done"].startswith("- tests pass")
        assert spec["readiness"]["ready"] is True
        assert spec["progress"]["plan"] == {"done": 0, "total": 2}

    def test_ticking_a_step_is_logged_and_undoable(self, setup):
        user, _, _, project, token = setup
        task = TaskFactory(project=project, plan=[{"text": "Write it", "done": False}])

        call(user, token, "acta_task_save", slug=task.slug, plan=[{"text": "Write it", "done": True}])

        task.refresh_from_db()
        assert task.plan == [{"text": "Write it", "done": True}]
        event = ActivityLog.objects.get(event_type="task.updated", target_id=task.id)
        assert event.payload["changes"]["plan"]["old"] == [{"text": "Write it", "done": False}]

        session = AgentSession.objects.get(user=user)
        revert_session(session, user)
        task.refresh_from_db()
        assert task.plan == [{"text": "Write it", "done": False}]

    def test_a_malformed_plan_is_refused(self, setup):
        user, _, _, project, token = setup
        task = TaskFactory(project=project)
        with pytest.raises(ValueError, match="plan"):
            call(user, token, "acta_task_save", slug=task.slug, plan="do it")

    def test_readiness_names_what_is_missing(self, setup):
        _, _, _, project, _ = setup
        task = TaskFactory(project=project, description="", size=13)
        result = readiness(task)
        assert result["ready"] is False
        assert any(line.startswith("description") for line in result["missing"])
        assert any(line.startswith("done_criteria") for line in result["missing"])
        assert any("too big" in line for line in result["missing"])

    def test_definition_of_done_is_set_through_acta_project(self, setup):
        user, _, _, project, token = setup
        call(user, token, "acta_project", action="update", project="ACTA", definition_of_done="- reviewed")
        project.refresh_from_db()
        assert project.definition_of_done == "- reviewed"
        assert call(user, token, "acta_get", ref="ACTA")["definition_of_done"] == "- reviewed"


@pytest.mark.django_db
class TestEpicContext:
    def test_a_subtask_of_an_epic_brings_the_epics_goal_decisions_and_siblings(self, setup):
        user, colleague, ws, project, token = setup
        epic = TaskFactory(
            project=project,
            kind=Task.KIND_EPIC,
            title="Exports",
            description="People can take their data out.",
            done_criteria=[{"text": "CSV and JSON", "done": False}],
        )
        done = TaskFactory(project=project, epic=epic, status=Task.STATUS_DONE, title="CSV")
        TaskFactory(project=project, epic=epic, title="JSON")
        mine = TaskFactory(project=project, epic=epic, title="Button")
        AgentSession.objects.create(user=user, task=done, summary="Added the CSV view and its tests.")
        AgentDecision.objects.create(
            workspace=ws,
            task=epic,
            asked_by=user,
            addressed_to=colleague,
            question="Semicolons or commas?",
            answer="Commas",
            status=AgentDecision.STATUS_ANSWERED,
        )

        context = call(user, token, "acta_get", ref=mine.slug)["epic_context"]

        assert context["epic"] == epic.slug
        assert context["goal"] == "People can take their data out."
        assert [row["title"] for row in context["done_siblings"]] == ["CSV"]
        assert context["done_siblings"][0]["agent_summary"].startswith("Added the CSV view")
        assert [row["title"] for row in context["open_siblings"]] == ["JSON"]
        assert context["decisions"][0]["answer"] == "Commas"

    def test_a_task_outside_any_epic_has_no_epic_context(self, setup):
        user, _, _, project, token = setup
        task = TaskFactory(project=project)
        assert "epic_context" not in call(user, token, "acta_get", ref=task.slug)


@pytest.mark.django_db
def test_the_task_rail_shows_the_spec(setup):
    user, _, _, project, _ = setup
    task = TaskFactory(project=project, done_criteria=[{"text": "Opens in Excel", "done": True}])
    client = Client()
    client.force_login(user)
    response = client.get(
        reverse(
            "web:task_agent_work_fragment",
            kwargs={"slug_prefix": project.slug_prefix, "number": task.number},
        ),
    )
    assert response.status_code == 200
    assert "Opens in Excel" in response.content.decode()
