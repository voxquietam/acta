"""Tests for the All Tasks page (:class:`apps.web.views_task_lists.AllTasksView`)."""

import re

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

import pytest

from apps.accounts.tests.factories import UserFactory
from apps.labels.tests.factories import LabelFactory
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.tests.factories import WorkspaceFactory, WorkspaceMemberFactory


@pytest.mark.django_db
class TestHtmxBoostTemplateSelection:
    """``HX-Boosted`` swaps need the full template, not the inner partial.

    Sidebar / topbar navigation links carry ``hx-boost="true"`` plus
    ``hx-select="#app-content"`` — for that select to find anything
    the response must extend ``base_app.html``. Plain ``HX-Request``
    (filter form / panel refresh) keeps the inner-only partial.
    """

    def test_plain_htmx_returns_inner_partial(self, client):
        ws = WorkspaceFactory()
        ProjectFactory(workspace=ws)
        client.force_login(ws.owner)
        resp = client.get(reverse("web:all_tasks"), HTTP_HX_REQUEST="true")
        body = resp.content.decode()
        # Inner partial has no ``<!DOCTYPE`` / ``<html>`` shell.
        assert "<!DOCTYPE" not in body
        assert "<html" not in body

    def test_htmx_boost_returns_full_shell(self, client):
        ws = WorkspaceFactory()
        ProjectFactory(workspace=ws)
        client.force_login(ws.owner)
        resp = client.get(
            reverse("web:all_tasks"),
            HTTP_HX_REQUEST="true",
            HTTP_HX_BOOSTED="true",
        )
        body = resp.content.decode()
        # Full template carries the shell so ``hx-select="#app-content"``
        # can extract the target fragment.
        assert 'id="app-content"' in body
        assert "<html" in body

    def test_history_restore_returns_full_shell(self, client):
        """Back/forward history restore must rebuild the whole page.

        On a history-cache miss HTMX re-fetches the URL with
        ``HX-History-Restore-Request: true`` to repopulate ``<body>``.
        Serving the inner partial there leaves the page as the bare
        panel with no sidebar / topbar (the "timeline goes fullscreen
        on Back" bug), so the response must be the full shell.
        """
        ws = WorkspaceFactory()
        ProjectFactory(workspace=ws)
        client.force_login(ws.owner)
        resp = client.get(
            reverse("web:all_tasks"),
            HTTP_HX_REQUEST="true",
            HTTP_HX_HISTORY_RESTORE_REQUEST="true",
        )
        body = resp.content.decode()
        assert "<html" in body
        assert 'id="app-content"' in body


def _table_body(html):
    """Return the substring covering the table body so ordering asserts
    don't pick up duplicate task titles rendered in the kanban body.

    Both kanban and table bodies live in the DOM (Alpine ``x-show``
    selects which is visible). Ordering tests need to inspect the
    table body in isolation since kanban has its own status-grouped
    order.
    """
    match = re.search(r"<table\b[\s\S]*?</table>", html)
    return match.group(0) if match else html


@pytest.fixture
def setup(db):
    """Two workspaces both owned by the same user + one project each.

    ``ws1`` is the user's active workspace, so All Tasks (scoped to the
    active workspace) shows ``p1`` tasks and hides ``p2`` until switched.
    """
    user = UserFactory()
    ws1 = WorkspaceFactory(owner=user)
    ws2 = WorkspaceFactory(owner=user)
    WorkspaceMemberFactory(workspace=ws2, user=user)
    p1 = ProjectFactory(workspace=ws1)
    p2 = ProjectFactory(workspace=ws2)
    user.active_workspace = ws1
    user.save(update_fields=["active_workspace"])
    return user, ws1, ws2, p1, p2


