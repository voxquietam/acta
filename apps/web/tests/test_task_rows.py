"""Tests for the virtual table's JSON rows (``?panel=rows``, ADR 0039)."""

import datetime
import json

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

import pytest

from apps.labels.tests.factories import LabelFactory
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.web.task_rows import COLUMNS, FLAG_ARCHIVED, FLAG_BLOCKED, FLAG_BLOCKING, FLAG_SIZE_AGENT
from apps.workspaces.tests.factories import WorkspaceFactory


def _rows(response):
    """Decode a rows response into ``{task_id: {column: value}}``.

    Args:
        response: A 200 response from ``?panel=rows``.

    Returns:
        The payload and the rows keyed by task id.
    """
    payload = json.loads(response.content)
    rows = {row[0]: dict(zip(payload["cols"], row, strict=True)) for row in payload["rows"]}
    return payload, rows


@pytest.fixture
def board(client):
    """A workspace with one project, its owner logged in.

    Returns:
        ``(workspace, project, client)``.
    """
    ws = WorkspaceFactory()
    project = ProjectFactory(
        workspace=ws,
        slug_prefix="ROW",
    )
    client.force_login(ws.owner)
    return ws, project, client


@pytest.mark.django_db
class TestAllTasksRows:
    """``/tasks/?panel=rows`` answers the All Tasks table's rows as JSON."""

    def test_rows_carry_every_column_and_the_lookups(self, board):
        ws, project, client = board
        label = LabelFactory(
            workspace=ws,
            name="bug",
        )
        task = TaskFactory(
            project=project,
            title="Fix login",
            description="Users cannot SIGN IN after reset",
            status=Task.STATUS_TODO,
            priority=2,
            size=3,
            assignee=ws.owner,
            due_date=timezone.localdate(),
        )
        task.labels.add(label)

        resp = client.get(reverse("web:all_tasks") + "?panel=rows")

        assert resp.status_code == 200
        assert resp["Content-Type"] == "application/json"
        payload, rows = _rows(resp)
        assert payload["cols"] == COLUMNS
        row = rows[task.id]
        assert row["title"] == "Fix login"
        assert row["status"] == "to-do"
        assert row["priority"] == 2
        assert row["size"] == 3
        assert row["assignee"] == ws.owner.id
        assert row["project"] == project.id
        assert row["labels"] == [label.id]
        assert row["due"] == timezone.localdate().isoformat()
        assert row["text"] == "users cannot sign in after reset"
        assert payload["users"][str(ws.owner.id)][0] == ws.owner.display_name
        assert payload["labels"][str(label.id)] == ["bug", label.color]
        name, prefix, _ws_name, _icon, _icon_class, task_url, menu_url = payload["projects"][str(project.id)]
        assert (name, prefix) == (project.name, "ROW")
        assert payload["placeholder"] in task_url
        assert task_url.replace(payload["placeholder"], str(task.number)) == f"/{ws.slug}/projects/ROW/{task.number}/"
        assert menu_url.replace(payload["placeholder"], str(task.number)).endswith(f"/ROW/{task.number}/context-menu/")

    def test_flags_mirror_the_model_properties(self, board):
        _ws, project, client = board
        blocker = TaskFactory(
            project=project,
            status=Task.STATUS_TODO,
        )
        blocked = TaskFactory(
            project=project,
            status=Task.STATUS_TODO,
        )
        blocker.blocks.add(blocked)

        _payload, rows = _rows(client.get(reverse("web:all_tasks") + "?panel=rows"))

        assert rows[blocker.id]["flags"] & FLAG_BLOCKING
        assert not rows[blocker.id]["flags"] & FLAG_BLOCKED
        assert rows[blocked.id]["flags"] & FLAG_BLOCKED
        assert blocked.is_blocked and blocker.is_blocking

    def test_follows_the_page_filters_and_order(self, board):
        _ws, project, client = board
        TaskFactory(
            project=project,
            title="b",
            status=Task.STATUS_TODO,
        )
        TaskFactory(
            project=project,
            title="a",
            status=Task.STATUS_TODO,
        )
        TaskFactory(
            project=project,
            title="c",
            status=Task.STATUS_DONE,
        )
        TaskFactory(
            project=project,
            title="archived",
            status=Task.STATUS_TODO,
            archived_at=timezone.now(),
        )

        payload, _rows_by_id = _rows(
            client.get(reverse("web:all_tasks") + "?panel=rows&status=to-do&order=title"),
        )

        assert [row[COLUMNS.index("title")] for row in payload["rows"]] == [
            "a",
            "b",
        ]

    def test_archived_rows_carry_the_flag_when_shown(self, board):
        _ws, project, client = board
        task = TaskFactory(
            project=project,
            archived_at=timezone.now(),
        )

        _payload, rows = _rows(client.get(reverse("web:all_tasks") + "?panel=rows&show_archived=1"))

        assert rows[task.id]["flags"] & FLAG_ARCHIVED

    def test_ids_narrows_to_the_asked_tasks_through_the_filters(self, board):
        _ws, project, client = board
        todo = TaskFactory(
            project=project,
            status=Task.STATUS_TODO,
        )
        done = TaskFactory(
            project=project,
            status=Task.STATUS_DONE,
        )
        TaskFactory(project=project)

        _payload, rows = _rows(
            client.get(reverse("web:all_tasks") + f"?panel=rows&status=to-do&ids={todo.id},{done.id},x"),
        )

        assert set(rows) == {
            todo.id,
        }

    def test_query_count_does_not_grow_with_rows(self, board):
        ws, project, client = board
        url = reverse("web:all_tasks") + "?panel=rows"

        def count():
            with CaptureQueriesContext(connection) as ctx:
                client.get(url)
            return len(ctx.captured_queries)

        label = LabelFactory(workspace=ws)
        for _ in range(3):
            TaskFactory(
                project=project,
                assignee=ws.owner,
            ).labels.add(label)
        count()
        few = count()
        for _ in range(12):
            TaskFactory(
                project=ProjectFactory(workspace=ws),
                assignee=ws.owner,
            ).labels.add(label)
        assert count() == few

    def test_answers_304_to_a_matching_etag(self, board):
        _ws, project, client = board
        TaskFactory(project=project)
        url = reverse("web:all_tasks") + "?panel=rows"

        first = client.get(url)
        again = client.get(url, HTTP_IF_NONE_MATCH=first["ETag"])

        assert again.status_code == 304
        TaskFactory(project=project)
        assert client.get(url, HTTP_IF_NONE_MATCH=first["ETag"]).status_code == 200

    def test_other_workspaces_stay_out(self, board):
        _ws, project, client = board
        mine = TaskFactory(project=project)
        theirs = TaskFactory(project=ProjectFactory())

        _payload, rows = _rows(client.get(reverse("web:all_tasks") + "?panel=rows"))

        assert mine.id in rows
        assert theirs.id not in rows


