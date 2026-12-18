"""Proposal mode: an agent proposes task changes, a person applies them (ADR 0046)."""

from django.core.cache import cache

import pytest

from apps.accounts.models import ApiToken
from apps.accounts.tests.factories import UserFactory
from apps.agents.models import AgentProposal, AgentSession
from apps.agents.services import finalize_scope
from apps.agents.undo import revert_session
from apps.mcp.context import mcp_request_scope
from apps.mcp.tools import CALLABLES
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.models import WorkspaceMember
from apps.workspaces.tests.factories import WorkspaceFactory


@pytest.fixture(autouse=True)
def _clear_cache():
    """The MCP rate limiter and warnings count in the cache; keep tests apart."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def setup(db):
    """An agent's owner, a lead who reviews, one project with two tasks."""
    user = UserFactory(username="vox")
    lead = UserFactory(username="kate")
    ws = WorkspaceFactory(slug="team")
    WorkspaceMember.objects.create(user=user, workspace=ws)
    WorkspaceMember.objects.create(user=lead, workspace=ws)
    project = ProjectFactory(workspace=ws, slug_prefix="ACTA")
    first = TaskFactory(project=project, title="First", priority=3)
    second = TaskFactory(project=project, title="Second", priority=3)
    token, _ = ApiToken.generate(user=user, name="Claude Code")
    lead_token, _ = ApiToken.generate(user=lead, name="Claude Desktop")
    return user, lead, project, first, second, token, lead_token


def call(user, token, tool, connection="c1", **arguments):
    """Call a catalogue tool inside an MCP scope, the way the transports do."""
    with mcp_request_scope(client=token.name, user=user, token=token, connection=connection) as scope:
        result = CALLABLES[tool](user, arguments)
        finalize_scope(scope)
    return result


def _propose(setup, **extra):
    """File the standard two-change proposal for the lead."""
    user, _, _, first, second, token, _ = setup
    return call(
        user,
        token,
        "acta_proposal",
        action="create",
        title="Raise the priority of the login work",
        summary="Both block the release.",
        to="kate",
        items=[
            {"slug": first.slug, "priority": 1},
            {"slug": second.slug, "priority": 2, "comment": "Raised for the release"},
        ],
        **extra,
    )


@pytest.mark.django_db
class TestPropose:
    def test_a_proposal_changes_nothing_and_shows_the_diff(self, setup):
        _, _, _, first, _, _, _ = setup
        result = _propose(setup)
        first.refresh_from_db()
        assert first.priority == 3
        assert result["status"] == "open"
        assert result["to"] == "kate"
        assert result["items"][0]["before"] == {"priority": 3}
        assert result["items"][0]["after"] == {"priority": 1}
        assert result["items"][1]["comment"] == "Raised for the release"

    def test_the_reviewer_sees_it_in_their_next_chat(self, setup):
        _, lead, _, _, _, _, lead_token = setup
        _propose(setup)
        context = call(lead, lead_token, "acta_context", connection="c2")
        (row,) = context["proposals_for_you"]
        assert row["title"] == "Raise the priority of the login work"
        assert row["counts"] == {"pending": 2}

    def test_a_change_that_changes_nothing_is_refused(self, setup):
        user, _, _, first, _, token, _ = setup
        with pytest.raises(ValueError, match="changes nothing"):
            call(
                user, token, "acta_proposal", action="create", title="Noop", items=[{"slug": first.slug, "priority": 3}]
            )

    def test_an_unknown_field_is_refused(self, setup):
        user, _, _, first, _, token, _ = setup
        with pytest.raises(ValueError, match="does not take"):
            call(user, token, "acta_proposal", action="create", title="X", items=[{"slug": first.slug, "colour": 1}])


