"""Tests for the MCP read-only tools.

Workspaces / projects / tasks listing. Each tool is called directly
via its dispatch callable (no MCP framework involved) so we test the
permission gates and shape of the payload without a stdio round-trip.
"""

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import pytest

from apps.accounts.tests.factories import UserFactory
from apps.labels.tests.factories import LabelFactory
from apps.mcp.tools import CALLABLES
from apps.mcp.tools._shared import resolve_project, resolve_task
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.models import WorkspaceMember
from apps.workspaces.tests.factories import WorkspaceFactory


@pytest.mark.django_db
class TestWorkspacesList:
    def test_returns_user_workspaces(self):
        user = UserFactory()
        ws1 = WorkspaceFactory(name="Beta")
        WorkspaceMember.objects.create(user=user, workspace=ws1)
        ws2 = WorkspaceFactory(name="Alpha")
        WorkspaceMember.objects.create(user=user, workspace=ws2)
        WorkspaceFactory(name="HiddenFromUser")  # user is NOT a member of this one

        result = CALLABLES["acta_workspaces_list"](user, {})
        names = {row["name"] for row in result}
        assert names == {"Alpha", "Beta"}
        assert "HiddenFromUser" not in names
        # Alphabetical order — Alpha before Beta.
        assert [row["name"] for row in result] == ["Alpha", "Beta"]


@pytest.mark.django_db
class TestProjectsList:
    def test_returns_user_accessible_projects(self):
        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        my_proj = ProjectFactory(workspace=ws, name="My Proj")
        ProjectFactory(name="Other Proj")  # different workspace

        result = CALLABLES["acta_projects_list"](user, {})
        slugs = {row["slug_prefix"] for row in result}
        assert my_proj.slug_prefix in slugs
        assert len(slugs) == 1

    def test_workspace_filter_scopes_results(self):
        user = UserFactory()
        ws_a = WorkspaceFactory()
        ws_b = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws_a)
        WorkspaceMember.objects.create(user=user, workspace=ws_b)
        ProjectFactory(workspace=ws_a, name="In A")
        ProjectFactory(workspace=ws_b, name="In B")

        result = CALLABLES["acta_projects_list"](user, {"workspace": ws_a.slug})
        assert [row["name"] for row in result] == ["In A"]

    def test_archived_excluded_by_default(self):
        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        ProjectFactory(workspace=ws, name="Active", archived=False)
        ProjectFactory(workspace=ws, name="Archived", archived=True)

        result = CALLABLES["acta_projects_list"](user, {})
        assert [row["name"] for row in result] == ["Active"]

        result_all = CALLABLES["acta_projects_list"](user, {"include_archived": True})
        names = {row["name"] for row in result_all}
        assert names == {"Active", "Archived"}


@pytest.mark.django_db
class TestTasksList:
    def test_filters_by_calling_user_memberships(self):
        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        my_proj = ProjectFactory(workspace=ws)
        mine = TaskFactory(project=my_proj, reporter=user, title="mine")
        TaskFactory(title="theirs")  # different workspace, no membership

        result = CALLABLES["acta_tasks_list"](user, {})
        titles = {row["title"] for row in result}
        assert "mine" in titles
        assert "theirs" not in titles
        assert mine.slug in {row["slug"] for row in result}

    def test_status_filter_string(self):
        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        p = ProjectFactory(workspace=ws)
        TaskFactory(project=p, reporter=user, status=Task.STATUS_TODO, title="todo")
        TaskFactory(project=p, reporter=user, status=Task.STATUS_DONE, title="done")

        result = CALLABLES["acta_tasks_list"](user, {"status": Task.STATUS_TODO})
        assert {row["title"] for row in result} == {"todo"}

    def test_status_filter_list(self):
        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        p = ProjectFactory(workspace=ws)
        TaskFactory(project=p, reporter=user, status=Task.STATUS_TODO, title="todo")
        TaskFactory(project=p, reporter=user, status=Task.STATUS_IN_PROGRESS, title="in-progress")
        TaskFactory(project=p, reporter=user, status=Task.STATUS_DONE, title="done")

        result = CALLABLES["acta_tasks_list"](user, {"status": [Task.STATUS_TODO, Task.STATUS_IN_PROGRESS]})
        assert {row["title"] for row in result} == {"todo", "in-progress"}

    def test_assignee_me_filter(self):
        user = UserFactory()
        other = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        WorkspaceMember.objects.create(user=other, workspace=ws)
        p = ProjectFactory(workspace=ws)
        TaskFactory(project=p, reporter=user, assignee=user, title="mine")
        TaskFactory(project=p, reporter=user, assignee=other, title="theirs")

        result = CALLABLES["acta_tasks_list"](user, {"assignee": "me"})
        assert {row["title"] for row in result} == {"mine"}

    def test_assignee_unassigned_filter(self):
        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        p = ProjectFactory(workspace=ws)
        TaskFactory(project=p, reporter=user, assignee=None, title="no one")
        TaskFactory(project=p, reporter=user, assignee=user, title="me")

        result = CALLABLES["acta_tasks_list"](user, {"assignee": "unassigned"})
        assert {row["title"] for row in result} == {"no one"}

    def test_project_filter_by_slug_prefix(self):
        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        a = ProjectFactory(workspace=ws, slug_prefix="AAA")
        b = ProjectFactory(workspace=ws, slug_prefix="BBB")
        TaskFactory(project=a, reporter=user, title="in-a")
        TaskFactory(project=b, reporter=user, title="in-b")

        result = CALLABLES["acta_tasks_list"](user, {"project": "AAA"})
        assert {row["title"] for row in result} == {"in-a"}

    def test_search_q_matches_title_or_description(self):
        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        p = ProjectFactory(workspace=ws)
        TaskFactory(project=p, reporter=user, title="needle here")
        TaskFactory(project=p, reporter=user, title="other", description="needle in body")
        TaskFactory(project=p, reporter=user, title="no match")

        result = CALLABLES["acta_tasks_list"](user, {"q": "needle"})
        titles = {row["title"] for row in result}
        assert titles == {"needle here", "other"}

    def test_archived_excluded_by_default(self):
        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        p = ProjectFactory(workspace=ws)
        TaskFactory(project=p, reporter=user, title="live")
        archived = TaskFactory(project=p, reporter=user, title="archived")
        archived.archived_at = timezone.now()
        archived.save(update_fields=["archived_at"])

        result = CALLABLES["acta_tasks_list"](user, {})
        assert {row["title"] for row in result} == {"live"}

        result_all = CALLABLES["acta_tasks_list"](user, {"include_archived": True})
        assert {row["title"] for row in result_all} == {"live", "archived"}

    def test_labels_in_payload(self):
        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        p = ProjectFactory(workspace=ws)
        backend = LabelFactory(workspace=ws, name="backend", color="#10b981")
        bug = LabelFactory(workspace=ws, name="bug", color="#f43f5e")
        task = TaskFactory(project=p, reporter=user)
        task.labels.add(backend, bug)

        result = CALLABLES["acta_tasks_list"](user, {})
        row = next(r for r in result if r["slug"] == task.slug)
        names = {lab["name"] for lab in row["labels"]}
        assert names == {"backend", "bug"}
        colors = {lab["color"] for lab in row["labels"]}
        assert colors == {"#10b981", "#f43f5e"}

    def test_limit_caps_at_200(self):
        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        p = ProjectFactory(workspace=ws)
        for i in range(5):
            TaskFactory(project=p, reporter=user, title=f"t{i}")

        result = CALLABLES["acta_tasks_list"](user, {"limit": 2})
        assert len(result) == 2

        result_huge = CALLABLES["acta_tasks_list"](user, {"limit": 9999})
        # 5 tasks total, limit capped at 200 internally; we only have 5.
        assert len(result_huge) == 5


