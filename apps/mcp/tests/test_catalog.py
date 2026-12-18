"""Tests for the MCP 2.0 catalogue (docs/decisions/0044-mcp-2.md).

The per-field rules (validation, events, notifications) are covered by
the suites of the handlers this catalogue delegates to. These tests pin
what is new: the catalogue's size, the routing of a reference, the
one-call task write, the guards on the multi-action tools, the insight
tools, and that an agent's writes are marked as such in the log.
"""

import datetime
import json

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import pytest

from apps.accounts.models import ApiToken
from apps.accounts.tests.factories import UserFactory
from apps.activity.models import ActivityLog
from apps.comments.models import Comment
from apps.labels.tests.factories import LabelFactory
from apps.mcp.context import mcp_request_scope
from apps.mcp.tools import CALLABLES, TOOLS
from apps.mcp.tools.catalog import parse_ref
from apps.milestones.models import Milestone
from apps.projects.models import ProjectUpdate
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.models import WorkspaceMember
from apps.workspaces.tests.factories import WorkspaceFactory


def call(tool, user, **arguments):
    """Call a catalogue tool the way the transports do, minus the wire."""
    return CALLABLES[tool](user, arguments)


@pytest.fixture
def setup(db):
    """A member and a colleague in one workspace with two projects."""
    user = UserFactory(username="vox")
    colleague = UserFactory(username="kate")
    ws = WorkspaceFactory(slug="team")
    WorkspaceMember.objects.create(user=user, workspace=ws)
    WorkspaceMember.objects.create(user=colleague, workspace=ws)
    acta = ProjectFactory(workspace=ws, slug_prefix="ACTA", description="The tracker itself\nMore detail.")
    web = ProjectFactory(workspace=ws, slug_prefix="WEB")
    return user, colleague, ws, acta, web


class TestCatalogue:
    def test_the_catalogue_stays_small(self):
        """The reason for the rewrite: every listed byte is paid in every chat.

        Phase 3 added ``acta_proposal`` and the MCP Apps links; the budget
        grew by what they cost and no more (ADR 0046).
        """
        size = sum(len(json.dumps(tool.model_dump(exclude_none=True, by_alias=True))) for tool in TOOLS)
        assert len(TOOLS) <= 15
        assert size < 17500

    def test_every_tool_says_whether_it_writes(self):
        for tool in TOOLS:
            assert tool.annotations is not None
            assert tool.annotations.readOnlyHint is not None, tool.name

    def test_every_listed_tool_is_callable(self):
        assert {tool.name for tool in TOOLS} <= set(CALLABLES)

    def test_the_first_catalogue_names_are_gone(self):
        assert "acta_task_create" not in CALLABLES
        assert "acta_tasks_list" not in CALLABLES
        assert set(CALLABLES) == {tool.name for tool in TOOLS}


class TestParseRef:
    @pytest.mark.parametrize(
        ("ref", "expected"),
        [
            ("ACTA-128", ("task", "ACTA-128")),
            ("acta-7", ("task", "ACTA-7")),
            ("ACTA", ("project", "ACTA")),
            ("milestone:12", ("milestone", 12)),
            ("M12", ("milestone", 12)),
            ("https://actaspace.com/team/projects/ACTA/128/", ("task", "team/ACTA-128")),
            ("https://actaspace.com/team/projects/ACTA/", ("project", "team/ACTA")),
            ("https://actaspace.com/team/projects/ACTA/board/", ("project", "team/ACTA")),
            ("team/ser-2", ("task", "team/SER-2")),
            ("team/SER", ("project", "team/SER")),
            ("https://actaspace.com/team/milestones/5/", ("milestone", 5)),
        ],
    )
    def test_references_a_person_pastes(self, ref, expected):
        assert parse_ref(ref) == expected

    def test_nonsense_is_refused(self):
        with pytest.raises(ValueError, match="Cannot tell"):
            parse_ref("what is this")


