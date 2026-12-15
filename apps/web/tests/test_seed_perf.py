"""Tests for the ``seed_perf`` management command (performance bench, S0)."""

from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError

import pytest

from apps.accounts.tests.factories import UserFactory
from apps.activity.models import ActivityLog
from apps.labels.models import Label
from apps.notifications.models import Notification
from apps.projects.models import Project
from apps.tasks.models import Task
from apps.workspaces.models import Workspace, WorkspaceMember
from apps.workspaces.tests.factories import WorkspaceFactory

SMALL = {
    "projects": 2,
    "tasks_per_project": 20,
    "members": 3,
}


def seed(**overrides):
    """Run ``seed_perf`` with small sizes and return its output.

    Args:
        **overrides: Options that replace the small defaults.

    Returns:
        Everything the command wrote to stdout.
    """
    out = StringIO()
    call_command("seed_perf", stdout=out, **{**SMALL, **overrides})
    return out.getvalue()


@pytest.mark.django_db
class TestSeedPerf:
    """Shape, determinism and safety of the bench seed."""

    def test_creates_the_requested_shape(self):
        """Projects, tasks, members, labels and side tables all get rows."""
        seed()
        ws = Workspace.objects.get(slug="perf")
        assert ws.owner.username == "perf-1"
        assert WorkspaceMember.objects.filter(workspace=ws).count() == 3
        assert Project.objects.filter(workspace=ws).count() == 2
        assert Label.objects.filter(workspace=ws).count() == 12
        tasks = Task.objects.filter(project__workspace=ws)
        assert tasks.count() == 40
        assert tasks.filter(kind=Task.KIND_EPIC).count() == 10
        assert ActivityLog.objects.filter(workspace=ws).count() >= 40
        assert Notification.objects.filter(workspace=ws, recipient=ws.owner).count() == 40

    def test_task_numbers_and_counters_are_consistent(self):
        """Numbers run 1..N per project and the counter points past the last one."""
        seed()
        for project in Project.objects.filter(workspace__slug="perf"):
            numbers = sorted(project.tasks.values_list("number", flat=True))
            assert numbers == list(range(1, 21))
            assert project.next_task_number == 21

    def test_second_run_is_a_no_op(self):
        """A complete seed is detected and left untouched."""
        seed()
        first_ids = set(Task.objects.values_list("pk", flat=True))
        output = seed()
        assert "nothing to do" in output
        assert set(Task.objects.values_list("pk", flat=True)) == first_ids

    def test_is_deterministic(self):
        """Two seeds produce the same titles and statuses in the same order."""
        seed()
        first = list(Task.objects.order_by("project__slug_prefix", "number").values_list("title", "status"))
        seed(reset=True)
        second = list(Task.objects.order_by("project__slug_prefix", "number").values_list("title", "status"))
        assert first == second

    def test_size_change_rebuilds(self):
        """A seed of another size is dropped and rebuilt, not mixed."""
        seed()
        seed(tasks_per_project=30)
        assert Task.objects.filter(project__workspace__slug="perf").count() == 60

    def test_refuses_a_workspace_it_did_not_create(self):
        """A real workspace that shares the slug is never deleted."""
        WorkspaceFactory(slug="perf", owner=UserFactory(username="alice"))
        with pytest.raises(CommandError, match="not created by seed_perf"):
            seed()
        assert Workspace.objects.filter(slug="perf", owner__username="alice").exists()

    def test_refuses_production_settings(self, settings):
        """The command never runs with the production settings module."""
        settings.SETTINGS_MODULE = "acta.settings.prod"
        with pytest.raises(CommandError, match="production"):
            seed()