@pytest.mark.django_db
class TestTaskGet:
    def _setup(self, user):
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        p = ProjectFactory(workspace=ws, slug_prefix="ACTA")
        return ws, p

    def test_returns_full_task_payload(self):
        user = UserFactory()
        ws, p = self._setup(user)
        task = TaskFactory(
            project=p,
            reporter=user,
            assignee=user,
            title="Add bulk archive cascade",
            description="Walk subtasks under the parent on archive.",
            status=Task.STATUS_IN_PROGRESS,
            priority=Task.HIGH,
        )
        backend = LabelFactory(workspace=ws, name="backend", color="#10b981")
        task.labels.add(backend)

        result = CALLABLES["acta_task_get"](user, {"slug": task.slug})
        assert result["slug"] == task.slug
        assert result["title"] == "Add bulk archive cascade"
        assert "Walk subtasks" in result["description"]
        assert result["status"] == Task.STATUS_IN_PROGRESS
        assert result["priority"] == Task.HIGH
        assert result["project_slug_prefix"] == "ACTA"
        assert result["workspace_slug"] == ws.slug
        assert result["assignee_username"] == user.username
        assert {"name": "backend", "color": "#10b981"} in result["labels"]

    def test_includes_subtasks(self):
        user = UserFactory()
        _, p = self._setup(user)
        parent = TaskFactory(project=p, reporter=user, title="Parent")
        sub_a = TaskFactory(project=p, reporter=user, parent=parent, title="Step A")
        sub_b = TaskFactory(project=p, reporter=user, parent=parent, title="Step B")

        result = CALLABLES["acta_task_get"](user, {"slug": parent.slug})
        sub_titles = [s["title"] for s in result["subtasks"]]
        assert set(sub_titles) == {sub_a.title, sub_b.title}

    def test_includes_comments(self):
        from apps.comments.models import Comment

        user = UserFactory()
        _, p = self._setup(user)
        task = TaskFactory(project=p, reporter=user)
        Comment.objects.create(task=task, author=user, body="First comment")
        Comment.objects.create(task=task, author=user, body="Second comment")

        result = CALLABLES["acta_task_get"](user, {"slug": task.slug})
        bodies = [c["body"] for c in result["comments"]]
        assert bodies == ["First comment", "Second comment"]
        assert result["comments"][0]["author_username"] == user.username
        assert result["comments"][0]["edited"] is False

    def test_includes_activity_log(self):
        from apps.activity.models import ActivityLog

        user = UserFactory()
        ws, p = self._setup(user)
        task = TaskFactory(project=p, reporter=user)
        # Synthesise an activity event (status change).
        ActivityLog.objects.create(
            workspace=ws,
            project=p,
            target_type=ActivityLog.TARGET_TASK,
            target_id=task.id,
            actor=user,
            event_type="task.status_changed",
            payload={"from": "to-do", "to": "in-progress"},
        )

        result = CALLABLES["acta_task_get"](user, {"slug": task.slug})
        assert len(result["activity"]) == 1
        event = result["activity"][0]
        assert event["event_type"] == "task.status_changed"
        assert event["payload"]["to"] == "in-progress"
        assert event["actor_username"] == user.username

    def test_missing_slug_raises(self):
        user = UserFactory()
        with pytest.raises(ValueError, match="required"):
            CALLABLES["acta_task_get"](user, {})

    def test_malformed_slug_raises(self):
        user = UserFactory()
        with pytest.raises(ValueError, match="Invalid task slug"):
            CALLABLES["acta_task_get"](user, {"slug": "not-a-real-slug-format"})

    def test_other_user_task_raises_not_found(self):
        owner = UserFactory()
        intruder = UserFactory()
        _, p = self._setup(owner)
        task = TaskFactory(project=p, reporter=owner)
        with pytest.raises(ValueError, match="not found or not accessible"):
            CALLABLES["acta_task_get"](intruder, {"slug": task.slug})