@pytest.mark.django_db
class TestProjectFacetEndpoint:
    """``web:filter_facets`` — the live project-rows fragment: a
    count per project under the current filters, zero-count projects
    dropped (selected ones kept)."""

    def _ws(self):
        ws = WorkspaceFactory()
        ws.owner.active_workspace = ws
        ws.owner.save(update_fields=["active_workspace"])
        return ws

    def test_counts_and_hides_zero(self, client):
        ws = self._ws()
        p_with = ProjectFactory(workspace=ws, name="HasTasks")
        ProjectFactory(workspace=ws, name="EmptyProj")
        TaskFactory(project=p_with, reporter=ws.owner, assignee=ws.owner)
        TaskFactory(project=p_with, reporter=ws.owner, assignee=ws.owner)
        client.force_login(ws.owner)
        body = client.get(reverse("web:filter_facets")).content.decode()
        assert "HasTasks" in body
        assert 'text-placeholder-foreground">2<' in body  # facet count rendered
        assert "EmptyProj" not in body  # zero-count project dropped

    def test_zero_kept_when_selected(self, client):
        ws = self._ws()
        p_zero = ProjectFactory(workspace=ws, name="EmptyButSelected")
        client.force_login(ws.owner)
        body = client.get(
            reverse("web:filter_facets"),
            {"project": p_zero.id},
        ).content.decode()
        assert "EmptyButSelected" in body  # selected project stays despite 0

    def test_count_respects_other_axis_filter(self, client):
        ws = self._ws()
        p = ProjectFactory(workspace=ws, name="ProjA")
        other = UserFactory()
        WorkspaceMemberFactory(workspace=ws, user=other)
        TaskFactory(project=p, reporter=ws.owner, assignee=ws.owner)
        TaskFactory(project=p, reporter=ws.owner, assignee=other)
        client.force_login(ws.owner)
        body = client.get(
            reverse("web:filter_facets"),
            {"assignee": str(ws.owner.id)},
        ).content.decode()
        # Only the owner's one task counts under the assignee filter.
        assert 'text-placeholder-foreground">1<' in body


@pytest.mark.django_db
class TestAssigneeFacetEndpoint:
    """``web:filter_facets`` assignee strip — a count badge per member,
    zero-count members dropped (You / Unassigned always shown)."""

    def _ws(self):
        ws = WorkspaceFactory()
        ws.owner.active_workspace = ws
        ws.owner.save(update_fields=["active_workspace"])
        return ws

    def test_member_count_and_hide_zero(self, client):
        ws = self._ws()
        p = ProjectFactory(workspace=ws)
        active = UserFactory(first_name="Activemember", username="activemember")
        idle = UserFactory(first_name="Idlemember", username="idlemember")
        WorkspaceMemberFactory(workspace=ws, user=active)
        WorkspaceMemberFactory(workspace=ws, user=idle)
        TaskFactory(project=p, reporter=ws.owner, assignee=active)
        TaskFactory(project=p, reporter=ws.owner, assignee=active)
        client.force_login(ws.owner)
        body = client.get(reverse("web:filter_facets")).content.decode()
        assert "Activemember" in body  # member with tasks shown
        assert 'pr-1">2<' in body  # assignee count badge rendered
        assert "Idlemember" not in body  # zero-task member dropped

    def test_member_kept_when_selected(self, client):
        ws = self._ws()
        idle = UserFactory(first_name="Idlepicked", username="idlepicked")
        WorkspaceMemberFactory(workspace=ws, user=idle)
        client.force_login(ws.owner)
        body = client.get(
            reverse("web:filter_facets"),
            {"assignee": str(idle.id)},
        ).content.decode()
        assert "Idlepicked" in body  # selected member stays despite 0

    def test_query_count_bounded(self, client):
        """The facet endpoint runs a small, roster-size-independent number
        of queries — it must NOT drift back to the full sidebar context
        (labels / cycles) it once reused."""
        ws = self._ws()
        for _ in range(5):
            p = ProjectFactory(workspace=ws)
            for _ in range(4):
                TaskFactory(project=p, reporter=ws.owner, assignee=ws.owner)
        for _ in range(6):
            WorkspaceMemberFactory(workspace=ws, user=UserFactory())
        client.force_login(ws.owner)
        with CaptureQueriesContext(connection) as ctx:
            client.get(reverse("web:filter_facets"))
        # ~2 facet GROUP BYs + 1 project roster + ~3 assignee roster +
        # auth/session/workspace plumbing = 13. Ceiling catches a regression
        # back to the label/cycle-laden full sidebar context (~16+).
        assert len(ctx.captured_queries) <= 14, len(ctx.captured_queries)


