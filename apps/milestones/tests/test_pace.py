"""Milestone pace arithmetic the AI advice is written from."""

import datetime

from django.utils import timezone

import pytest

from apps.milestones import pace
from apps.milestones.tests.factories import MilestoneFactory
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.tests.factories import WorkspaceFactory


@pytest.mark.django_db
def test_needed_pace_and_an_overloaded_person():
    workspace = WorkspaceFactory()
    owner = workspace.owner
    project = ProjectFactory(workspace=workspace)
    today = timezone.localdate()
    milestone = MilestoneFactory(workspace=workspace, target_date=today + datetime.timedelta(days=14))
    for _ in range(10):
        TaskFactory(project=project, milestone=milestone, assignee=owner, status=Task.STATUS_TODO)
    TaskFactory(project=project, milestone=milestone, status=Task.STATUS_TODO)
    done = [TaskFactory(project=project, milestone=milestone, assignee=owner) for _ in range(2)]
    Task.objects.filter(pk__in=[t.pk for t in done]).update(
        status=Task.STATUS_DONE,
        completed_at=timezone.now() - datetime.timedelta(days=3),
    )
    counted = list(milestone.counted_tasks().select_related("assignee"))
    facts = pace.pace_facts(milestone, counted, blocked_count=1, today=today)
    assert facts["open"] == 11 and facts["unassigned"] == 1 and facts["blocked"] == 1
    assert facts["closed_per_week"] == 0.5
    assert facts["need_per_week"] == 5.5
    assert facts["times_faster"] == 11.0
    assert facts["overloaded"] == [owner.display_name]
    lines = "\n".join(pace.facts_lines(facts))
    assert "11.0x" in lines and "OVERLOADED" in lines


@pytest.mark.django_db
def test_a_milestone_on_pace_flags_nobody():
    workspace = WorkspaceFactory()
    project = ProjectFactory(workspace=workspace)
    today = timezone.localdate()
    milestone = MilestoneFactory(workspace=workspace, target_date=today + datetime.timedelta(days=28))
    TaskFactory(project=project, milestone=milestone, assignee=workspace.owner, status=Task.STATUS_TODO)
    done = [TaskFactory(project=project, milestone=milestone, assignee=workspace.owner) for _ in range(4)]
    Task.objects.filter(pk__in=[t.pk for t in done]).update(status=Task.STATUS_DONE, completed_at=timezone.now())
    counted = list(milestone.counted_tasks().select_related("assignee"))
    facts = pace.pace_facts(milestone, counted, blocked_count=0, today=today)
    assert facts["times_faster"] == 0.2
    assert facts["overloaded"] == []