@pytest.mark.django_db
class TestActivityList:
    def _setup(self, user):
        from apps.activity.models import ActivityLog

        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        p = ProjectFactory(workspace=ws, slug_prefix="ACTA")
        return ws, p, ActivityLog

    def test_filters_by_user_workspaces(self):
        user = UserFactory()
        other = UserFactory()
        ws, p, ActivityLog = self._setup(user)
        other_ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=other, workspace=other_ws)

        t = TaskFactory(project=p, reporter=user)
        ActivityLog.objects.create(
            workspace=ws,
            project=p,
            target_type="task",
            target_id=t.id,
            actor=user,
            event_type="task.created",
            payload={},
        )
        # An event in a workspace the calling user can't see.
        ActivityLog.objects.create(
            workspace=other_ws,
            project=None,
            target_type="task",
            target_id=99999,
            actor=other,
            event_type="task.created",
            payload={},
        )

        result = CALLABLES["acta_activity_list"](user, {})
        events = [(e["event_type"], e["workspace_slug"]) for e in result]
        assert ("task.created", ws.slug) in events
        assert ("task.created", other_ws.slug) not in events

    def test_event_type_filter_string(self):
        user = UserFactory()
        ws, p, ActivityLog = self._setup(user)
        t = TaskFactory(project=p, reporter=user)
        ActivityLog.objects.create(
            workspace=ws,
            project=p,
            target_type="task",
            target_id=t.id,
            actor=user,
            event_type="task.status_changed",
            payload={},
        )
        ActivityLog.objects.create(
            workspace=ws,
            project=p,
            target_type="task",
            target_id=t.id,
            actor=user,
            event_type="task.archived",
            payload={},
        )

        result = CALLABLES["acta_activity_list"](user, {"event_type": "task.status_changed"})
        types = {e["event_type"] for e in result}
        assert types == {"task.status_changed"}

    def test_task_filter_includes_comment_events(self):
        from apps.activity.models import ActivityLog

        user = UserFactory()
        ws, p, _ = self._setup(user)
        task = TaskFactory(project=p, reporter=user)
        ActivityLog.objects.create(
            workspace=ws,
            project=p,
            target_type="task",
            target_id=task.id,
            actor=user,
            event_type="task.created",
            payload={},
        )
        ActivityLog.objects.create(
            workspace=ws,
            project=p,
            target_type="comment",
            target_id=42,
            actor=user,
            event_type="comment.created",
            payload={"task_id": task.id, "comment_id": 42},
        )
        # Comment event on a DIFFERENT task (shouldn't surface).
        ActivityLog.objects.create(
            workspace=ws,
            project=p,
            target_type="comment",
            target_id=43,
            actor=user,
            event_type="comment.created",
            payload={"task_id": 99999, "comment_id": 43},
        )

        result = CALLABLES["acta_activity_list"](user, {"task": task.slug})
        event_types = sorted(e["event_type"] for e in result)
        assert event_types == ["comment.created", "task.created"]

    def test_actor_filter(self):
        from apps.activity.models import ActivityLog

        user = UserFactory()
        mate = UserFactory(username="kate")
        ws, p, _ = self._setup(user)
        WorkspaceMember.objects.create(user=mate, workspace=ws)
        t = TaskFactory(project=p, reporter=user)
        ActivityLog.objects.create(
            workspace=ws,
            project=p,
            target_type="task",
            target_id=t.id,
            actor=user,
            event_type="task.created",
            payload={},
        )
        ActivityLog.objects.create(
            workspace=ws,
            project=p,
            target_type="task",
            target_id=t.id,
            actor=mate,
            event_type="task.status_changed",
            payload={},
        )

        result = CALLABLES["acta_activity_list"](user, {"actor": "kate"})
        assert {e["actor_username"] for e in result} == {"kate"}


