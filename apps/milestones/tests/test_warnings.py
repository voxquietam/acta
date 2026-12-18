"""Early warning when a milestone's forecast slips past its date (ADR 0046)."""

import datetime

from django.core.cache import cache
from django.utils import timezone

import pytest

from apps.milestones import services
from apps.milestones.tests.factories import MilestoneFactory
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory


@pytest.fixture(autouse=True)
def _clear_cache():
    """Warnings are cached per day; keep tests apart."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def project(db):
    """A project to attach milestones to."""
    return ProjectFactory()


def _milestone(project, days):
    """Return a milestone ``days`` from today with one open task in it."""
    milestone = MilestoneFactory(
        workspace=project.workspace,
        projects=[project],
        target_date=timezone.localdate() + datetime.timedelta(days=days),
    )
    TaskFactory(project=project, milestone=milestone, status=Task.STATUS_TODO)
    return milestone


def test_a_date_passed_with_work_open_is_overdue(project):
    milestone = _milestone(project, -3)
    warning = services.forecast_warning(milestone)
    assert warning["reason"] == "overdue"
    assert warning["id"] == milestone.id
    assert warning["open"] == 1


def test_a_closed_milestone_never_warns(project):
    milestone = _milestone(project, -3)
    milestone.closed_at = timezone.now()
    milestone.save()
    assert services.forecast_warning(milestone) is None


def test_too_little_history_is_no_warning(project):
    """A forecast that cannot run yet is not a reason to alarm anyone."""
    assert services.forecast_warning(_milestone(project, 10)) is None


def test_warnings_list_the_workspace_and_skip_other_workspaces(project):
    late = _milestone(project, -1)
    _milestone(ProjectFactory(), -1)
    rows = services.milestone_warnings([project.workspace_id])
    assert [row["id"] for row in rows] == [late.id]
    assert rows[0]["workspace"] == project.workspace.slug
