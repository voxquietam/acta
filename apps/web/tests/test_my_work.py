"""Tests for the ``My Work`` page (:class:`apps.web.views_task_lists.MyWorkView`).

Covers:
* Scope — user sees only their own tasks, even across multiple
  workspaces; foreign tasks excluded.
* Deadline bucketing — overdue / today / week / later / no-deadline.
* Recently-done window — closed tasks within the last 7 days appear,
  older done tasks don't.
* N+1 audit — page query count stays bounded regardless of task count.
"""

import datetime

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

import pytest

from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.tests.factories import WorkspaceFactory


@pytest.fixture
def setup(db):
    """Workspace + project + member user fixture (workspace is active)."""
    ws = WorkspaceFactory()
    project = ProjectFactory(workspace=ws)
    ws.owner.active_workspace = ws
    ws.owner.save(update_fields=["active_workspace"])
    return ws.owner, project


def _deadline_sections(client, **params):
    """Return the server-grouped deadline sections of My Work.

    The page groups its JSON rows in the browser (ADR 0039); the
    ``?axis_only=`` fragment still groups server-side with the same
    ``group_tasks`` the client mirrors, so the bucketing is asserted there.
    """
    resp = client.get(reverse("web:my_work"), {"axis_only": "deadline", **params})
    return resp.context["sections"]


def _row_titles(client, **params):
    """Return the titles in My Work's JSON rows (``?panel=rows``)."""
    payload = client.get(reverse("web:my_work"), {"panel": "rows", **params}).json()
    title = payload["cols"].index("title")
    return [row[title] for row in payload["rows"]]


def _section(sections, key):
    """Look up a section by key in the view context list."""
    for s in sections:
        if s["key"] == key:
            return s
    raise AssertionError(f"section {key!r} not in {[s['key'] for s in sections]}")


def _section_or_empty(sections, key):
    """Look up a section by key, returning an empty task list if absent.

    The grouping helper drops empty deadline buckets (except
    ``recently_done`` which is pinned via ``keep_empty``), so tests that
    expect "no task fell into this bucket" should accept the section
    being missing entirely.
    """
    for s in sections:
        if s["key"] == key:
            return s
    return {"key": key, "tasks": []}


@pytest.mark.django_db
class TestMyWorkScope:
    """Only the requesting user's own open / recently-closed tasks
    surface on the page."""

    def test_only_my_tasks_are_listed(self, client, setup):
        user, project = setup
        TaskFactory(project=project, reporter=user, assignee=user, title="Mine")
        TaskFactory(project=project, reporter=user, assignee=None, title="Unassigned")
        other_user = WorkspaceFactory().owner
        TaskFactory(project=project, reporter=user, assignee=other_user, title="Theirs")
        client.force_login(user)
        assert client.get(reverse("web:my_work")).status_code == 200
        assert _row_titles(client) == ["Mine"]

    def test_scoped_to_active_workspace(self, client, db):
        """My Work shows assigned tasks in the active workspace only;
        assignments in another workspace are hidden until the user
        switches into it."""
        ws1 = WorkspaceFactory()
        ws2 = WorkspaceFactory()
        from apps.workspaces.tests.factories import WorkspaceMemberFactory

        WorkspaceMemberFactory(workspace=ws2, user=ws1.owner)
        p1 = ProjectFactory(workspace=ws1)
        p2 = ProjectFactory(workspace=ws2)
        TaskFactory(project=p1, reporter=ws1.owner, assignee=ws1.owner, title="W1 task")
        TaskFactory(project=p2, reporter=ws2.owner, assignee=ws1.owner, title="W2 task")
        user = ws1.owner
        user.active_workspace = ws1
        user.save(update_fields=["active_workspace"])
        client.force_login(user)
        body = client.get(reverse("web:my_work")).content.decode()
        assert "W1 task" in body
        assert "W2 task" not in body