@pytest.mark.django_db
class TestContext:
    def test_lists_workspaces_with_projects(self, setup):
        user, _, _, _, _ = setup
        result = call("acta_context", user)
        assert result["you"]["username"] == "vox"
        (ws,) = result["workspaces"]
        prefixes = {p["prefix"]: p for p in ws["projects"]}
        assert set(prefixes) == {"ACTA", "WEB"}
        assert prefixes["ACTA"]["about"] == "The tracker itself"
        assert "members" not in ws

    def test_one_workspace_brings_what_filling_a_task_needs(self, setup):
        user, _, ws, acta, _ = setup
        LabelFactory(workspace=ws, name="bug")
        milestone = Milestone.objects.create(workspace=ws, name="GA", target_date=timezone.localdate())
        milestone.projects.set([acta])
        (row,) = call("acta_context", user, workspace="team")["workspaces"]
        members = {m["username"]: m["is_you"] for m in row["members"]}
        assert members["vox"] is True
        assert members["kate"] is False
        assert [label["name"] for label in row["labels"]] == ["bug"]
        assert [m["name"] for m in row["milestones"]] == ["GA"]

    def test_a_workspace_you_are_not_in_is_refused(self, setup):
        user, *_ = setup
        WorkspaceFactory(slug="other")
        with pytest.raises(ValueError, match="not found"):
            call("acta_context", user, workspace="other")


@pytest.mark.django_db
class TestGet:
    def test_task_by_key_and_by_url(self, setup):
        user, _, _, acta, _ = setup
        task = TaskFactory(project=acta, title="Find me")
        by_key = call("acta_get", user, ref=task.slug)
        by_url = call("acta_get", user, ref=f"https://example.com/team/projects/ACTA/{task.number}/")
        assert by_key["type"] == by_url["type"] == "task"
        assert by_key["title"] == by_url["title"] == "Find me"

    def test_task_activity_is_trimmed_to_the_latest(self, setup):
        user, _, _, acta, _ = setup
        slug = call("acta_task_save", user, project="ACTA", title="Busy")["slug"]
        for priority in (1, 2, 3, 4, 1):
            call("acta_task_save", user, slug=slug, priority=priority)
        full = call("acta_get", user, ref=slug, activity_limit=None)
        short = call("acta_get", user, ref=slug, activity_limit=2)
        assert len(short["activity"]) == 2
        assert short["activity_omitted"] == len(full["activity"]) - 2
        assert short["activity"] == full["activity"][-2:]

    def test_project_brings_updates_and_open_milestones(self, setup):
        user, _, ws, acta, _ = setup
        ProjectUpdate.objects.create(project=acta, author=user, health="on_track", body="Fine")
        milestone = Milestone.objects.create(workspace=ws, name="GA", target_date=timezone.localdate())
        milestone.projects.set([acta])
        result = call("acta_get", user, ref="ACTA")
        assert result["type"] == "project"
        assert [u["body"] for u in result["updates"]] == ["Fine"]
        assert [m["name"] for m in result["milestones"]] == ["GA"]

    def test_milestone(self, setup):
        user, _, ws, acta, _ = setup
        milestone = Milestone.objects.create(workspace=ws, name="GA", target_date=timezone.localdate())
        milestone.projects.set([acta])
        result = call("acta_get", user, ref=f"milestone:{milestone.id}")
        assert result["type"] == "milestone"
        assert result["name"] == "GA"

    def test_activity_limit_is_for_tasks_only(self, setup):
        user, *_ = setup
        with pytest.raises(ValueError, match="does not take activity_limit"):
            call("acta_get", user, ref="ACTA", activity_limit=5)