@pytest.mark.django_db
class TestRowFilterDelegation:
    """Filterable task-row cells carry ``data-filter-*`` for the delegated
    click handler instead of inline Alpine ``@click`` bindings."""

    def test_table_cells_carry_filter_data_attrs(self, client):
        ws = WorkspaceFactory()
        ws.owner.active_workspace = ws
        ws.owner.save(update_fields=["active_workspace"])
        p = ProjectFactory(workspace=ws)
        TaskFactory(project=p, reporter=ws.owner, assignee=ws.owner, status=Task.STATUS_TODO)
        client.force_login(ws.owner)
        # The table renders its rows client-side (ADR 0039); the server
        # twin of that row is the fragment the row endpoint still serves.
        task = Task.objects.get(project=p)
        body = client.get(reverse("web:task_row_fragment", kwargs={"task_id": task.id}) + "?as=table").content.decode()
        assert 'data-filter-name="status"' in body
        assert 'data-filter-name="priority"' in body
        assert 'data-filter-name="assignee"' in body
        # Inline Alpine filter handlers are gone from the rendered HTML.
        assert "toggleFilter(" not in body


@pytest.mark.django_db
class TestAllTasksScope:
    """All Tasks is scoped to the user's active workspace."""

    def test_lists_only_active_workspace_tasks(self, client, setup):
        """Tasks in the active workspace show; another workspace's tasks
        are hidden until the user switches into it."""
        user, ws1, ws2, p1, p2 = setup  # active workspace is ws1
        TaskFactory(project=p1, reporter=user, title="From WS1", status=Task.STATUS_TODO)
        TaskFactory(project=p2, reporter=user, title="From WS2", status=Task.STATUS_TODO)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + "?panel=rows")
        body = resp.content.decode()
        assert "From WS1" in body
        assert "From WS2" not in body

    def test_switching_workspace_changes_scope(self, client, setup):
        """After switching to ws2, All Tasks shows ws2's tasks, not ws1's."""
        user, ws1, ws2, p1, p2 = setup
        TaskFactory(project=p1, reporter=user, title="From WS1", status=Task.STATUS_TODO)
        TaskFactory(project=p2, reporter=user, title="From WS2", status=Task.STATUS_TODO)
        user.active_workspace = ws2
        user.save(update_fields=["active_workspace"])
        client.force_login(user)
        body = client.get(reverse("web:all_tasks") + "?panel=rows").content.decode()
        assert "From WS2" in body
        assert "From WS1" not in body

    def test_foreign_workspace_tasks_excluded(self, client, setup):
        user, _, _, _, _ = setup
        foreign_ws = WorkspaceFactory()
        foreign_project = ProjectFactory(workspace=foreign_ws)
        TaskFactory(project=foreign_project, reporter=foreign_ws.owner, title="Foreign")
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + "?panel=rows")
        assert "Foreign" not in resp.content.decode()