@pytest.mark.django_db
class TestCommentsList:
    def _setup(self, user):
        from apps.comments.models import Comment

        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        p = ProjectFactory(workspace=ws, slug_prefix="ACTA")
        return ws, p, Comment

    def test_filters_by_user_workspaces(self):
        user = UserFactory()
        ws, p, Comment = self._setup(user)
        my_task = TaskFactory(project=p, reporter=user)
        Comment.objects.create(task=my_task, author=user, body="visible")

        other_ws = WorkspaceFactory()
        other_proj = ProjectFactory(workspace=other_ws)
        other_task = TaskFactory(project=other_proj, reporter=user)
        Comment.objects.create(task=other_task, author=user, body="hidden — different ws")

        result = CALLABLES["acta_comments_list"](user, {})
        bodies = {c["body"] for c in result}
        assert "visible" in bodies
        assert "hidden — different ws" not in bodies

    def test_task_filter(self):
        user = UserFactory()
        _, p, Comment = self._setup(user)
        t1 = TaskFactory(project=p, reporter=user)
        t2 = TaskFactory(project=p, reporter=user)
        Comment.objects.create(task=t1, author=user, body="on t1")
        Comment.objects.create(task=t2, author=user, body="on t2")

        result = CALLABLES["acta_comments_list"](user, {"task": t1.slug})
        assert {c["body"] for c in result} == {"on t1"}

    def test_q_searches_body(self):
        user = UserFactory()
        _, p, Comment = self._setup(user)
        task = TaskFactory(project=p, reporter=user)
        Comment.objects.create(task=task, author=user, body="cascade subtasks on archive")
        Comment.objects.create(task=task, author=user, body="not related")

        result = CALLABLES["acta_comments_list"](user, {"q": "cascade"})
        assert len(result) == 1
        assert "cascade" in result[0]["body"]


@pytest.mark.django_db
class TestQueryCounts:
    """N+1 regression guard for the bulk list tools.

    Each tool should run a CONSTANT number of queries regardless of
    how many rows it returns. The numbers below are upper bounds
    (workspace-ids lookup + main query + prefetch passes) — if a
    refactor adds a per-row query, the count blows up and the test
    catches it.
    """

    def test_tasks_list_is_constant_query_count(self):
        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        p = ProjectFactory(workspace=ws)
        labels = [LabelFactory(workspace=ws) for _ in range(3)]
        for _ in range(20):
            t = TaskFactory(project=p, reporter=user, assignee=user)
            t.labels.set(labels)

        with CaptureQueriesContext(connection) as ctx_small:
            CALLABLES["acta_tasks_list"](user, {"limit": 5})

        with CaptureQueriesContext(connection) as ctx_large:
            CALLABLES["acta_tasks_list"](user, {"limit": 20})

        # Same query count regardless of row count — the prefetch
        # for ``labels`` is one extra query, not one per task.
        assert len(ctx_small.captured_queries) == len(ctx_large.captured_queries)
        # Reasonable upper bound for the constant shape: ws-ids +
        # main task query + labels prefetch ≈ 3-4 queries.
        assert len(ctx_large.captured_queries) <= 6

    def test_comments_list_is_constant_query_count(self):
        from apps.comments.models import Comment

        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        p = ProjectFactory(workspace=ws)
        task = TaskFactory(project=p, reporter=user)
        for i in range(20):
            Comment.objects.create(task=task, author=user, body=f"c{i}")

        with CaptureQueriesContext(connection) as ctx_small:
            CALLABLES["acta_comments_list"](user, {"limit": 5})

        with CaptureQueriesContext(connection) as ctx_large:
            CALLABLES["acta_comments_list"](user, {"limit": 20})

        assert len(ctx_small.captured_queries) == len(ctx_large.captured_queries)
        # ws-ids + main comments query (with select_related → author /
        # task / project / workspace pre-joined) ≈ 2 queries.
        assert len(ctx_large.captured_queries) <= 4

    def test_activity_list_is_constant_query_count(self):
        from apps.activity.models import ActivityLog

        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        p = ProjectFactory(workspace=ws)
        t = TaskFactory(project=p, reporter=user)
        for i in range(20):
            ActivityLog.objects.create(
                workspace=ws,
                project=p,
                target_type="task",
                target_id=t.id,
                actor=user,
                event_type=f"event.{i}",
                payload={},
            )

        with CaptureQueriesContext(connection) as ctx_small:
            CALLABLES["acta_activity_list"](user, {"limit": 5})

        with CaptureQueriesContext(connection) as ctx_large:
            CALLABLES["acta_activity_list"](user, {"limit": 20})

        assert len(ctx_small.captured_queries) == len(ctx_large.captured_queries)
        assert len(ctx_large.captured_queries) <= 4


@pytest.mark.django_db
class TestProjectGet:
    def test_returns_description_members_and_counts(self):
        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        member = UserFactory()
        WorkspaceMember.objects.create(user=member, workspace=ws)
        project = ProjectFactory(
            workspace=ws,
            slug_prefix="ACTA",
            name="Acta",
            description="The tracker",
        )
        project.members.set([user, member])
        TaskFactory(project=project, reporter=user, status=Task.STATUS_IN_PROGRESS)
        TaskFactory(project=project, reporter=user, status=Task.STATUS_DONE)
        TaskFactory(project=project, reporter=user, status=Task.STATUS_CANCELLED)

        result = CALLABLES["acta_project_get"](user, {"slug_prefix": "ACTA"})
        assert result["description"] == "The tracker"
        assert result["task_counts"] == {"total": 3, "open": 1, "done": 1, "cancelled": 1}
        assert {m["username"] for m in result["members"]} == {user.username, member.username}

    def test_foreign_project_raises(self):
        user = UserFactory()
        WorkspaceMember.objects.create(user=user, workspace=WorkspaceFactory())
        foreign = ProjectFactory(slug_prefix="ZZZ")
        with pytest.raises(ValueError, match="not found or not accessible"):
            CALLABLES["acta_project_get"](user, {"slug_prefix": foreign.slug_prefix})


