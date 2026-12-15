"""Server side of the optimistic inline edits (plan stream S4).

The client shows a pick before the POST answers and rolls it back on a
rejection (``static_src/js/lib/optimistic.js``, covered by vitest). What it
needs from the server is checked here: the row palette in
``{% optimistic_meta %}``, a preview template per picker option, the
``data-optimistic`` opt-in on every inline-edit form, and a rejection that
says why so the toast can explain the rollback.
"""

import json
import re

from django.template import Context, Template
from django.test import RequestFactory
from django.urls import reverse

import pytest

from apps.accounts.tests.factories import UserFactory
from apps.labels.tests.factories import LabelFactory
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.web.templatetags.web_extras import (
    priority_text_classes,
    status_badge_classes,
    status_dot_classes,
    status_sort_rank,
)
from apps.workspaces.tests.factories import WorkspaceFactory, WorkspaceMemberFactory

META_RE = re.compile(r'<script id="acta-optimistic-meta" type="application/json">(.*?)</script>', re.S)


@pytest.fixture
def setup(db):
    """Workspace owner, project and a to-do task.

    Returns:
        Tuple ``(user, project, task)``.
    """
    ws = WorkspaceFactory()
    project = ProjectFactory(workspace=ws)
    task = TaskFactory(project=project, reporter=ws.owner, status=Task.STATUS_TODO)
    return ws.owner, project, task


def _url(name, task):
    """Reverse a task-scoped ``web:`` URL.

    Args:
        name: URL name without the namespace.
        task: The task the URL points at.

    Returns:
        The path.
    """
    return reverse(
        f"web:{name}",
        kwargs={
            "slug_prefix": task.project.slug_prefix,
            "number": task.number,
        },
    )


def _render_meta(user):
    """Render ``{% optimistic_meta %}`` for ``user``.

    Args:
        user: The viewer, or an anonymous user.

    Returns:
        The rendered string.
    """
    request = RequestFactory().get("/")
    request.user = user
    return Template("{% load web_extras %}{% optimistic_meta %}").render(Context({"request": request}))


@pytest.mark.django_db
class TestOptimisticMeta:
    """The row palette the client rebuilds rows from."""

    def test_matches_the_row_filters(self, setup):
        user, _, _ = setup
        meta = json.loads(META_RE.search(_render_meta(user)).group(1))
        assert meta["me"] == user.id
        assert set(meta["status"]) == set(Task.STATUS_VALUES)
        for key, entry in meta["status"].items():
            assert entry["badge"] == status_badge_classes(key)
            assert entry["dot"] == status_dot_classes(key)
            assert entry["rank"] == status_sort_rank(key)
            assert entry["label"] == str(Task.STATUS_LABELS[key])
        assert set(meta["priority"]) == {str(k) for k, _ in Task.PRIORITY_CHOICES}
        assert meta["priority"]["1"]["text"] == priority_text_classes(1)
        assert "<svg" in meta["priority"]["1"]["icon"]
        assert meta["priority"]["0"]["icon"] == ""
        assert "<svg" in meta["priority_none_icon"]

    def test_anonymous_gets_nothing(self, db):
        from django.contrib.auth.models import AnonymousUser

        assert _render_meta(AnonymousUser()) == ""

    def test_page_ships_it(self, client, setup):
        user, _, task = setup
        client.force_login(user)
        body = client.get(_url("task_detail", task)).content.decode()
        assert META_RE.search(body)