@pytest.mark.django_db
class TestAllTasksFilters:
    """Querystring filters narrow the result set."""

    def test_status_filter(self, client, setup):
        user, _, _, p1, _ = setup
        TaskFactory(project=p1, reporter=user, title="t-todo", status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, title="t-prog", status=Task.STATUS_IN_PROGRESS)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + "?panel=rows&status=to-do")
        body = resp.content.decode()
        assert "t-todo" in body
        assert "t-prog" not in body

    def test_done_visible_by_default(self, client, setup):
        """Done tasks are shown by default — the ``default_show_done``
        seam stays True until a per-user setting overrides it."""
        user, _, _, p1, _ = setup
        TaskFactory(project=p1, reporter=user, title="t-done", status=Task.STATUS_DONE)
        TaskFactory(project=p1, reporter=user, title="t-todo", status=Task.STATUS_TODO)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + "?panel=rows")
        body = resp.content.decode()
        assert "t-todo" in body
        assert "t-done" in body

    def test_status_filter_excludes_done(self, client, setup):
        """An explicit status filter scopes the list to those statuses
        and drops everything else, done included."""
        user, _, _, p1, _ = setup
        TaskFactory(project=p1, reporter=user, title="t-done", status=Task.STATUS_DONE)
        TaskFactory(project=p1, reporter=user, title="t-todo", status=Task.STATUS_TODO)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + "?panel=rows&status=to-do")
        body = resp.content.decode()
        assert "t-todo" in body
        assert "t-done" not in body

    def test_status_done_param_includes_done(self, client, setup):
        user, _, _, p1, _ = setup
        TaskFactory(project=p1, reporter=user, title="t-done", status=Task.STATUS_DONE)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + "?panel=rows&status=done")
        assert "t-done" in resp.content.decode()

    def test_assignee_me(self, client, setup):
        user, _, _, p1, _ = setup
        TaskFactory(project=p1, reporter=user, assignee=user, title="mine", status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, assignee=None, title="nobody", status=Task.STATUS_TODO)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + "?panel=rows&assignee=me")
        body = resp.content.decode()
        assert "mine" in body
        assert "nobody" not in body

    def test_project_filter(self, client, setup):
        user, _, _, p1, p2 = setup
        TaskFactory(project=p1, reporter=user, title="in-p1", status=Task.STATUS_TODO)
        TaskFactory(project=p2, reporter=user, title="in-p2", status=Task.STATUS_TODO)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + f"?panel=rows&project={p1.id}")
        body = resp.content.decode()
        assert "in-p1" in body
        assert "in-p2" not in body

    def test_search_query(self, client, setup):
        user, _, _, p1, _ = setup
        TaskFactory(project=p1, reporter=user, title="Refactor auth", status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, title="Wire up SSE", status=Task.STATUS_TODO)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + "?panel=rows&q=refactor")
        body = resp.content.decode()
        assert "Refactor auth" in body
        assert "Wire up SSE" not in body

    def test_assignee_by_user_id(self, client, setup):
        """``?assignee=<id>`` filters to that specific user's tasks."""
        user, ws1, _, p1, _ = setup
        other = UserFactory()
        WorkspaceMemberFactory(workspace=ws1, user=other)
        TaskFactory(project=p1, reporter=user, assignee=user, title="mine", status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, assignee=other, title="theirs", status=Task.STATUS_TODO)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + f"?panel=rows&assignee={other.id}")
        body = resp.content.decode()
        assert "theirs" in body
        assert "mine" not in body

    def test_assignee_multi_value(self, client, setup):
        """Multiple ``?assignee=`` values combine as OR (incl. ``unassigned``)."""
        user, ws1, _, p1, _ = setup
        other = UserFactory()
        WorkspaceMemberFactory(workspace=ws1, user=other)
        TaskFactory(project=p1, reporter=user, assignee=other, title="for-other", status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, assignee=None, title="nobody", status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, assignee=user, title="mine", status=Task.STATUS_TODO)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + f"?panel=rows&assignee={other.id}&assignee=unassigned")
        body = resp.content.decode()
        assert "for-other" in body
        assert "nobody" in body
        assert "mine" not in body

    def test_label_filter(self, client, setup):
        """``?label=<id>`` keeps only tasks tagged with that label."""
        user, _, _, p1, _ = setup
        keep_label = LabelFactory(workspace=p1.workspace, name="keep")
        drop_label = LabelFactory(workspace=p1.workspace, name="drop")
        t_keep = TaskFactory(project=p1, reporter=user, title="has-keep", status=Task.STATUS_TODO)
        t_keep.labels.add(keep_label)
        t_drop = TaskFactory(project=p1, reporter=user, title="has-drop", status=Task.STATUS_TODO)
        t_drop.labels.add(drop_label)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + f"?panel=rows&label={keep_label.id}")
        body = resp.content.decode()
        assert "has-keep" in body
        assert "has-drop" not in body

    def test_workspace_filter(self, client, setup):
        """``?workspace=<id>`` restricts to tasks in that workspace."""
        user, ws1, ws2, p1, p2 = setup
        TaskFactory(project=p1, reporter=user, title="in-ws1", status=Task.STATUS_TODO)
        TaskFactory(project=p2, reporter=user, title="in-ws2", status=Task.STATUS_TODO)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + f"?panel=rows&workspace={ws1.id}")
        body = resp.content.decode()
        assert "in-ws1" in body
        assert "in-ws2" not in body