@pytest.mark.django_db
class TestSearch:
    def test_tasks_by_workspace_milestone_and_label(self, setup):
        user, _, ws, acta, web = setup
        milestone = Milestone.objects.create(workspace=ws, name="GA", target_date=timezone.localdate())
        milestone.projects.set([acta])
        inside = TaskFactory(project=acta, milestone=milestone)
        TaskFactory(project=acta)
        labelled = TaskFactory(project=web)
        labelled.labels.add(LabelFactory(workspace=ws, name="Bug"))
        other_ws = ProjectFactory(slug_prefix="OUT")
        WorkspaceMember.objects.create(user=user, workspace=other_ws.workspace)
        TaskFactory(project=other_ws)

        assert len(call("acta_search", user, workspace="team")) == 3
        assert [r["slug"] for r in call("acta_search", user, milestone=milestone.id)] == [inside.slug]
        assert [r["slug"] for r in call("acta_search", user, label="bug")] == [labelled.slug]

    def test_similar_to_says_when_the_check_could_not_run(self, setup):
        user, *_ = setup
        result = call("acta_search", user, similar_to="Migrate the database", workspace="team")
        assert result["matches"] == []
        assert "note" in result

    def test_comments_and_milestones(self, setup):
        user, _, ws, acta, _ = setup
        task = TaskFactory(project=acta)
        Comment.objects.create(task=task, author=user, body="Looks risky")
        Milestone.objects.create(workspace=ws, name="GA", target_date=timezone.localdate()).projects.set([acta])
        assert [c["body"] for c in call("acta_search", user, entity="comments", q="risky")] == ["Looks risky"]
        assert [m["name"] for m in call("acta_search", user, entity="milestones", project="ACTA")] == ["GA"]

    def test_a_filter_the_entity_does_not_have_is_refused(self, setup):
        """Silently ignoring ``author`` on tasks would answer an unfiltered list."""
        user, *_ = setup
        with pytest.raises(ValueError, match="does not take author"):
            call("acta_search", user, author="kate")

    def test_query_count_does_not_grow_with_rows(self, setup):
        user, _, _, acta, _ = setup
        TaskFactory.create_batch(3, project=acta)
        with CaptureQueriesContext(connection) as few:
            call("acta_search", user, project="ACTA")
        TaskFactory.create_batch(12, project=acta)
        with CaptureQueriesContext(connection) as many:
            call("acta_search", user, project="ACTA")
        assert len(many.captured_queries) == len(few.captured_queries)