@pytest.mark.django_db
class TestMyWorkBacklogToggle:
    """The "Show backlog" toggle renders on My Work and is NOT gated by
    the ``acta_view_mode`` cookie.

    My Work has no view-mode tabs, so the toggle must always render —
    otherwise a stale ``acta_view_mode=backlog`` cookie leaking in from
    the All Tasks Backlog tab would silently hide it forever.
    """

    def test_toggle_context_flags(self, client, setup):
        user, _ = setup
        client.force_login(user)
        resp = client.get(reverse("web:my_work"))
        assert resp.context["show_backlog_toggle"] is True
        assert resp.context["backlog_tab_aware"] is False

    def test_toggle_not_gated_by_view_mode(self, client, setup):
        """The rendered toggle carries no ``viewMode``-based ``x-show``."""
        user, _ = setup
        client.force_login(user)
        body = client.get(reverse("web:my_work")).content.decode()
        assert 'name="show_backlog"' in body
        assert "$store.viewMode.current === 'backlog'" not in body

    def test_toggle_renders_even_with_backlog_cookie(self, client, setup):
        """A stale ``acta_view_mode=backlog`` cookie can't hide the toggle."""
        user, _ = setup
        client.force_login(user)
        client.cookies["acta_view_mode"] = "backlog"
        body = client.get(reverse("web:my_work")).content.decode()
        assert 'name="show_backlog"' in body

    def test_backlog_task_is_in_queryset(self, client, setup):
        """Planned / ready tasks reach the page HTML so the client-side
        Show-backlog toggle has something to reveal (hidden by default
        via ``rowMatches``, not absent from the response)."""
        user, project = setup
        TaskFactory(project=project, reporter=user, assignee=user, status=Task.STATUS_PLANNED, title="Planned mine")
        TaskFactory(project=project, reporter=user, assignee=user, status=Task.STATUS_READY, title="Ready mine")
        client.force_login(user)
        body = client.get(reverse("web:my_work")).content.decode()
        assert "Planned mine" in body
        assert "Ready mine" in body


@pytest.mark.django_db
class TestMyWorkExportBacklog:
    """The JSON export has no client filter pass, so it gates the backlog
    server-side off the ``acta_show_backlog`` cookie."""

    def test_export_excludes_backlog_by_default(self, client, setup):
        user, project = setup
        TaskFactory(project=project, reporter=user, assignee=user, status=Task.STATUS_PLANNED, title="Planned mine")
        TaskFactory(project=project, reporter=user, assignee=user, status=Task.STATUS_TODO, title="Todo mine")
        client.force_login(user)
        body = client.get(reverse("web:export_my_work_json")).content.decode()
        assert "Todo mine" in body
        assert "Planned mine" not in body

    def test_export_includes_backlog_when_cookie_on(self, client, setup):
        user, project = setup
        TaskFactory(project=project, reporter=user, assignee=user, status=Task.STATUS_PLANNED, title="Planned mine")
        client.force_login(user)
        client.cookies["acta_show_backlog"] = "1"
        body = client.get(reverse("web:export_my_work_json")).content.decode()
        assert "Planned mine" in body


@pytest.mark.django_db
class TestMyWorkBucketing:
    """Tasks land in the right deadline-aware section."""

    def test_overdue_today_week_later_no_deadline(self, client, setup):
        user, project = setup
        today = timezone.localdate()
        overdue = TaskFactory(
            project=project,
            reporter=user,
            assignee=user,
            title="overdue",
            due_date=today - datetime.timedelta(days=3),
            status=Task.STATUS_TODO,
        )
        today_task = TaskFactory(
            project=project,
            reporter=user,
            assignee=user,
            title="today",
            due_date=today,
            status=Task.STATUS_TODO,
        )
        week_task = TaskFactory(
            project=project,
            reporter=user,
            assignee=user,
            title="week",
            due_date=today + datetime.timedelta(days=3),
            status=Task.STATUS_TODO,
        )
        later_task = TaskFactory(
            project=project,
            reporter=user,
            assignee=user,
            title="later",
            due_date=today + datetime.timedelta(days=30),
            status=Task.STATUS_TODO,
        )
        no_due = TaskFactory(
            project=project,
            reporter=user,
            assignee=user,
            title="nodue",
            due_date=None,
            status=Task.STATUS_TODO,
        )
        client.force_login(user)
        ctx = _deadline_sections(client)
        assert overdue in _section(ctx, "overdue")["tasks"]
        assert today_task in _section(ctx, "today")["tasks"]
        assert week_task in _section(ctx, "week")["tasks"]
        assert later_task in _section(ctx, "later")["tasks"]
        assert no_due in _section(ctx, "no_deadline")["tasks"]

    def test_recently_done_window(self, client, setup):
        user, project = setup
        now = timezone.now()
        recent = TaskFactory(
            project=project,
            reporter=user,
            assignee=user,
            title="recent_done",
            status=Task.STATUS_DONE,
        )
        old = TaskFactory(
            project=project,
            reporter=user,
            assignee=user,
            title="old_done",
            status=Task.STATUS_DONE,
        )
        # Push old.updated_at past the 7-day cutoff.
        Task.objects.filter(pk=old.pk).update(updated_at=now - datetime.timedelta(days=10))
        Task.objects.filter(pk=recent.pk).update(updated_at=now - datetime.timedelta(days=1))
        client.force_login(user)
        ctx = _deadline_sections(client)
        recently = _section(ctx, "recently_done")["tasks"]
        recent_titles = {t.title for t in recently}
        assert "recent_done" in recent_titles
        assert "old_done" not in recent_titles

    def test_status_filter_excludes_recently_done(self, client, setup):
        """Picking specific statuses in the sidebar narrows the page —
        ``?status=to-do`` keeps only to-do tasks, dropping the
        recently-done section.
        """
        user, project = setup
        TaskFactory(
            project=project,
            reporter=user,
            assignee=user,
            title="recent_done",
            status=Task.STATUS_DONE,
        )
        TaskFactory(
            project=project,
            reporter=user,
            assignee=user,
            title="open_todo",
            status=Task.STATUS_TODO,
        )
        client.force_login(user)
        ctx = _deadline_sections(client, status="to-do")
        recently = {t.title for t in _section(ctx, "recently_done")["tasks"]}
        assert "recent_done" not in recently

    def test_overdue_excludes_done_tasks(self, client, setup):
        """A task past its due date but already closed shouldn't sit in
        Overdue — done goes to ``recently_done`` or out of view entirely."""
        user, project = setup
        today = timezone.localdate()
        done_old_due = TaskFactory(
            project=project,
            reporter=user,
            assignee=user,
            title="done_old_due",
            status=Task.STATUS_DONE,
            due_date=today - datetime.timedelta(days=2),
        )
        client.force_login(user)
        ctx = _deadline_sections(client)
        overdue_titles = {t.title for t in _section_or_empty(ctx, "overdue")["tasks"]}
        assert "done_old_due" not in overdue_titles
        assert done_old_due in _section(ctx, "recently_done")["tasks"]