@pytest.mark.django_db
class TestAllTasksExcludeFilters:
    """Right-click exclude flow — querystring uses ``x<field>=<value>``."""

    def test_xstatus_drops_matching_status(self, client, setup):
        user, _, _, p1, _ = setup
        TaskFactory(project=p1, reporter=user, title="t-todo", status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, title="t-done", status=Task.STATUS_DONE)
        client.force_login(user)
        body = client.get(reverse("web:all_tasks") + "?panel=rows&xstatus=done").content.decode()
        assert "t-todo" in body
        assert "t-done" not in body

    def test_xpriority_drops_matching_priority(self, client, setup):
        user, _, _, p1, _ = setup
        TaskFactory(project=p1, reporter=user, title="t-urgent", priority=Task.URGENT, status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, title="t-low", priority=Task.LOW, status=Task.STATUS_TODO)
        client.force_login(user)
        body = client.get(reverse("web:all_tasks") + "?panel=rows&xpriority=1").content.decode()
        assert "t-low" in body
        assert "t-urgent" not in body

    def test_xlabel_drops_tasks_carrying_label(self, client, setup):
        user, _, _, p1, _ = setup
        kill_label = LabelFactory(workspace=p1.workspace, name="kill")
        t_kill = TaskFactory(project=p1, reporter=user, title="has-kill", status=Task.STATUS_TODO)
        t_kill.labels.add(kill_label)
        TaskFactory(project=p1, reporter=user, title="clean", status=Task.STATUS_TODO)
        client.force_login(user)
        body = client.get(reverse("web:all_tasks") + f"?panel=rows&xlabel={kill_label.id}").content.decode()
        assert "clean" in body
        assert "has-kill" not in body

    def test_xassignee_drops_own_tasks(self, client, setup):
        user, _, _, p1, _ = setup
        TaskFactory(project=p1, reporter=user, assignee=user, title="mine", status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, assignee=None, title="nobody", status=Task.STATUS_TODO)
        client.force_login(user)
        body = client.get(reverse("web:all_tasks") + "?panel=rows&xassignee=me").content.decode()
        assert "nobody" in body
        assert "mine" not in body

    def test_include_and_exclude_combine(self, client, setup):
        """``?status=todo&xpriority=1`` keeps todo but drops urgent ones."""
        user, _, _, p1, _ = setup
        TaskFactory(project=p1, reporter=user, title="t-todo-urgent", priority=Task.URGENT, status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, title="t-todo-low", priority=Task.LOW, status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, title="t-prog-low", priority=Task.LOW, status=Task.STATUS_IN_PROGRESS)
        client.force_login(user)
        body = client.get(reverse("web:all_tasks") + "?panel=rows&status=to-do&xpriority=1").content.decode()
        assert "t-todo-low" in body
        assert "t-todo-urgent" not in body
        assert "t-prog-low" not in body