@pytest.mark.django_db
class TestTaskSave:
    def test_create_with_links_labels_and_a_comment_in_one_call(self, setup):
        user, _, _, acta, _ = setup
        other = TaskFactory(project=acta)
        result = call(
            "acta_task_save",
            user,
            project="ACTA",
            title="New",
            assignee="me",
            priority=2,
            size=3,
            labels=["api"],
            link=[{"kind": "blocks", "slug": other.slug}],
            comment="Filed from the spec review",
        )
        task = Task.objects.get(project=acta, title="New")
        assert result["assignee_username"] == "vox"
        assert [label["name"] for label in result["labels"]] == ["api"]
        assert list(task.blocks.all()) == [other]
        assert Comment.objects.get(id=result["comment_id"]).body == "Filed from the spec review"

    def test_a_refused_link_rolls_back_the_new_task(self, setup):
        user, *_ = setup
        with pytest.raises(ValueError):
            call("acta_task_save", user, project="ACTA", title="Orphan", link=[{"kind": "blocks", "slug": "ACTA-999"}])
        assert not Task.objects.filter(title="Orphan").exists()

    def test_update_fields_milestone_and_note(self, setup):
        user, _, ws, acta, _ = setup
        task = TaskFactory(project=acta)
        milestone = Milestone.objects.create(workspace=ws, name="GA", target_date=timezone.localdate())
        milestone.projects.set([acta])
        result = call(
            "acta_task_save",
            user,
            slug=task.slug,
            status="in-progress",
            milestone=milestone.id,
            comment="Picked up",
        )
        assert result["status"] == "in-progress"
        assert result["milestone_id"] == milestone.id
        assert task.comments.get().body == "Picked up"

    def test_moving_projects_returns_the_new_key(self, setup):
        user, _, _, acta, web = setup
        task = TaskFactory(project=acta)
        result = call("acta_task_save", user, slug=task.slug, project="WEB", comment="Belongs to the site")
        assert result["slug"].startswith("WEB-")
        assert Comment.objects.get(id=result["comment_id"]).task.project == web

    def test_archive_and_restore(self, setup):
        user, _, _, acta, _ = setup
        task = TaskFactory(project=acta)
        call("acta_task_save", user, slug=task.slug, archived=True)
        task.refresh_from_db()
        assert task.archived_at is not None
        call("acta_task_save", user, slug=task.slug, archived=False)
        task.refresh_from_db()
        assert task.archived_at is None
        events = list(
            ActivityLog.objects.filter(target_id=task.id, event_type__in=["task.archived", "task.unarchived"])
            .order_by("created_at", "id")
            .values_list("event_type", flat=True),
        )
        assert events == ["task.archived", "task.unarchived"]

    def test_kind_change_is_a_dry_run_until_confirmed(self, setup):
        user, _, _, acta, _ = setup
        task = TaskFactory(project=acta)
        dry = call("acta_task_save", user, slug=task.slug, kind="epic")
        assert dry["would"]["become"] == "epic"
        task.refresh_from_db()
        assert task.kind == Task.KIND_TASK
        call("acta_task_save", user, slug=task.slug, kind="epic", confirm=True)
        task.refresh_from_db()
        assert task.kind == Task.KIND_EPIC

    def test_kind_change_does_not_ride_with_other_fields(self, setup):
        user, _, _, acta, _ = setup
        task = TaskFactory(project=acta)
        with pytest.raises(ValueError, match="does not take title"):
            call("acta_task_save", user, slug=task.slug, kind="epic", title="Renamed")

    def test_an_empty_update_is_refused(self, setup):
        user, _, _, acta, _ = setup
        task = TaskFactory(project=acta)
        with pytest.raises(ValueError, match="Nothing to change"):
            call("acta_task_save", user, slug=task.slug)

    def test_update_only_fields_are_refused_on_create(self, setup):
        user, *_ = setup
        with pytest.raises(ValueError, match="does not take archived"):
            call("acta_task_save", user, project="ACTA", title="X", archived=True)


@pytest.mark.django_db
class TestTasksBulk:
    def test_create_is_all_or_nothing(self, setup):
        user, *_ = setup
        with pytest.raises(ValueError, match="item 1"):
            call(
                "acta_tasks_bulk",
                user,
                action="create",
                items=[{"project": "ACTA", "title": "One"}, {"project": "NOPE", "title": "Two"}],
            )
        assert not Task.objects.filter(title="One").exists()

    def test_create_then_update(self, setup):
        user, *_ = setup
        created = call(
            "acta_tasks_bulk",
            user,
            action="create",
            items=[{"project": "ACTA", "title": "One"}, {"project": "WEB", "title": "Two"}],
        )
        assert created["count"] == 2
        slugs = [row["slug"] for row in created["created"]]
        updated = call(
            "acta_tasks_bulk",
            user,
            action="update",
            items=[{"slug": slug, "priority": 1} for slug in slugs],
        )
        assert {row["priority"] for row in updated["updated"]} == {1}

    def test_update_items_need_a_slug(self, setup):
        user, *_ = setup
        with pytest.raises(ValueError, match="no slug"):
            call("acta_tasks_bulk", user, action="update", items=[{"title": "x"}])

    def test_delete_is_a_dry_run_until_confirmed(self, setup):
        user, _, _, acta, _ = setup
        task = TaskFactory(project=acta)
        dry = call("acta_tasks_bulk", user, action="delete", slugs=[task.slug])
        assert [row["slug"] for row in dry["would_delete"]] == [task.slug]
        assert Task.objects.filter(pk=task.pk).exists()
        call("acta_tasks_bulk", user, action="delete", slugs=[task.slug], confirm=True)
        assert not Task.objects.filter(pk=task.pk).exists()

    def test_set_milestone_and_archive(self, setup):
        user, _, ws, acta, _ = setup
        tasks = TaskFactory.create_batch(2, project=acta)
        slugs = [task.slug for task in tasks]
        milestone = Milestone.objects.create(workspace=ws, name="GA", target_date=timezone.localdate())
        milestone.projects.set([acta])
        call("acta_tasks_bulk", user, action="set_milestone", slugs=slugs, milestone=milestone.id)
        assert milestone.tasks.count() == 2
        call("acta_tasks_bulk", user, action="archive", slugs=slugs)
        assert Task.objects.filter(pk__in=[t.pk for t in tasks], archived_at__isnull=False).count() == 2

    def test_unknown_action(self, setup):
        user, *_ = setup
        with pytest.raises(ValueError, match="'action' must be one of"):
            call("acta_tasks_bulk", user, action="explode", slugs=["ACTA-1"])