@pytest.mark.django_db
class TestProjectRows:
    """``/projects/<key>/?panel=rows`` answers one project's table rows."""

    def test_only_this_projects_tasks(self, board):
        ws, project, client = board
        here = TaskFactory(project=project)
        elsewhere = TaskFactory(project=ProjectFactory(workspace=ws))

        resp = client.get(reverse("web:project_detail", kwargs={"slug_prefix": "ROW"}) + "?panel=rows")

        assert resp.status_code == 200
        _payload, rows = _rows(resp)
        assert here.id in rows
        assert elsewhere.id not in rows


@pytest.mark.django_db
class TestTableShell:
    """The table renders an empty virtual body plus its config, no rows."""

    def test_table_panel_has_no_server_rows(self, board):
        _ws, project, client = board
        task = TaskFactory(project=project)

        resp = client.get(reverse("web:all_tasks") + "?view=table&panel=table")

        body = resp.content.decode()
        assert "data-vtable" in body
        assert "data-vtable-config" in body
        assert f'data-task-id="{task.id}"' not in body

    def test_table_render_does_not_load_the_tasks(self, board):
        _ws, project, client = board
        url = reverse("web:all_tasks") + "?view=table&panel=table"
        TaskFactory(project=project)

        def count():
            with CaptureQueriesContext(connection) as ctx:
                client.get(url)
            # The sidebar's favourite tasks are page chrome, not table rows.
            return [
                q["sql"]
                for q in ctx.captured_queries
                if 'FROM "tasks_task"' in q["sql"] and "favourite" not in q["sql"]
            ]

        assert count() == []