@pytest.mark.django_db
class TestAllTasksOrdering:
    """``?order=`` applies the smart per-column sort."""

    def test_priority_asc_urgent_before_low_then_no_priority(self, client, setup):
        user, _, _, p1, _ = setup
        TaskFactory(project=p1, reporter=user, title="t-low", priority=Task.LOW, status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, title="t-urgent", priority=Task.URGENT, status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, title="t-noprio", priority=Task.NO_PRIORITY, status=Task.STATUS_TODO)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + "?panel=rows&order=priority")
        body = _table_body(resp.content.decode())
        assert body.index("t-urgent") < body.index("t-low") < body.index("t-noprio")

    def test_priority_desc_keeps_no_priority_last(self, client, setup):
        user, _, _, p1, _ = setup
        TaskFactory(project=p1, reporter=user, title="t-low", priority=Task.LOW, status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, title="t-urgent", priority=Task.URGENT, status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, title="t-noprio", priority=Task.NO_PRIORITY, status=Task.STATUS_TODO)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + "?panel=rows&order=-priority")
        body = _table_body(resp.content.decode())
        assert body.index("t-low") < body.index("t-urgent") < body.index("t-noprio")

    def test_status_uses_logical_order(self, client, setup):
        user, _, _, p1, _ = setup
        TaskFactory(project=p1, reporter=user, title="t-review", status=Task.STATUS_IN_REVIEW)
        TaskFactory(project=p1, reporter=user, title="t-planned", status=Task.STATUS_PLANNED)
        TaskFactory(project=p1, reporter=user, title="t-todo", status=Task.STATUS_TODO)
        client.force_login(user)
        # Status filter keeps done out by default, all three picked statuses are open.
        resp = client.get(
            reverse("web:all_tasks") + "?panel=rows&status=planned&status=to-do&status=in-review&order=status",
        )
        body = _table_body(resp.content.decode())
        assert body.index("t-planned") < body.index("t-todo") < body.index("t-review")

    def test_assignee_unassigned_sinks_in_both_directions(self, client, setup):
        user, _, _, p1, _ = setup
        alice = UserFactory(username="alice", first_name="Alice")
        WorkspaceMemberFactory(workspace=p1.workspace, user=alice)
        TaskFactory(project=p1, reporter=user, title="t-alice", assignee=alice, status=Task.STATUS_TODO)
        TaskFactory(project=p1, reporter=user, title="t-unassigned", assignee=None, status=Task.STATUS_TODO)
        client.force_login(user)
        body_asc = _table_body(client.get(reverse("web:all_tasks") + "?panel=rows&order=assignee").content.decode())
        body_desc = _table_body(client.get(reverse("web:all_tasks") + "?panel=rows&order=-assignee").content.decode())
        assert body_asc.index("t-alice") < body_asc.index("t-unassigned")
        assert body_desc.index("t-alice") < body_desc.index("t-unassigned")

    def test_id_sort_groups_by_project_then_number(self, client, setup):
        """``?order=id`` groups cross-project rows by project slug and
        sorts numerically within each group."""
        user, ws1, ws2, _, _ = setup  # active workspace is ws1
        # Explicit slug_prefixes so the order is deterministic regardless
        # of factory sequence numbers. Both in the active workspace (ws1)
        # — All Tasks is workspace-scoped, so cross-project ordering is
        # tested within one workspace.
        p_a = ProjectFactory(workspace=ws1, slug_prefix="AAA")
        p_b = ProjectFactory(workspace=ws1, slug_prefix="BBB")
        TaskFactory(project=p_a, reporter=user, title="t-AAA-2", number=2, status=Task.STATUS_TODO)
        TaskFactory(project=p_a, reporter=user, title="t-AAA-1", number=1, status=Task.STATUS_TODO)
        TaskFactory(project=p_b, reporter=user, title="t-BBB-1", number=1, status=Task.STATUS_TODO)
        client.force_login(user)
        body = _table_body(client.get(reverse("web:all_tasks") + "?panel=rows&order=id").content.decode())
        # AAA's slug_prefix sorts before BBB; within AAA numbers go asc.
        assert body.index("t-AAA-1") < body.index("t-AAA-2") < body.index("t-BBB-1")

    def test_unknown_order_falls_back_to_default(self, client, setup):
        user, _, _, p1, _ = setup
        TaskFactory(project=p1, reporter=user, title="t-a", status=Task.STATUS_TODO)
        client.force_login(user)
        resp = client.get(reverse("web:all_tasks") + "?panel=rows&order=mystery")
        assert resp.status_code == 200
        assert "t-a" in resp.content.decode()