@pytest.mark.django_db
class TestObjectTools:
    def test_comment_lifecycle(self, setup):
        user, _, _, acta, _ = setup
        task = TaskFactory(project=acta)
        created = call("acta_comment", user, action="create", task=task.slug, body="First")
        call("acta_comment", user, action="update", id=created["id"], body="Edited")
        assert Comment.objects.get(id=created["id"]).body == "Edited"
        call("acta_comment", user, action="delete", id=created["id"])
        assert not Comment.objects.filter(id=created["id"]).exists()

    def test_comment_action_takes_only_its_fields(self, setup):
        user, *_ = setup
        with pytest.raises(ValueError, match="does not take body"):
            call("acta_comment", user, action="delete", id=1, body="x")

    def test_milestone_create_and_close(self, setup):
        user, *_ = setup
        created = call(
            "acta_milestone",
            user,
            action="create",
            name="Beta",
            target_date="2027-01-15",
            projects=["ACTA", "WEB"],
            owner="me",
        )
        assert created["owner_username"] == "vox"
        closed = call("acta_milestone", user, action="close", id=created["id"])
        assert closed["closed"] is True

    def test_project_post_update_and_update(self, setup):
        user, _, ws, acta, _ = setup
        WorkspaceMember.objects.filter(user=user, workspace=ws).update(role=WorkspaceMember.ADMIN)
        call("acta_project", user, action="post_update", project="ACTA", health="at_risk", body="Slipping")
        assert acta.updates.get().health == "at_risk"
        result = call("acta_project", user, action="update", project="ACTA", lead="me", description="New")
        assert result["lead_username"] == "vox"

    def test_label_and_group(self, setup):
        user, _, ws, _, _ = setup
        WorkspaceMember.objects.filter(user=user, workspace=ws).update(role=WorkspaceMember.ADMIN)
        call("acta_label", user, action="create_group", workspace="team", name="Type", exclusive=True)
        label = call("acta_label", user, action="create", workspace="team", name="Bug", color="#ff0000", group="Type")
        assert label["name"] == "Bug"