@pytest.mark.django_db
class TestWorkspaceMembersList:
    def test_lists_members_ordered_by_role(self):
        ws = WorkspaceFactory()  # factory seeds owner membership
        owner = ws.owner
        admin = UserFactory(first_name="Adam")
        WorkspaceMember.objects.create(user=admin, workspace=ws, role=WorkspaceMember.ADMIN)
        member = UserFactory(first_name="Mary")
        WorkspaceMember.objects.create(user=member, workspace=ws, role=WorkspaceMember.MEMBER)

        result = CALLABLES["acta_workspace_members_list"](owner, {"workspace": ws.slug})
        roles = [row["role"] for row in result]
        assert roles == [WorkspaceMember.OWNER, WorkspaceMember.ADMIN, WorkspaceMember.MEMBER]
        assert {row["username"] for row in result} == {owner.username, admin.username, member.username}

    def test_non_member_cannot_list(self):
        ws = WorkspaceFactory()
        outsider = UserFactory()
        WorkspaceMember.objects.create(user=outsider, workspace=WorkspaceFactory())
        with pytest.raises(ValueError, match="not found or not accessible"):
            CALLABLES["acta_workspace_members_list"](outsider, {"workspace": ws.slug})

    def test_marks_the_calling_member_with_is_you(self):
        """Without this flag a client resolving "me" picks whoever sorts first."""
        ws = WorkspaceFactory()
        caller = UserFactory(first_name="Mary")
        WorkspaceMember.objects.create(user=caller, workspace=ws, role=WorkspaceMember.MEMBER)

        result = CALLABLES["acta_workspace_members_list"](caller, {"workspace": ws.slug})
        flagged = [row["username"] for row in result if row["is_you"]]
        assert flagged == [caller.username]
        # The owner sorts first and is emphatically not the caller.
        assert result[0]["username"] == ws.owner.username
        assert result[0]["is_you"] is False


@pytest.mark.django_db
class TestProjectUpdatesList:
    def test_returns_posts_newest_first(self):
        from apps.projects.models import ProjectUpdate

        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        project = ProjectFactory(workspace=ws, slug_prefix="ACTA")
        ProjectUpdate.objects.create(project=project, author=user, health=ProjectUpdate.ON_TRACK, body="first")
        ProjectUpdate.objects.create(project=project, author=user, health=ProjectUpdate.AT_RISK, body="second")

        result = CALLABLES["acta_project_updates_list"](user, {"project": "ACTA"})
        assert [row["body"] for row in result] == ["second", "first"]
        assert result[0]["health"] == ProjectUpdate.AT_RISK
        assert result[0]["author_username"] == user.username

    def test_posts_sharing_a_timestamp_keep_a_stable_order(self):
        """A tie on ``created_at`` must still answer the same way twice.

        This used to be left to the database: two posts written inside
        one transaction — an import, a bulk action — share a timestamp,
        and the feed then reshuffled between requests. The newest id
        wins, so the order is the insertion order and nothing else.
        """
        from apps.projects.models import ProjectUpdate

        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        project = ProjectFactory(workspace=ws, slug_prefix="TIE")
        first = ProjectUpdate.objects.create(project=project, author=user, health=ProjectUpdate.ON_TRACK, body="first")
        second = ProjectUpdate.objects.create(
            project=project, author=user, health=ProjectUpdate.ON_TRACK, body="second"
        )
        stamp = timezone.now()
        ProjectUpdate.objects.filter(pk__in=[first.pk, second.pk]).update(created_at=stamp)

        for _ in range(3):
            result = CALLABLES["acta_project_updates_list"](user, {"project": "TIE"})
            assert [row["body"] for row in result] == ["second", "first"]

    def test_foreign_project_raises(self):
        user = UserFactory()
        WorkspaceMember.objects.create(user=user, workspace=WorkspaceFactory())
        foreign = ProjectFactory(slug_prefix="ZZZ")
        with pytest.raises(ValueError, match="not found or not accessible"):
            CALLABLES["acta_project_updates_list"](user, {"project": foreign.slug_prefix})


@pytest.mark.django_db
class TestLabelGroupsList:
    def test_lists_groups_with_label_count(self):
        # Fresh workspaces auto-seed Type/Area/Layer; use distinct names here.
        from apps.labels.models import Label, LabelGroup

        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        grp = LabelGroup.objects.create(workspace=ws, name="Severity", is_exclusive=True)
        Label.objects.create(workspace=ws, name="bug", color="#ef4444", group=grp)
        Label.objects.create(workspace=ws, name="feature", color="#8b5cf6", group=grp)
        LabelGroup.objects.create(workspace=ws, name="Phase")  # empty group

        result = CALLABLES["acta_label_groups_list"](user, {"workspace": ws.slug})
        by_name = {g["name"]: g for g in result}
        assert by_name["Severity"]["label_count"] == 2
        assert by_name["Severity"]["is_exclusive"] is True
        assert by_name["Phase"]["label_count"] == 0

    def test_scoped_to_user_workspaces(self):
        from apps.labels.models import LabelGroup

        user = UserFactory()
        WorkspaceMember.objects.create(user=user, workspace=WorkspaceFactory())
        foreign_ws = WorkspaceFactory()
        LabelGroup.objects.create(workspace=foreign_ws, name="Hidden")
        result = CALLABLES["acta_label_groups_list"](user, {})
        assert all(g["name"] != "Hidden" for g in result)