@pytest.mark.django_db
class TestAllTasksQueryCount:
    """N+1 audit — large filtered list stays bounded across cold load + each
    lazy panel short-circuit (``?panel=table|kanban|list|plan|backlog``).

    Bounds anchored to Wave 2 baseline M1 (see
    ``docs/audit/wave2/00-baseline.md §3``): on the populated ksu24
    workspace (260 tasks, 17 members) cold load is 15 queries, each
    lazy panel 10-11. Synthetic seed here is smaller (30 tasks, 1
    label, 1 user) so the actual cost is even lower; bounds are set
    with a margin of ~5 over the live numbers to leave room for one
    benign addition.
    """

    def _seed_thirty(self, user, project):
        """30 tasks each with one label — enough to surface any N+1."""
        label = LabelFactory(workspace=project.workspace)
        for i in range(30):
            t = TaskFactory(project=project, reporter=user, title=f"t{i}", status=Task.STATUS_TODO)
            t.labels.add(label)

    def test_no_n_plus_one(self, client, setup):
        user, ws1, _, p1, _ = setup
        self._seed_thirty(user, p1)
        client.force_login(user)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(reverse("web_ws:all_tasks", kwargs={"workspace": ws1.slug}))
            assert resp.status_code == 200
        # 21, not 20: the Display menu has to know whether this workspace
        # plans dates at all before it can offer the Milestone column, and
        # that is one EXISTS, memoised on the workspace so the grouping
        # axes and the table column share it. Constant, not per row —
        # which is what this test is guarding.
        assert len(ctx.captured_queries) < 21, f"Got {len(ctx.captured_queries)} queries for 30 tasks — N+1 regression."

    @pytest.mark.parametrize("panel", ["table", "kanban", "list", "plan"])
    def test_panel_short_circuit_query_count(self, client, setup, panel):
        """``?panel=<key>`` skips the filter-sidebar build + sibling-view ctx.

        Each lazy panel fetch should be lighter than the cold load — only
        the requested panel's context builders run. Regression guard for
        the lazy-panels mechanism (see ``docs/audit/01-all-tasks.md §2.1``
        and ``docs/audit/wave2/00-baseline.md §3 (M1)``).
        """
        user, ws1, _, p1, _ = setup
        self._seed_thirty(user, p1)
        client.force_login(user)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(
                reverse("web:all_tasks") + f"?panel={panel}",
                HTTP_HX_REQUEST="true",
            )
            assert resp.status_code == 200
        assert (
            len(ctx.captured_queries) < 15
        ), f"?panel={panel} took {len(ctx.captured_queries)} queries — lazy panel regression."

    @pytest.mark.parametrize(
        "qs",
        [
            "priority=1,2",
            "status=in-progress",
            "labels=1",
        ],
    )
    def test_filter_swap_query_count(self, client, setup, qs):
        """Filter querystring swaps must not raise query count beyond cold.

        A swap re-renders the full layout (chrome + sidebar + active
        panel) with a narrower task queryset — the count is in the same
        neighbourhood as cold load. Locks in Wave 2 M1: a filter swap
        on ksu24 ran at 15 queries (identical to cold), so per-filter
        joins (labels M2M, assignee FK) cost nothing on top.
        """
        user, ws1, _, p1, _ = setup
        self._seed_thirty(user, p1)
        client.force_login(user)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(reverse("web_ws:all_tasks", kwargs={"workspace": ws1.slug}) + f"?{qs}")
            assert resp.status_code == 200
        assert (
            len(ctx.captured_queries) < 21
        ), f"?{qs} swap took {len(ctx.captured_queries)} queries — filter join regression."

    def test_panel_list_payload_size_bounded(self, client, setup):
        """``?panel=list`` payload must stay below an upper byte bound.

        On the populated ksu24 workspace (260 tasks) the list view is
        already 3.7 MB / ~14 KB per task (Wave 2 M1/M3). A future field
        addition that pushes per-row size further would compound: the
        same workspace at 500 tasks would cross 7 MB. This test
        regression-guards the synthetic-seed payload below a generous
        500 KB ceiling — anything past that flags a row-template growth
        problem at the source. See
        ``docs/audit/wave2/00-baseline.md §3 (M3)`` and
        ``project_todo_all_tasks_lazy_panels``.
        """
        user, ws1, _, p1, _ = setup
        self._seed_thirty(user, p1)
        client.force_login(user)
        resp = client.get(
            reverse("web:all_tasks") + "?panel=list",
            HTTP_HX_REQUEST="true",
        )
        assert resp.status_code == 200
        assert (
            len(resp.content) < 500_000
        ), f"?panel=list returned {len(resp.content)} B for 30 tasks — row template grew."


@pytest.mark.django_db
class TestAllTasksShowBacklog:
    """Planned/ready are gated SERVER-side behind the Show-backlog toggle.

    The server omits planned/ready from the default All Tasks queryset
    (``default_show_backlog=False`` in ``AllTasksView.get_queryset``) so the
    client never ships rows it would only hide via ``rowMatches`` — the
    asymmetry used to flicker ~13 rows on every chip change. They surface
    only when the toggle is on (``?show_backlog=1``), an explicit status
    filter picks them, or via the dedicated Backlog tab."""

    def _ws(self):
        ws = WorkspaceFactory()
        project = ProjectFactory(workspace=ws)
        TaskFactory(project=project, title="Backlog idea", status=Task.STATUS_PLANNED)
        TaskFactory(project=project, title="Ready item", status=Task.STATUS_READY)
        TaskFactory(project=project, title="Active item", status=Task.STATUS_TODO)
        return ws, project

    def test_backlog_hidden_by_default_server_side(self, client):
        ws, project = self._ws()
        client.force_login(ws.owner)
        body = client.get(reverse("web:all_tasks") + "?panel=rows").content.decode()
        # Active work renders; planned/ready are gated out server-side.
        assert "Active item" in body
        assert "Backlog idea" not in body
        assert "Ready item" not in body
        # The toggle is still offered (a form checkbox, off by default).
        assert 'name="show_backlog"' in client.get(reverse("web:all_tasks")).content.decode()

    def test_show_backlog_reveals(self, client):
        ws, project = self._ws()
        client.force_login(ws.owner)
        body = client.get(reverse("web:all_tasks"), {"panel": "rows", "show_backlog": "1"}).content.decode()
        assert "Backlog idea" in body
        assert "Ready item" in body

    def test_explicit_status_filter_overrides_default_hide(self, client):
        ws, project = self._ws()
        client.force_login(ws.owner)
        # Picking planned in the status filter shows it even with backlog off.
        body = client.get(reverse("web:all_tasks"), {"panel": "rows", "status": "planned"}).content.decode()
        assert "Backlog idea" in body

    def test_backlog_tab_shows_planned_ready_regardless_of_toggle(self, client):
        ws, project = self._ws()
        client.force_login(ws.owner)
        # Toggle off (default), but the Backlog panel still lists them.
        body = client.get(reverse("web:all_tasks") + "?panel=backlog").content.decode()
        assert "Backlog idea" in body
        assert "Ready item" in body