@pytest.mark.django_db
class TestMyWorkEmpty:
    """Empty state when no tasks are assigned to the user."""

    def test_empty_state_message(self, client, setup):
        user, _ = setup
        client.force_login(user)
        resp = client.get(reverse("web:my_work"))
        body = resp.content.decode()
        assert "Nothing assigned to you" in body
        assert resp.context["has_any_tasks"] is False


@pytest.mark.django_db
class TestMyWorkQueryCount:
    """Page query count must stay bounded — independent of task count."""

    def _seed(self, user, project, count):
        """Assign ``count`` tasks to the user, spread across the buckets."""
        today = timezone.localdate()
        for i in range(count):
            TaskFactory(
                project=project,
                reporter=user,
                assignee=user,
                title=f"task{i}",
                due_date=today + datetime.timedelta(days=i % 15 - 7),
                status=Task.STATUS_TODO,
            )

    def test_no_n_plus_one(self, client, setup):
        """The count is the same for fifteen tasks and for sixty.

        Measured rather than capped: an absolute ceiling has to be
        nudged every time a block is added to the page, and a ceiling
        that gets nudged stops guarding anything. What must never
        change is the SHAPE — flat in the number of tasks.
        """
        user, project = setup
        self._seed(user, project, 15)
        client.force_login(user)
        with CaptureQueriesContext(connection) as few:
            assert client.get(reverse("web:my_work")).status_code == 200
        self._seed(user, project, 45)

        with CaptureQueriesContext(connection) as many:
            assert client.get(reverse("web:my_work")).status_code == 200

        assert len(many.captured_queries) == len(few.captured_queries), (
            f"{len(few.captured_queries)} queries for 15 tasks, "
            f"{len(many.captured_queries)} for 60 — N+1 regression."
        )
        # Still a ceiling, loose enough to survive a new block and tight
        # enough that a per-row query on a short list would trip it.
        assert len(many.captured_queries) < 45, f"Got {len(many.captured_queries)} queries — the page got heavy."


@pytest.mark.django_db
class TestEveryOfferedAxisGroups:
    """A picker that offers an axis has to have sections for it.

    My Work built its sections from a hand-written four while the picker
    was built from ``_optional_axes`` — so "Group by: Epic" (and Cycle,
    where cadence runs) rendered an empty page: the tab was offered and
    answered with nothing.
    """

    def test_the_epic_axis_is_offered_and_filled(self, client, setup):
        user, project = setup
        epic = TaskFactory(project=project, kind=Task.KIND_EPIC, status=Task.STATUS_PLANNED, title="Billing")
        TaskFactory(project=project, assignee=user, epic=epic, status=Task.STATUS_TODO)
        client.force_login(user)
        resp = client.get("/my-work/", {"axis": "epic"})
        assert resp.context["list_axis"] == "epic"
        assert "epic" in [option["key"] for option in resp.context["list_axis_options"]]
        sections = client.get("/my-work/", {"axis_only": "epic"}).context["sections"]
        assert [s["label"] for s in sections if s["tasks"]] == ["Billing"]

    def test_every_key_the_picker_offers_has_sections(self, client, setup):
        user, project = setup
        TaskFactory(project=project, assignee=user)
        client.force_login(user)
        resp = client.get("/my-work/")
        offered = [option["key"] for option in resp.context["list_axis_options"]]
        for key in offered:
            sections = client.get("/my-work/", {"axis_only": key}).context["sections"]
            assert any(section["tasks"] for section in sections), key