@pytest.mark.django_db
class TestAmbiguousSlugPrefix:
    """Slug prefixes are unique per workspace, so a slug can match twice.

    The resolvers caught only ``DoesNotExist``, so a user in two workspaces
    that share a prefix got a raw ``MultipleObjectsReturned`` instead of
    something actionable. Writes must not guess which one was meant.
    """

    def _two_workspaces_sharing_a_prefix(self):
        first = WorkspaceFactory()
        user = first.owner
        second = WorkspaceFactory()
        second.memberships.create(user=user)
        p1 = ProjectFactory(workspace=first, slug_prefix="SER")
        p2 = ProjectFactory(workspace=second, slug_prefix="SER")
        TaskFactory(project=p1, number=2, reporter=user)
        TaskFactory(project=p2, number=2, reporter=user)
        return user, first, second

    def test_task_get_reports_the_ambiguity(self):
        user, first, second = self._two_workspaces_sharing_a_prefix()
        with pytest.raises(ValueError) as exc:
            resolve_task(user, "SER-2")
        message = str(exc.value)
        assert "ambiguous" in message
        assert first.slug in message and second.slug in message

    def test_project_lookup_reports_the_ambiguity(self):
        user, first, second = self._two_workspaces_sharing_a_prefix()
        with pytest.raises(ValueError) as exc:
            resolve_project(user, "SER")
        message = str(exc.value)
        assert "ambiguous" in message
        assert first.slug in message and second.slug in message
        assert f"'{first.slug}/SER'" in message

    def test_workspace_qualifier_picks_one(self):
        user, first, second = self._two_workspaces_sharing_a_prefix()
        assert resolve_project(user, f"{second.slug}/SER").workspace == second
        assert resolve_task(user, f"{first.slug}/SER-2").project.workspace == first

    def test_qualifier_for_a_foreign_workspace_is_refused(self):
        user, _, _ = self._two_workspaces_sharing_a_prefix()
        foreign = WorkspaceFactory()
        ProjectFactory(workspace=foreign, slug_prefix="SER")
        with pytest.raises(ValueError):
            resolve_project(user, f"{foreign.slug}/SER")

    def test_project_tools_take_the_qualified_prefix(self):
        user, first, second = self._two_workspaces_sharing_a_prefix()
        payload = CALLABLES["acta_get"](user, {"ref": f"{second.slug}/SER"})
        assert payload["workspace_slug"] == second.slug
        CALLABLES["acta_project"](user, {"action": "update", "project": f"{first.slug}/SER", "description": "About"})
        assert first.projects.get(slug_prefix="SER").description == "About"
        assert second.projects.get(slug_prefix="SER").description == ""

    def test_task_url_keeps_its_workspace(self):
        user, first, _ = self._two_workspaces_sharing_a_prefix()
        payload = CALLABLES["acta_get"](user, {"ref": f"https://acta.example/{first.slug}/projects/SER/2/"})
        assert payload["workspace_slug"] == first.slug

    def test_task_list_narrows_to_the_qualified_project(self):
        user, first, _ = self._two_workspaces_sharing_a_prefix()
        rows = CALLABLES["acta_search"](user, {"project": f"{first.slug}/SER"})
        assert {row["workspace_slug"] for row in rows} == {
            first.slug,
        }


@pytest.fixture
def project_setup(db):
    """A member, their workspace and a project to file tasks in."""
    user = UserFactory()
    ws = WorkspaceFactory()
    WorkspaceMember.objects.create(user=user, workspace=ws)
    project = ProjectFactory(workspace=ws, slug_prefix="SIM")
    return user, ws, project