@pytest.mark.django_db
class TestInsights:
    def test_focus_ranks_overdue_work_with_its_reason(self, setup):
        user, _, _, acta, _ = setup
        today = timezone.localdate()
        late = TaskFactory(project=acta, assignee=user, due_date=today - datetime.timedelta(days=3))
        TaskFactory(project=acta, assignee=user, status=Task.STATUS_READY)
        result = call("acta_focus", user)
        assert result["open_tasks"] == 2
        top = result["do_first"][0]
        assert top["slug"] == late.slug
        assert any("overdue" in why for why in top["why"])
        assert len(result["pick_next"]) == 1

    def test_focus_for_a_colleague_and_not_a_stranger(self, setup):
        user, colleague, _, acta, _ = setup
        TaskFactory(project=acta, assignee=colleague)
        assert call("acta_focus", user, username="kate")["open_tasks"] == 1
        UserFactory(username="stranger")
        with pytest.raises(ValueError, match="not in a workspace"):
            call("acta_focus", user, username="stranger")

    def test_project_health(self, setup):
        user, _, ws, acta, _ = setup
        today = timezone.localdate()
        TaskFactory(project=acta, due_date=today - datetime.timedelta(days=1))
        TaskFactory(project=acta, status=Task.STATUS_DONE)
        milestone = Milestone.objects.create(workspace=ws, name="GA", target_date=today + datetime.timedelta(days=9))
        milestone.projects.set([acta])
        TaskFactory(project=acta, milestone=milestone)
        result = call("acta_project_health", user, project="ACTA")
        assert result["open"]["total"] == 2
        assert result["open"]["overdue"] == 1
        assert result["open"]["unassigned"] == 2
        assert set(result["flow"]) >= {"cycle_time_median_hours", "throughput_per_week"}
        (row,) = result["milestones"]
        assert row["name"] == "GA"
        assert row["forecast"]["reading"] in {"thin", "done", "never", "likely", "coin", "unlikely"}

    def test_project_health_needs_a_scope(self, setup):
        user, *_ = setup
        with pytest.raises(ValueError, match="Pass 'project'"):
            call("acta_project_health", user)

    def test_digest_groups_the_week(self, setup):
        user, _, _, acta, _ = setup
        created = call("acta_task_save", user, project="ACTA", title="Shipped")["slug"]
        call("acta_task_save", user, slug=created, status="done")
        moved = call("acta_task_save", user, project="ACTA", title="Moving")["slug"]
        call("acta_task_save", user, slug=moved, status="in-review", comment="Ready for eyes")
        result = call("acta_activity", user, summary=True, project="ACTA")
        assert {row["slug"] for row in result["created"]} == {created, moved}
        assert [row["slug"] for row in result["completed"]] == [created]
        assert [(row["slug"], row["to"]) for row in result["moved"]] == [(moved, "in-review")]
        assert [row["slug"] for row in result["discussed"]] == [moved]
        assert result["by_actor"] == {"vox": result["events"]}

    def test_digest_takes_only_digest_filters(self, setup):
        user, *_ = setup
        with pytest.raises(ValueError, match="does not take limit"):
            call("acta_activity", user, summary=True, limit=5)

    def test_digest_query_count_does_not_grow_with_tasks(self, setup):
        user, *_ = setup

        def digest_queries(n):
            for index in range(n):
                call("acta_task_save", user, project="ACTA", title=f"T{index}")
            with CaptureQueriesContext(connection) as ctx:
                call("acta_activity", user, summary=True)
            return len(ctx.captured_queries)

        assert digest_queries(2) == digest_queries(8)


@pytest.mark.django_db
class TestVia:
    def test_writes_from_an_agent_are_marked_with_the_client(self, setup):
        user, _, _, acta, _ = setup
        with mcp_request_scope(client="Claude Code"):
            slug = call("acta_task_save", user, project="ACTA", title="By agent")["slug"]
            call("acta_tasks_bulk", user, action="update", items=[{"slug": slug, "priority": 1}])
        rows = ActivityLog.objects.filter(project=acta)
        assert rows.count() >= 2
        assert set(rows.values_list("via", "client")) == {("mcp", "Claude Code")}

    def test_writes_outside_mcp_are_web(self, setup):
        user, _, _, acta, _ = setup
        call("acta_task_save", user, project="ACTA", title="By hand")
        assert set(ActivityLog.objects.filter(project=acta).values_list("via", "client")) == {("web", "")}

    def test_the_feed_badges_agent_rows(self, setup):
        from django.template.loader import render_to_string

        user, _, _, acta, _ = setup
        with mcp_request_scope(client="Claude Code"):
            call("acta_task_save", user, project="ACTA", title="By agent")
        call("acta_task_save", user, project="ACTA", title="By hand")
        agent, person = ActivityLog.objects.filter(event_type="task.created").order_by("id")
        context = {"status_labels": {}, "priority_labels": {}}
        assert "Claude Code" in render_to_string("web/projects/_activity_event.html", {**context, "event": agent})
        assert "lu-bot" not in render_to_string("web/projects/_activity_event.html", {**context, "event": person})

    def test_activity_filters_by_via(self, setup):
        user, *_ = setup
        call("acta_task_save", user, project="ACTA", title="By hand")
        with mcp_request_scope(client="Cursor"):
            call("acta_task_save", user, project="ACTA", title="By agent")
        rows = call("acta_activity", user, via="mcp")
        assert [row["client"] for row in rows] == ["Cursor"]
        assert call("acta_activity", user, summary=True)["by_via"] == {"web": 1, "mcp": 1}