def _task_queries(client, url):
    """Return the task-table SQL a GET of ``url`` runs, page chrome aside.

    Args:
        client: A logged-in test client.
        url: The URL to fetch.

    Returns:
        The SQL strings that read ``tasks_task`` for anything but the
        sidebar's favourites.
    """
    with CaptureQueriesContext(connection) as ctx:
        assert client.get(url).status_code == 200
    return [q["sql"] for q in ctx.captured_queries if 'FROM "tasks_task"' in q["sql"] and "favourite" not in q["sql"]]


@pytest.mark.django_db
class TestPayloadDetails:
    """The lookups carry what the list and the board group and draw by."""

    def test_milestone_cycle_and_agent_size(self, board):
        from apps.cycles.tests.factories import CycleFactory
        from apps.milestones.tests.factories import MilestoneFactory

        ws, project, client = board
        milestone = MilestoneFactory(
            workspace=ws,
            projects=[
                project,
            ],
            closed_at=timezone.now(),
        )
        cycle = CycleFactory(
            workspace=ws,
            status="active",
        )
        task = TaskFactory(
            project=project,
            milestone=milestone,
            cycle=cycle,
            size=3,
            size_source="agent",
        )

        payload, rows = _rows(client.get(reverse("web:all_tasks") + "?panel=rows"))

        assert payload["milestones"][str(milestone.id)][2:] == [milestone.target_date.isoformat(), True]
        assert payload["cycles"][str(cycle.id)][2] == "active"
        assert rows[task.id]["flags"] & FLAG_SIZE_AGENT


@pytest.mark.django_db
class TestListAndBoardShells:
    """All Tasks' list and board render a shell; the rows come as JSON."""

    def test_list_panel_is_a_shell_with_its_config(self, board):
        _ws, project, client = board
        task = TaskFactory(project=project)

        resp = client.get(reverse("web:all_tasks") + "?view=list&panel=list")

        body = resp.content.decode()
        assert "data-vlist" in body
        assert "data-vtable-config" in body
        assert f'data-task-id="{task.id}"' not in body
        assert resp.context["vlist"] is True

    def test_list_render_does_not_load_the_tasks(self, board):
        _ws, project, client = board
        TaskFactory(project=project)

        assert _task_queries(client, reverse("web:all_tasks") + "?view=list&panel=list") == []

    def test_board_columns_are_counted_not_rendered(self, board):
        _ws, project, client = board
        TaskFactory.create_batch(3, project=project, status=Task.STATUS_TODO)
        done = TaskFactory(project=project, status=Task.STATUS_DONE)
        url = reverse("web:all_tasks") + "?view=kanban&panel=kanban"

        resp = client.get(url)

        body = resp.content.decode()
        counts = {column["key"]: column["count"] for column in resp.context["columns"]}
        assert counts[Task.STATUS_TODO] == 3
        assert counts[Task.STATUS_DONE] == 1
        assert "data-vboard" in body
        assert f'data-task-id="{done.id}"' not in body
        # One grouped count, never the task list itself.
        queries = _task_queries(client, url)
        assert len(queries) == 1
        assert "COUNT(" in queries[0]

    def test_a_board_in_lanes_keeps_server_cards(self, board):
        _ws, project, client = board
        task = TaskFactory(project=project, status=Task.STATUS_TODO)

        resp = client.get(reverse("web:all_tasks") + "?view=kanban&panel=kanban&lanes=milestone")

        body = resp.content.decode()
        assert "data-vboard" not in body
        assert f'data-task-id="{task.id}"' in body