@pytest.mark.django_db
class TestFindSimilar:
    """``acta_tasks_find_similar`` — the duplicate check the create tool asks for."""

    settings_on = override_settings(
        ACTA_EMBEDDING_URL="http://embed.test:11434",
        ACTA_EMBEDDING_MODEL="test-model",
    )

    @staticmethod
    def _stub(monkeypatch, mapping):
        """Point the embedding call at a lookup table."""
        from apps.tasks import similarity

        similarity._CACHE.clear()
        monkeypatch.setattr(
            similarity,
            "embed",
            lambda texts, timeout=None, retries=0: [mapping[text.split("\n")[0]] for text in texts],
        )

    def test_the_nearest_task_comes_back_with_its_score(self, project_setup, monkeypatch):
        from apps.tasks import similarity

        user, ws, project = project_setup
        existing = TaskFactory(project=project, title="Налаштувати бекапи", reporter=user)
        mapping = {"Налаштувати бекапи": [1.0, 0.0], "настроить бекапы": [1.0, 0.0]}
        with self.settings_on:
            self._stub(monkeypatch, mapping)
            similarity.store([existing])
            self._stub(monkeypatch, mapping)
            result = CALLABLES["acta_tasks_find_similar"](
                user,
                {"text": "настроить бекапы", "workspace": ws.slug},
            )
        assert [m["slug"] for m in result["matches"]] == [existing.slug]
        assert result["matches"][0]["score"] == pytest.approx(1.0, abs=0.01)

    def test_neighbours_of_an_existing_task_exclude_itself(self, project_setup, monkeypatch):
        from apps.tasks import similarity

        user, _, project = project_setup
        anchor = TaskFactory(project=project, title="Налаштувати бекапи", reporter=user)
        other = TaskFactory(project=project, title="Перевірити бекапи", reporter=user)
        mapping = {"Налаштувати бекапи": [1.0, 0.0], "Перевірити бекапи": [0.98, 0.2]}
        with self.settings_on:
            self._stub(monkeypatch, mapping)
            similarity.store([anchor, other])
            self._stub(monkeypatch, mapping)
            result = CALLABLES["acta_tasks_find_similar"](user, {"slug": anchor.slug})
        assert [m["slug"] for m in result["matches"]] == [other.slug]

    def test_without_a_host_it_says_so_rather_than_claiming_nothing_matches(self, project_setup):
        """The word side still answers; the note says the other half did not.

        Silence about the failed half is the dangerous part: a caller
        reading "here is what matched" has no way to tell that the
        cross-language search never ran.
        """
        user, ws, project = project_setup
        TaskFactory(project=project, title="Налаштувати бекапи", reporter=user)
        with override_settings(ACTA_EMBEDDING_URL=""):
            result = CALLABLES["acta_tasks_find_similar"](
                user,
                {"text": "настроить бекапы", "workspace": ws.slug},
            )
        assert "no embedding host" in result["note"]
        assert all(match["via"] == "words" for match in result["matches"])

    def test_an_unreachable_host_is_not_reported_as_no_duplicates(self, project_setup, monkeypatch):
        """The case that made the duplicate check silently stop working.

        A host that is down returns the same empty list as a board with
        nothing similar on it. The create tool tells agents to run this
        check first, so silence here is read as "go ahead" — and the
        duplicate gets filed.
        """
        from apps.tasks import similarity

        user, ws, project = project_setup
        TaskFactory(project=project, title="Налаштувати бекапи", reporter=user)

        def refuse(texts, timeout=None):
            raise similarity.EmbeddingUnavailable("connection refused")

        with self.settings_on:
            similarity._CACHE.clear()
            monkeypatch.setattr(similarity, "embed", refuse)
            result = CALLABLES["acta_tasks_find_similar"](
                user,
                {"text": "настроить бекапы", "workspace": ws.slug},
            )

        assert "did not answer" in result["note"]
        assert all(match["via"] == "words" for match in result["matches"])

    def test_a_board_with_no_vectors_names_the_command_that_builds_them(self, project_setup, monkeypatch):
        user, ws, project = project_setup
        TaskFactory(project=project, title="Налаштувати бекапи", reporter=user)
        with self.settings_on:
            self._stub(monkeypatch, {"настроить бекапы": [1.0, 0.0], "ping": [1.0, 0.0]})
            result = CALLABLES["acta_tasks_find_similar"](
                user,
                {"text": "настроить бекапы", "workspace": ws.slug},
            )

        assert "backfill_embeddings" in result["note"]
        assert all(match["via"] == "words" for match in result["matches"])

    def test_a_genuine_miss_carries_no_note(self, project_setup, monkeypatch):
        """Nothing close is an answer, and must not look like a failure."""
        from apps.tasks import similarity

        user, ws, project = project_setup
        existing = TaskFactory(project=project, title="Налаштувати бекапи", reporter=user)
        mapping = {
            "Налаштувати бекапи": [1.0, 0.0],
            "зовсім інша робота": [0.0, 1.0],
            "ping": [1.0, 0.0],
        }
        with self.settings_on:
            self._stub(monkeypatch, mapping)
            similarity.store([existing])
            self._stub(monkeypatch, mapping)
            result = CALLABLES["acta_tasks_find_similar"](
                user,
                {"text": "зовсім інша робота", "workspace": ws.slug},
            )

        assert result["matches"] == []
        assert "note" not in result

    def test_the_production_miss_that_started_this(self, project_setup, monkeypatch):
        """A long enumerated title found nothing, next to a near-copy.

        Real case: the board held "Ingest: імпорт кваліфікації особи
        (ступені, звання, почесні звання, академії)" and the query was
        "Імпорт кваліфікацій осіб з ІАС: наукові ступені, вчені звання,
        почесні звання, членство в академіях". The vector of a long
        enumeration sits near nothing in particular, so the meaning side
        came back empty and an agent filed the duplicate. The word is
        right there in both.
        """
        user, ws, project = project_setup
        existing = TaskFactory(
            project=project,
            title="Ingest: імпорт кваліфікації особи (ступені, звання, почесні звання, академії)",
            reporter=user,
        )
        query = "Імпорт кваліфікацій осіб з ІАС: наукові ступені, вчені звання, " "почесні звання, членство в академіях"
        with self.settings_on:
            # The meaning side genuinely finds nothing — that is the bug
            # being worked around, not something to stub away.
            self._stub(monkeypatch, {query: [0.0, 1.0], "ping": [1.0, 0.0]})
            result = CALLABLES["acta_tasks_find_similar"](user, {"text": query, "workspace": ws.slug})

        assert [match["slug"] for match in result["matches"]] == [existing.slug]
        assert result["matches"][0]["via"] == "words"
        assert result["matches"][0]["score"] is None

    def test_inflection_does_not_hide_a_duplicate(self, project_setup, monkeypatch):
        """ "кваліфікацій" and "кваліфікації" are the same word to a reader."""
        user, ws, project = project_setup
        existing = TaskFactory(project=project, title="Довідник кваліфікації", reporter=user)
        with self.settings_on:
            self._stub(monkeypatch, {"Імпорт кваліфікацій": [0.0, 1.0], "ping": [1.0, 0.0]})
            result = CALLABLES["acta_tasks_find_similar"](
                user,
                {"text": "Імпорт кваліфікацій", "workspace": ws.slug},
            )

        assert [match["slug"] for match in result["matches"]] == [existing.slug]

    def test_a_task_found_both_ways_leads(self, project_setup, monkeypatch):
        """Found by meaning and by word is the strongest candidate there is."""
        user, ws, project = project_setup
        both = TaskFactory(project=project, title="Налаштувати бекапи сховища", reporter=user)
        meaning_only = TaskFactory(project=project, title="Перевірити копії даних", reporter=user)
        mapping = {
            "Налаштувати бекапи сховища": [1.0, 0.0],
            "Перевірити копії даних": [0.99, 0.1],
            "Налаштувати бекапи": [1.0, 0.0],
            "ping": [1.0, 0.0],
        }
        from apps.tasks import similarity

        with self.settings_on:
            self._stub(monkeypatch, mapping)
            similarity.store([both, meaning_only])
            self._stub(monkeypatch, mapping)
            result = CALLABLES["acta_tasks_find_similar"](
                user,
                {"text": "Налаштувати бекапи", "workspace": ws.slug},
            )

        assert result["matches"][0]["slug"] == both.slug
        assert result["matches"][0]["via"] == "both"
        assert meaning_only.slug in [match["slug"] for match in result["matches"]]

    def test_text_or_slug_is_required(self, project_setup):
        user, _, _ = project_setup
        with pytest.raises(ValueError, match="text.*slug"):
            CALLABLES["acta_tasks_find_similar"](user, {})


