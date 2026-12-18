"""Pulse, milestone and epic briefs, and the prompts built on them (ADR 0046)."""

import datetime

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import pytest

from apps.accounts.models import ApiToken
from apps.accounts.tests.factories import UserFactory
from apps.agents.models import AgentProposal, AgentSession
from apps.agents.services import finalize_scope
from apps.mcp.context import mcp_request_scope
from apps.mcp.prompts import get_prompt
from apps.mcp.tools import CALLABLES
from apps.milestones.tests.factories import MilestoneFactory
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.models import WorkspaceMember
from apps.workspaces.tests.factories import WorkspaceFactory


@pytest.fixture(autouse=True)
def _clear_cache():
    """Rate limits and milestone warnings live in the cache; keep tests apart."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def setup(db):
    """A member with a token in a workspace with one project."""
    user = UserFactory(username="vox")
    ws = WorkspaceFactory(slug="team")
    WorkspaceMember.objects.create(user=user, workspace=ws)
    project = ProjectFactory(workspace=ws, slug_prefix="ACTA")
    token, _ = ApiToken.generate(user=user, name="Claude Code")
    return user, ws, project, token


def call(user, token, tool, **arguments):
    """Call a catalogue tool inside an MCP scope, the way the transports do."""
    with mcp_request_scope(client=token.name, user=user, token=token, connection="c1") as scope:
        result = CALLABLES[tool](user, arguments)
        finalize_scope(scope)
    return result


def _late_milestone(project, days=-2):
    """Return a milestone past its date with open, blocked and done work."""
    milestone = MilestoneFactory(
        workspace=project.workspace,
        projects=[project],
        name="Beta",
        target_date=timezone.localdate() + datetime.timedelta(days=days),
    )
    blocker = TaskFactory(project=project, milestone=milestone, status=Task.STATUS_TODO, title="Schema", size=3)
    blocked = TaskFactory(project=project, milestone=milestone, status=Task.STATUS_TODO, title="API", size=5)
    blocked.blocked_by.add(blocker)
    TaskFactory(project=project, milestone=milestone, status=Task.STATUS_DONE, title="Login page")
    return milestone, blocker, blocked


@pytest.mark.django_db
class TestPulse:
    def test_pulse_brings_moved_stuck_milestones_agents_and_waiting(self, setup):
        user, ws, project, token = setup
        _late_milestone(project)
        call(user, token, "acta_task_save", project="ACTA", title="New thing")
        stalled = TaskFactory(project=project, status=Task.STATUS_IN_PROGRESS, title="Forgotten")
        Task.objects.filter(pk=stalled.pk).update(updated_at=timezone.now() - datetime.timedelta(days=9))
        AgentProposal.objects.create(workspace=ws, proposed_by=user, addressed_to=user, title="Re-plan", items=[])

        result = call(user, token, "acta_activity", pulse=True, project="ACTA")

        assert result["period"] == "week"
        assert [row["title"] for row in result["moved"]["created"]] == ["New thing"]
        assert [row["title"] for row in result["stuck"]["stalled"]] == ["Forgotten"]
        assert [row["title"] for row in result["stuck"]["blocked"]] == ["API"]
        assert result["milestones"][0]["reason"] == "overdue"
        assert result["agents"]["sessions"] == 1
        assert result["agents"]["work"][0]["changes"] >= 1
        assert result["waiting"]["proposals"][0]["title"] == "Re-plan"

    def test_pulse_query_count_does_not_grow_with_sessions(self, setup):
        user, ws, project, token = setup

        def count():
            with CaptureQueriesContext(connection) as ctx:
                call(user, token, "acta_activity", pulse=True, workspace="team", period="day")
            return len(ctx.captured_queries)

        for index in range(2):
            AgentSession.objects.create(user=user, workspace=ws, title=f"s{index}")
        few = count()
        for index in range(6):
            AgentSession.objects.create(user=user, workspace=ws, title=f"t{index}")
        assert count() == few

    def test_pulse_needs_a_scope(self, setup):
        user, _, _, token = setup
        with pytest.raises(ValueError, match="project"):
            call(user, token, "acta_activity", pulse=True)


@pytest.mark.django_db
class TestBriefs:
    def test_milestone_brief_lists_what_is_left_and_what_blocks_it(self, setup):
        user, _, project, token = setup
        milestone, blocker, blocked = _late_milestone(project)

        brief = call(user, token, "acta_get", ref=f"milestone:{milestone.id}", view="brief")

        assert brief["view"] == "brief"
        assert brief["open_count"] == 2
        assert brief["open_points"] == 8
        assert brief["blocked"] == [blocked.slug]
        assert brief["done_count"] == 1
        assert brief["warning"]["reason"] == "overdue"

    def test_release_notes_bring_done_work_with_agent_summaries(self, setup):
        user, _, project, token = setup
        milestone, _, _ = _late_milestone(project)
        done = Task.objects.get(title="Login page")
        AgentSession.objects.create(user=user, task=done, summary="Rebuilt the login page with SSO.")

        notes = call(user, token, "acta_get", ref=f"milestone:{milestone.id}", view="release_notes")

        (row,) = notes["done"]
        assert row["title"] == "Login page"
        assert row["agent_summary"] == "Rebuilt the login page with SSO."

    def test_epic_review_flags_a_goal_no_task_covers(self, setup):
        user, _, project, token = setup
        epic = TaskFactory(
            project=project,
            kind=Task.KIND_EPIC,
            description="Ship exports with tests and a migration.",
        )
        TaskFactory(project=project, epic=epic, title="Write the tests for CSV")

        review = call(user, token, "acta_get", ref=epic.slug, view="review")

        assert review["gap_signals"]["tests"] == {"in_goal": True, "covered_by_a_task": True}
        assert review["gap_signals"]["migration"] == {"in_goal": True, "covered_by_a_task": False}
        assert len(review["without_done_criteria"]) == 1

    def test_a_view_for_the_wrong_kind_is_refused(self, setup):
        user, _, project, token = setup
        task = TaskFactory(project=project)
        with pytest.raises(ValueError, match="milestone"):
            call(user, token, "acta_get", ref=task.slug, view="brief")
        with pytest.raises(ValueError, match="not an epic"):
            call(user, token, "acta_get", ref=task.slug, view="review")


@pytest.mark.django_db
class TestPrompts:
    def test_pulse_prompt_embeds_the_digest(self, setup):
        user, _, project, _ = setup
        _late_milestone(project)
        text = get_prompt(user, "pulse", {"scope": "acta", "period": "day"}).messages[0].content.text
        assert '"scope": "ACTA"' in text
        assert "what agents did" in text

    def test_milestone_prompt_takes_a_name(self, setup):
        user, _, project, _ = setup
        _late_milestone(project)
        text = get_prompt(user, "milestone", {"milestone": "beta"}).messages[0].content.text
        assert '"name": "Beta"' in text
        assert "acta_proposal" in text

    def test_release_notes_and_epic_review_prompts(self, setup):
        user, _, project, _ = setup
        milestone, _, _ = _late_milestone(project)
        epic = TaskFactory(project=project, kind=Task.KIND_EPIC)
        assert (
            "Keep a Changelog"
            in get_prompt(user, "release-notes", {"milestone": str(milestone.id)}).messages[0].content.text
        )
        assert "gap_signals" in get_prompt(user, "epic-review", {"epic": epic.slug}).messages[0].content.text

    def test_plan_from_spec_goes_through_a_proposal(self, setup):
        user, _, _, _ = setup
        text = get_prompt(user, "plan-from-spec", {"project": "ACTA", "spec": "Exports"}).messages[0].content.text
        assert "acta_proposal action=create" in text
        assert '"$0"' in text

    def test_an_unknown_milestone_name_is_reported(self, setup):
        user, _, _, _ = setup
        with pytest.raises(ValueError, match="No open milestone"):
            get_prompt(user, "milestone", {"milestone": "nothing like it"})