@pytest.mark.django_db
class TestPickerPreviews:
    """Each picker option carries the trigger it turns into."""

    def _preview(self, body, field, task, value):
        match = re.search(
            rf'<template data-optimistic-preview="{field}" data-optimistic-task="{task.id}" '
            rf'data-optimistic-value="{re.escape(str(value))}">(.*?)</template>',
            body,
            re.S,
        )
        assert match, f"no {field} preview for {value!r}"
        return match.group(1)

    def test_status(self, client, setup):
        user, _, task = setup
        client.force_login(user)
        body = client.get(_url("task_detail", task)).content.decode()
        assert f'data-optimistic-trigger="status"\n        data-optimistic-task="{task.id}"' in body
        for key in Task.STATUS_VALUES:
            assert str(Task.STATUS_LABELS[key]) in self._preview(body, "status", task, key)
        assert "bg-emerald-100" in self._preview(body, "status", task, Task.STATUS_DONE)
        assert body.count('data-optimistic="status"') == len(Task.STATUS_VALUES)

    def test_priority(self, client, setup):
        user, _, task = setup
        client.force_login(user)
        body = client.get(_url("task_detail", task)).content.decode()
        for key, label in Task.PRIORITY_CHOICES:
            assert label in self._preview(body, "priority", task, key)
        assert "text-red-400" in self._preview(body, "priority", task, Task.URGENT)

    def test_size(self, client, setup):
        user, _, task = setup
        task.size = 3
        task.size_source = "agent"
        task.save()
        client.force_login(user)
        body = client.get(_url("task_detail", task)).content.decode()
        assert ">8<" in self._preview(body, "size", task, 8)
        assert "Set size" in self._preview(body, "size", task, "")
        assert "Estimated by an agent" not in self._preview(body, "size", task, 3)

    def test_assignee(self, client, setup):
        user, project, task = setup
        member = UserFactory()
        WorkspaceMemberFactory(workspace=project.workspace, user=member)
        client.force_login(user)
        body = client.get(_url("task_detail", task)).content.decode()
        assert member.display_name in self._preview(body, "assignee", task, member.id)

    def test_unassign(self, client, setup):
        user, project, task = setup
        task.assignee = user
        task.save()
        client.force_login(user)
        body = client.get(_url("task_detail", task)).content.decode()
        assert "Unassigned" in self._preview(body, "assignee", task, "")

    def test_due_and_labels_opt_in(self, client, setup):
        user, project, task = setup
        label = LabelFactory(workspace=project.workspace, name="ux")
        client.force_login(user)
        body = client.get(_url("task_detail", task)).content.decode()
        assert 'data-optimistic-trigger="due"' in body
        assert 'data-optimistic-empty="Set deadline"' in body
        assert 'data-optimistic="due"' in body
        assert 'data-optimistic="labels"' in body
        assert 'data-label-name="ux"' in body
        assert f'data-label-color="{label.color}"' in body
        assert 'data-label-on="0"' in body

    def test_swapped_cell_keeps_the_previews(self, client, setup):
        user, _, task = setup
        client.force_login(user)
        body = client.post(_url("set_task_status", task), {"status": Task.STATUS_DONE}).content.decode()
        assert 'data-optimistic-trigger="status"' in body
        self._preview(body, "status", task, Task.STATUS_TODO)


@pytest.mark.django_db
class TestContextMenuOptIn:
    """The right-click menu marks every field edit as optimistic."""

    def test_every_field_form(self, client, setup):
        user, project, task = setup
        LabelFactory(workspace=project.workspace)
        client.force_login(user)
        body = client.get(_url("task_context_menu", task)).content.decode()
        for field in [
            "status",
            "priority",
            "size",
            "assignee",
            "due",
            "labels",
        ]:
            assert f'data-optimistic="{field}" data-optimistic-task="{task.id}"' in body, field


@pytest.mark.django_db
class TestRejections:
    """A refused edit leaves the task as it was and says why."""

    def test_required_transition_explains_itself(self, client, setup):
        user, project, task = setup
        project.workspace.required_fields = {"leave_todo": {"assignee": True}}
        project.workspace.save(update_fields=["required_fields"])
        client.force_login(user)
        resp = client.post(_url("set_task_status", task), {"status": Task.STATUS_IN_PROGRESS})
        assert resp.status_code == 422
        data = resp.json()
        assert data["missing"] == ["assignee"]
        assert data["detail"]
        task.refresh_from_db()
        assert task.status == Task.STATUS_TODO

    @pytest.mark.parametrize(
        "name,payload",
        [
            ("set_task_status", {"status": "nope"}),
            ("set_task_priority", {"priority": "9"}),
            ("set_task_size", {"size": "4"}),
            ("set_task_due_date", {"due_date": "tomorrow"}),
            ("set_task_assignee", {"assignee_id": "x"}),
            ("toggle_task_label", {"label_id": "x"}),
        ],
    )
    def test_invalid_value_is_a_client_error_and_changes_nothing(self, client, setup, name, payload):
        user, _, task = setup
        before = Task.objects.values().get(pk=task.pk)
        client.force_login(user)
        resp = client.post(_url(name, task), payload)
        assert resp.status_code == 400
        assert Task.objects.values().get(pk=task.pk) == before