@pytest.mark.django_db
class TestReadToolsCarryUrls:
    """Every read row that names a task also links to it.

    The write tools have returned a ``url`` since they were written; the
    read side returned bare slugs, which is an invitation to reconstruct
    a link from the slug and get it wrong. Same source of truth as the
    write side: ``ACTA_PUBLIC_BASE_URL`` + the workspace-scoped path.
    """

    def _setup(self):
        user = UserFactory()
        ws = WorkspaceFactory()
        WorkspaceMember.objects.create(user=user, workspace=ws)
        project = ProjectFactory(workspace=ws, slug_prefix="ACTA")
        return user, ws, project

    def test_tasks_list_rows_link_to_the_task(self):
        user, ws, project = self._setup()
        task = TaskFactory(project=project, reporter=user)

        with override_settings(ACTA_PUBLIC_BASE_URL="https://actaspace.com"):
            rows = CALLABLES["acta_tasks_list"](user, {})

        assert rows[0]["url"] == f"https://actaspace.com/{ws.slug}/projects/ACTA/{task.number}/"

    def test_task_get_links_itself_its_subtasks_and_its_links(self):
        user, ws, project = self._setup()
        task = TaskFactory(project=project, reporter=user)
        subtask = TaskFactory(project=project, reporter=user, parent=task)
        blocker = TaskFactory(project=project, reporter=user)
        task.blocked_by.add(blocker)

        with override_settings(ACTA_PUBLIC_BASE_URL="https://actaspace.com"):
            payload = CALLABLES["acta_task_get"](user, {"slug": task.slug})

        base = f"https://actaspace.com/{ws.slug}/projects/ACTA/"
        assert payload["url"] == f"{base}{task.number}/"
        assert payload["subtasks"][0]["url"] == f"{base}{subtask.number}/"
        assert payload["links"]["blocked_by"][0]["url"] == f"{base}{blocker.number}/"

    def test_comment_rows_link_to_their_task(self):
        from apps.comments.models import Comment

        user, ws, project = self._setup()
        task = TaskFactory(project=project, reporter=user)
        Comment.objects.create(task=task, author=user, body="hi")

        with override_settings(ACTA_PUBLIC_BASE_URL="https://actaspace.com"):
            rows = CALLABLES["acta_comments_list"](user, {})

        assert rows[0]["task_url"] == f"https://actaspace.com/{ws.slug}/projects/ACTA/{task.number}/"

    def test_no_public_base_url_means_no_link_rather_than_a_broken_one(self):
        user, _, project = self._setup()
        TaskFactory(project=project, reporter=user)

        with override_settings(ACTA_PUBLIC_BASE_URL=""):
            rows = CALLABLES["acta_tasks_list"](user, {})

        assert rows[0]["url"] is None

    def test_task_get_query_count_does_not_grow_with_subtasks_and_links(self):
        """The nested urls must come off the prefetch, not off a query each."""
        user, _, project = self._setup()

        def build(count):
            parent = TaskFactory(project=project, reporter=user)
            for _ in range(count):
                TaskFactory(project=project, reporter=user, parent=parent)
                parent.blocked_by.add(TaskFactory(project=project, reporter=user))
            return parent

        small = build(1)
        large = build(8)

        with override_settings(ACTA_PUBLIC_BASE_URL="https://actaspace.com"):
            with CaptureQueriesContext(connection) as ctx_small:
                CALLABLES["acta_task_get"](user, {"slug": small.slug})
            with CaptureQueriesContext(connection) as ctx_large:
                CALLABLES["acta_task_get"](user, {"slug": large.slug})

        assert len(ctx_small.captured_queries) == len(ctx_large.captured_queries)
