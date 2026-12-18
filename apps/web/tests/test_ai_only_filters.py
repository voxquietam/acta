"""Filters only the AI search writes (ADR 0047).

No chip offers them, so the banner has to name them, a dock change has
to carry them, and every value has to be checked as strictly as the
chips' own.
"""

from django.http import QueryDict
from django.test import override_settings

import pytest

from apps.accounts.tests.factories import UserFactory
from apps.activity.models import ActivityLog
from apps.comments.tests.factories import CommentFactory
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.web.filters import apply_task_filters, describe_ai_only_filters
from apps.workspaces.models import WorkspaceMember
from apps.workspaces.tests.factories import WorkspaceFactory


@pytest.fixture
def setup(db):
    """A workspace with two members and a project."""
    workspace = WorkspaceFactory()
    me = UserFactory(username="me_user")
    other = UserFactory(username="misha", first_name="Михайло", last_name="Динник")
    for user in (me, other):
        WorkspaceMember.objects.create(user=user, workspace=workspace)
    project = ProjectFactory(workspace=workspace, slug_prefix="AIF")
    return workspace, project, me, other


def run(query, me, project):
    """Return the slugs of the project's tasks that pass ``query``."""
    qs = Task.objects.filter(project=project)
    return sorted(t.number for t in apply_task_filters(qs, QueryDict(query), request_user=me))


class TestFilters:
    def test_reporter_and_missing(self, setup):
        _, project, me, other = setup
        mine = TaskFactory(project=project, reporter=me, size=None)
        TaskFactory(project=project, reporter=me, size=3)
        TaskFactory(project=project, reporter=other, size=None)
        assert run("reporter=me&missing=size", me, project) == [
            mine.number,
        ]

    def test_blockers_count_only_open_ones(self, setup):
        _, project, me, _ = setup
        waiting = TaskFactory(project=project)
        freed = TaskFactory(project=project)
        open_blocker = TaskFactory(project=project)
        done_blocker = TaskFactory(project=project, status=Task.STATUS_DONE)
        open_blocker.blocks.add(waiting)
        done_blocker.blocks.add(freed)
        assert run("has=blockers", me, project) == [
            waiting.number,
        ]
        assert run("has=blocking", me, project) == [
            open_blocker.number,
        ]

    def test_comments(self, setup):
        _, project, me, other = setup
        busy = TaskFactory(project=project)
        quiet = TaskFactory(project=project)
        for _ in range(3):
            CommentFactory(task=busy, author=other)
        CommentFactory(task=quiet, author=me)
        assert run("comments_min=3", me, project) == [
            busy.number,
        ]
        assert run(f"commented_by={other.pk}", me, project) == [
            busy.number,
        ]

    def test_touched_by_and_agent(self, setup):
        workspace, project, me, other = setup
        touched = TaskFactory(project=project)
        by_agent = TaskFactory(project=project)
        TaskFactory(project=project)
        for task, via in ((touched, ActivityLog.VIA_WEB), (by_agent, ActivityLog.VIA_MCP)):
            ActivityLog.objects.create(
                workspace=workspace,
                project=project,
                target_type=ActivityLog.TARGET_TASK,
                target_id=task.pk,
                actor=other,
                event_type="task.updated",
                payload={},
                via=via,
            )
        assert run(f"touched_by={other.pk}", me, project) == sorted(
            [
                touched.number,
                by_agent.number,
            ],
        )
        assert run("agent=1", me, project) == [
            by_agent.number,
        ]
        assert run("agent=1&touched_after=2999-01-01", me, project) == []

    def test_junk_is_ignored(self, setup):
        _, project, me, _ = setup
        task = TaskFactory(project=project)
        assert run("reporter=x&missing=soul&has=wings&comments_min=lots&epic=zz", me, project) == [
            task.number,
        ]


class TestBanner:
    def test_names_what_has_no_chip(self, setup):
        workspace, _, me, other = setup
        phrases = describe_ai_only_filters(
            QueryDict(f"reporter={other.pk}&missing=size&missing=due&has=blockers&agent=1"),
            request_user=me,
            workspace=workspace,
        )
        assert phrases == [
            "created by Михайло Динник",
            "no size",
            "no due date",
            "waits on an open task",
            "changed by an AI agent",
        ]

    @override_settings(
        ACTA_AI_ENABLED=True,
        ACTA_AI_MODEL="test-model",
        ACTA_AI_URL="http://llm.test/v1",
    )
    def test_shown_and_carried_on_all_tasks(self, client, setup):
        _, project, me, _ = setup
        client.force_login(me)
        body = client.get("/tasks/", {"ai": "мої без розміру", "ai_note": "x", "missing": "size"}).content.decode()
        assert "no size" in body
        assert 'name="missing" value="size" data-ai-param' in body