@pytest.mark.django_db
class TestProjectListAndBoard:
    """A project's list and board render a shell too; its board ages cards."""

    @staticmethod
    def _url(project, **params):
        """Return the project page URL with ``params`` as its query."""
        query = "&".join(f"{key}={value}" for key, value in params.items())
        return reverse("web:project_detail", kwargs={"slug_prefix": project.slug_prefix}) + "?" + query

    def test_board_is_a_shell_that_asks_for_aging(self, board):
        _ws, project, client = board
        TaskFactory.create_batch(2, project=project, status=Task.STATUS_TODO)
        url = self._url(project, view="kanban", panel="kanban")

        resp = client.get(url)

        body = resp.content.decode()
        assert "data-vboard" in body
        assert '"aging":{' in body
        assert {column["key"]: column["count"] for column in resp.context["columns"]}[Task.STATUS_TODO] == 2
        # The cards' titles are never read: only a grouped count runs.
        assert not [sql for sql in _task_queries(client, url) if '"tasks_task"."title"' in sql]

    def test_list_is_a_shell(self, board):
        _ws, project, client = board
        task = TaskFactory(project=project)

        resp = client.get(self._url(project, view="list", panel="list"))

        assert resp.context["vlist"] is True
        assert f'data-task-id="{task.id}"' not in resp.content.decode()

    def test_rows_carry_the_last_status_change_on_request(self, board):
        from apps.activity.models import ActivityLog

        ws, project, client = board
        moved = TaskFactory(project=project, status=Task.STATUS_IN_PROGRESS)
        still = TaskFactory(project=project, status=Task.STATUS_TODO)
        for days_ago in (
            9,
            4,
        ):
            entry = ActivityLog.objects.create(
                workspace=ws,
                actor=ws.owner,
                target_type=ActivityLog.TARGET_TASK,
                target_id=moved.id,
                event_type="task.status_changed",
            )
            ActivityLog.objects.filter(pk=entry.pk).update(
                created_at=timezone.now() - datetime.timedelta(days=days_ago),
            )

        plain = client.get(self._url(project, panel="rows")).json()
        aged = client.get(self._url(project, panel="rows", aging=1)).json()

        assert "since" not in plain
        expected = (timezone.now() - datetime.timedelta(days=4)).date().isoformat()
        assert aged["since"] == {str(moved.id): expected}
        assert str(still.id) not in aged["since"]

    def test_aging_costs_one_query_whatever_the_rows(self, board):
        _ws, project, client = board
        TaskFactory.create_batch(2, project=project)
        url = self._url(project, panel="rows")

        def count(extra):
            with CaptureQueriesContext(connection) as ctx:
                client.get(url + extra)
            return len(ctx.captured_queries)

        count("")
        before = count("&aging=1") - count("")
        TaskFactory.create_batch(5, project=project)
        assert count("&aging=1") - count("") == before == 1


def _shell_config(response):
    """Return the parsed ``data-vtable-config`` script of a rendered shell."""
    body = response.content.decode()
    head, _, rest = body.partition("data-vtable-config>")
    return json.loads(rest.partition("</script>")[0])


@pytest.mark.django_db
class TestShellRowsUrl:
    """Each shell names its own rows URL; a boosted swap cannot derive it."""

    def test_the_kanban_shell_carries_its_page_rows_url(self, board):
        _ws, _project, client = board

        resp = client.get(reverse("web:all_tasks") + "?view=kanban&panel=kanban&axis_only=status")

        assert _shell_config(resp)["rowsUrl"] == resp.wsgi_request.path + "?view=kanban&panel=rows"

    def test_the_project_list_shell_carries_its_page_rows_url(self, board):
        _ws, project, client = board
        url = reverse("web:project_detail", kwargs={"slug_prefix": project.slug_prefix})

        resp = client.get(url + "?view=list", follow=True)

        assert _shell_config(resp)["rowsUrl"] == resp.wsgi_request.path + "?view=list&panel=rows"


@pytest.mark.django_db
class TestMyWorkRows:
    """My Work's grouped list reads the same JSON rows."""

    def test_rows_are_the_viewers_own(self, board):
        ws, project, client = board
        ws.owner.active_workspace = ws
        ws.owner.save(update_fields=["active_workspace"])
        mine = TaskFactory(project=project, assignee=ws.owner)
        TaskFactory(project=project)

        _payload, rows = _rows(client.get(reverse("web:my_work") + "?panel=rows"))

        assert list(rows) == [mine.id]

    def test_page_ships_a_list_shell_that_keeps_recently_done(self, board):
        ws, project, client = board
        ws.owner.active_workspace = ws
        ws.owner.save(update_fields=["active_workspace"])
        task = TaskFactory(project=project, assignee=ws.owner)

        resp = client.get(reverse("web:my_work"))

        assert resp.context["vlist"] is True
        assert resp.context["has_any_tasks"] is True
        body = resp.content.decode()
        config = json.loads(body.split("data-vtable-config>", 1)[1].split("</script>", 1)[0])
        assert config["keepEmpty"] == ["recently_done"]
        assert config["axis"] == "deadline"
        assert f'data-task-id="{task.id}"' not in body.split("data-vlist-root", 1)[1]