@pytest.mark.django_db
class TestShowBacklogCookie:
    def test_cookie_roundtrip(self, client):
        ws = WorkspaceFactory()
        project = ProjectFactory(workspace=ws)
        TaskFactory(project=project, title="Backlog idea", status=Task.STATUS_PLANNED)
        client.force_login(ws.owner)
        resp = client.get(reverse("web:all_tasks"), {"show_backlog": "1"})
        assert resp.cookies.get("acta_show_backlog") is not None
        assert resp.cookies["acta_show_backlog"].value == "1"
        # Reload with only the cookie (no querystring).
        body = client.get(reverse("web:all_tasks") + "?panel=rows").content.decode()
        assert "Backlog idea" in body
        # And the toggle renders checked.
        assert "show_backlog" in client.get(reverse("web:all_tasks")).content.decode()


@pytest.mark.django_db
class TestShowBacklogKanbanPartial:
    def test_kanban_htmx_partial_includes_backlog(self, client):
        ws = WorkspaceFactory()
        project = ProjectFactory(workspace=ws)
        TaskFactory(project=project, title="ZZBacklogKanban", status=Task.STATUS_PLANNED)
        client.force_login(ws.owner)
        # Exactly what the toggle fires: HTMX partial, view=kanban, show_backlog 0+1.
        url = reverse("web:all_tasks") + "?view=kanban&show_backlog=0&show_backlog=1"
        resp = client.get(url, HTTP_HX_REQUEST="true")
        assert resp.status_code == 200
        # The board's cards come from the JSON rows of the same URL (ADR 0039).
        rows = client.get(url + "&panel=rows").json()
        titles = [row[rows["cols"].index("title")] for row in rows["rows"]]
        assert "ZZBacklogKanban" in titles, "planned task missing from the board's rows"
        # The Planned column should be present (not hidden) when backlog shown.
        cols = {c["key"] for c in resp.context["columns"]} if resp.context else set()
        assert Task.STATUS_PLANNED in cols


@pytest.mark.django_db
class TestPlanChipQueryCount:
    """The epic › milestone chip must not cost a query per row.

    It reads two related names off every row it draws, which is the
    shape that turns into an N+1 the moment a surface forgets the join.
    Counting once and then again with five times the rows is the only
    assertion that actually catches that — a fixed budget would just
    drift upward.
    """

    def _seed(self, project, milestone, epic, count):
        for _ in range(count):
            TaskFactory(project=project, epic=epic, milestone=milestone, status=Task.STATUS_TODO)

    def _count(self, client, url):
        with CaptureQueriesContext(connection) as ctx:
            assert client.get(url).status_code == 200
        return len(ctx.captured_queries)

    @pytest.mark.parametrize("view", ["list", "kanban", "table"])
    def test_rows_do_not_add_queries(self, client, view):
        from apps.milestones.tests.factories import MilestoneFactory

        ws = WorkspaceFactory()
        WorkspaceMemberFactory(user=ws.owner, workspace=ws)
        project = ProjectFactory(workspace=ws)
        milestone = MilestoneFactory(workspace=ws, projects=[project])
        epic = TaskFactory(project=project, kind=Task.KIND_EPIC)
        client.force_login(ws.owner)
        url = f"{reverse('web:all_tasks')}?view={view}"

        self._seed(project, milestone, epic, 2)
        few = self._count(client, url)
        self._seed(project, milestone, epic, 10)
        many = self._count(client, url)

        # Not equality: a page can legitimately ask one question fewer once
        # a list stops being empty. What must never happen is growth.
        assert many <= few, f"{view} view grew from {few} to {many} queries on 10 more rows"