@pytest.mark.django_db
class TestApply:
    def test_apply_part_rejects_the_rest_and_logs_under_the_reviewer(self, setup):
        _, lead, _, first, second, _, lead_token = setup
        proposal_id = _propose(setup)["id"]

        result = call(lead, lead_token, "acta_proposal", connection="c2", action="apply", id=proposal_id, items=[0])

        first.refresh_from_db()
        second.refresh_from_db()
        assert first.priority == 1
        assert second.priority == 3
        assert result["applied"] == [{"index": 0, "slug": first.slug}]
        assert result["rejected"] == [1]
        proposal = AgentProposal.objects.get(pk=proposal_id)
        assert proposal.status == AgentProposal.STATUS_PARTIAL
        assert proposal.decided_by == lead
        session = AgentSession.objects.get(user=lead)
        assert session.activity.filter(target_id=first.id).exists()

    def test_a_field_changed_since_is_a_conflict_until_forced(self, setup):
        _, lead, _, first, _, _, lead_token = setup
        proposal_id = _propose(setup)["id"]
        first.priority = 4
        first.save()

        result = call(lead, lead_token, "acta_proposal", connection="c2", action="apply", id=proposal_id)
        assert result["applied"] == []
        assert result["conflicts"][0]["field"] == "priority"
        assert result["conflicts"][0]["now"] == 4

        call(lead, lead_token, "acta_proposal", connection="c2", action="apply", id=proposal_id, force=True)
        first.refresh_from_db()
        assert first.priority == 1

    def test_a_refused_item_rolls_back_the_batch(self, setup):
        user, lead, _, first, _, token, lead_token = setup
        proposal_id = call(
            user,
            token,
            "acta_proposal",
            action="create",
            title="Two changes",
            items=[
                {"slug": first.slug, "priority": 1},
                {"project": "ACTA", "title": "Owned by a stranger", "assignee": "kate"},
            ],
        )["id"]
        WorkspaceMember.objects.filter(user=lead).delete()

        with pytest.raises(ValueError, match="Item 1"):
            call(user, token, "acta_proposal", action="apply", id=proposal_id)
        first.refresh_from_db()
        assert first.priority == 3
        assert AgentProposal.objects.get(pk=proposal_id).status == AgentProposal.STATUS_OPEN

    def test_an_epic_from_a_spec_links_new_tasks_to_the_new_epic(self, setup):
        user, _, _, _, _, token, _ = setup
        proposal_id = call(
            user,
            token,
            "acta_proposal",
            action="create",
            title="Exports epic",
            items=[
                {"project": "ACTA", "title": "Exports", "kind": "epic", "done_criteria": ["CSV and JSON"]},
                {"project": "ACTA", "title": "CSV export", "epic": "$0"},
                {"project": "ACTA", "title": "JSON export", "epic": "$0", "link": [{"kind": "related", "slug": "$1"}]},
            ],
        )["id"]

        call(user, token, "acta_proposal", action="apply", id=proposal_id)

        epic = Task.objects.get(title="Exports")
        assert epic.kind == Task.KIND_EPIC
        assert set(Task.objects.filter(epic=epic).values_list("title", flat=True)) == {"CSV export", "JSON export"}
        assert Task.objects.get(title="JSON export").related.filter(title="CSV export").exists()

    def test_a_reference_forward_is_refused(self, setup):
        user, _, _, _, _, token, _ = setup
        with pytest.raises(ValueError, match="earlier item"):
            call(
                user,
                token,
                "acta_proposal",
                action="create",
                title="Bad",
                items=[{"project": "ACTA", "title": "A", "epic": "$1"}, {"project": "ACTA", "title": "B"}],
            )

    def test_an_applied_proposal_is_undone_with_the_reviewers_session(self, setup):
        _, lead, _, first, _, _, lead_token = setup
        proposal_id = _propose(setup)["id"]
        call(lead, lead_token, "acta_proposal", connection="c2", action="apply", id=proposal_id)
        revert_session(AgentSession.objects.get(user=lead), lead)
        first.refresh_from_db()
        assert first.priority == 3


@pytest.mark.django_db
class TestDecide:
    def test_a_stranger_cannot_apply(self, setup):
        _, _, project, _, _, _, _ = setup
        stranger = UserFactory(username="eve")
        WorkspaceMember.objects.create(user=stranger, workspace=project.workspace)
        token, _ = ApiToken.generate(user=stranger, name="t")
        proposal_id = _propose(setup)["id"]
        with pytest.raises(ValueError, match="Only the reviewer"):
            call(stranger, token, "acta_proposal", connection="c3", action="apply", id=proposal_id)

    def test_reject_and_withdraw(self, setup):
        user, lead, _, _, _, token, lead_token = setup
        first_id = _propose(setup)["id"]
        rejected = call(
            lead, lead_token, "acta_proposal", connection="c2", action="reject", id=first_id, note="Not now"
        )
        assert rejected["status"] == "rejected"
        assert rejected["note"] == "Not now"
        second_id = _propose(setup)["id"]
        with pytest.raises(ValueError, match="withdraw"):
            call(lead, lead_token, "acta_proposal", connection="c2", action="withdraw", id=second_id)
        assert call(user, token, "acta_proposal", action="withdraw", id=second_id)["status"] == "withdrawn"
        with pytest.raises(ValueError, match="not open"):
            call(user, token, "acta_proposal", action="apply", id=second_id)

    def test_the_proposer_reads_the_outcome_in_its_session_log(self, setup):
        user, lead, _, _, _, token, lead_token = setup
        proposal_id = _propose(setup)["id"]
        call(lead, lead_token, "acta_proposal", connection="c2", action="reject", id=proposal_id, note="Later")
        log = call(user, token, "acta_session", action="check")["log"]
        assert any("rejected by kate: Later" in line["text"] for line in log)

    def test_list_shows_proposals_for_and_by_me(self, setup):
        user, lead, _, _, _, token, lead_token = setup
        _propose(setup)
        assert len(call(user, token, "acta_proposal", action="list")) == 1
        assert len(call(lead, lead_token, "acta_proposal", connection="c2", action="list")) == 1