@pytest.mark.django_db
class TestOverHttp:
    """The catalogue and the prompts through the real endpoint."""

    @pytest.fixture
    def token(self, setup):
        user = setup[0]
        _, plain = ApiToken.generate(user=user, name="Claude Desktop")
        return plain

    def _post(self, client, token, method, params=None):
        response = client.post(
            "/mcp/",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {token}",
        )
        return response.json()

    def test_a_tool_call_is_logged_as_the_token_client(self, client, token, setup):
        body = self._post(
            client,
            token,
            "tools/call",
            {"name": "acta_task_save", "arguments": {"project": "ACTA", "title": "Over the wire"}},
        )
        assert body["result"]["isError"] is False
        event = ActivityLog.objects.get(event_type="task.created")
        assert (event.via, event.client) == ("mcp", "Claude Desktop")

    def test_prompts_are_listed(self, client, token):
        body = self._post(client, token, "prompts/list")
        names = {prompt["name"] for prompt in body["result"]["prompts"]}
        assert {
            "standup",
            "start-task",
            "finish-task",
            "plan-from-spec",
            "triage",
            "pulse",
            "milestone",
            "release-notes",
            "epic-review",
            "update",
        } == names

    def test_start_task_embeds_the_task(self, client, token, setup):
        task = TaskFactory(project=setup[3], title="Wire the prompts")
        body = self._post(client, token, "prompts/get", {"name": "start-task", "arguments": {"task": task.slug}})
        text = body["result"]["messages"][0]["content"]["text"]
        assert "Wire the prompts" in text
        assert "acta_task_save" in text

    def test_a_missing_argument_is_an_invalid_params_error(self, client, token):
        body = self._post(client, token, "prompts/get", {"name": "triage", "arguments": {}})
        assert body["error"]["code"] == -32602
        assert "project" in body["error"]["message"]

    @pytest.mark.parametrize("name", ["standup", "plan-from-spec", "update", "triage"])
    def test_every_prompt_expands(self, client, token, name):
        body = self._post(client, token, "prompts/get", {"name": name, "arguments": {"project": "ACTA"}})
        assert body["result"]["messages"][0]["role"] == "user"

    def test_update_carries_the_changes_and_the_computed_health(self, client, token, setup):
        task = TaskFactory(project=setup[3], title="Ship the inbox")
        task.status = Task.STATUS_DONE
        task.save()
        body = self._post(client, token, "prompts/get", {"name": "update", "arguments": {"project": "ACTA"}})
        text = body["result"]["messages"][0]["content"]["text"]
        assert "Ship the inbox" in text
        assert 'health="on_track"' in text
        assert "action=post_update" in text

    def test_update_of_a_quiet_project_posts_nothing(self, client, token, setup):
        body = self._post(client, token, "prompts/get", {"name": "update", "arguments": {"project": "WEB"}})
        text = body["result"]["messages"][0]["content"]["text"]
        assert "Nothing happened" in text
        assert "post_update" not in text
