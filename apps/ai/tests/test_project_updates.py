"""Project updates that the AI writes and publishes on its own.

The model writes prose and nothing else: which projects get an update,
the window it covers, the health and the audience are all decided here,
and a dead model must leave no trace beyond a retry on the next run.
"""

import datetime
import json
from unittest import mock

from django.core.cache import cache
from django.utils import timezone

import pytest

from apps.accounts.tests.factories import UserFactory
from apps.activity.models import ActivityLog
from apps.ai import project_updates
from apps.ai.tests.test_ai import answer, unreachable
from apps.comments.tests.factories import CommentFactory
from apps.milestones.tests.factories import MilestoneFactory
from apps.notifications.models import Notification
from apps.projects.models import ProjectUpdate, WorkspaceUpdate
from apps.projects.tests.factories import ProjectFactory, ProjectUpdateFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.models import WorkspaceMember
from apps.workspaces.tests.factories import WorkspaceFactory

BODY = "**Done**\n- HRW-1 shipped."


@pytest.fixture(autouse=True)
def fresh_cache():
    """Start every test with no lock, no cached forecast check and a closed breaker."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def ai_on(settings):
    """Configure a model and put the weekly slot in the past of this very hour."""
    settings.ACTA_AI_ENABLED = True
    settings.ACTA_AI_MODEL = "test-model"
    settings.ACTA_AI_URL = "http://llm.test/v1"
    settings.ACTA_AI_UPDATES_ENABLED = True
    settings.ACTA_AI_UPDATES_TIME_ZONE = "Europe/Kyiv"
    local = timezone.now().astimezone(project_updates.team_zone())
    settings.ACTA_AI_UPDATES_WEEKDAY = local.weekday()
    settings.ACTA_AI_UPDATES_HOUR = 0
    return settings


@pytest.fixture
def team(db):
    """A workspace with AI on, an outsider member, and a project with a lead and a member."""
    workspace = WorkspaceFactory(ai_enabled=True)
    lead = UserFactory(username="lead")
    member = UserFactory(username="member")
    outsider = UserFactory(username="outsider")
    for user in (lead, member, outsider):
        WorkspaceMember.objects.create(user=user, workspace=workspace)
    project = ProjectFactory(workspace=workspace, slug_prefix="HRW", lead=lead, _seed_owner_as_member=[member])
    return workspace, project, lead, member, outsider


def prompt_of(urlopen, index=0) -> str:
    """Return the user prompt of one model call, the first by default."""
    request = urlopen.call_args_list[index][0][0]
    return json.loads(request.data.decode())["messages"][-1]["content"]


def finish(project, title="Hire flow"):
    """Create a task in ``project`` and move it to done now."""
    task = TaskFactory(project=project, title=title)
    task.status = Task.STATUS_DONE
    task.save()
    return task


class TestWeekly:
    def test_writes_and_publishes_for_an_active_project(self, ai_on, team):
        workspace, project, lead, member, outsider = team
        finish(project)
        with answer(BODY) as urlopen:
            totals = project_updates.run()
        assert totals["weekly"] == 1
        update = ProjectUpdate.objects.get(project=project, kind=ProjectUpdate.KIND_WEEKLY)
        assert update.author is None
        assert update.by_ai
        assert update.body.startswith("**Done**\n\n- [HRW-1](task:")
        assert update.health == ProjectUpdate.ON_TRACK
        assert update.stats["closed"] == 1
        assert "Hire flow" in prompt_of(urlopen)

    def test_task_keys_in_the_answer_become_links(self, ai_on, team):
        _, project, *_ = team
        task = finish(project)
        with answer(f"- **Done:** {task.slug}"):
            project_updates.run()
        update = ProjectUpdate.objects.get(kind=ProjectUpdate.KIND_WEEKLY)
        assert f"[{task.slug}](task:{task.id})" in update.body

    def test_tells_only_the_projects_own_people(self, ai_on, team):
        workspace, project, lead, member, outsider = team
        finish(project)
        with answer(BODY):
            project_updates.run()
        recipients = set(
            Notification.objects.filter(kind=Notification.Kind.PROJECT_UPDATE).values_list(
                "recipient__username",
                flat=True,
            ),
        )
        assert recipients == {"lead", "member"}

    def test_a_quiet_project_gets_nothing_and_costs_no_call(self, ai_on, team):
        with answer(BODY) as urlopen:
            totals = project_updates.run()
        assert totals["weekly"] == 0
        assert not urlopen.called
        assert not ProjectUpdate.objects.exists()

    def test_archived_projects_are_skipped(self, ai_on, team):
        _, project, *_ = team
        finish(project)
        project.archived = True
        project.save()
        with answer(BODY):
            project_updates.run()
        assert not ProjectUpdate.objects.exists()

    def test_not_before_the_slot(self, ai_on, team):
        _, project, *_ = team
        ai_on.ACTA_AI_UPDATES_HOUR = 24
        finish(project)
        with answer(BODY):
            project_updates.run()
        assert not ProjectUpdate.objects.exists()

    def test_one_per_week(self, ai_on, team):
        _, project, *_ = team
        finish(project)
        with answer(BODY):
            project_updates.run()
        finish(project, title="Second")
        with answer(BODY) as urlopen:
            project_updates.run()
        assert ProjectUpdate.objects.filter(kind=ProjectUpdate.KIND_WEEKLY).count() == 1
        assert not urlopen.called

    def test_covers_only_what_changed_since_the_previous_update(self, ai_on, team):
        _, project, lead, *_ = team
        old = finish(project, title="Old news")
        two_days_ago = timezone.now() - datetime.timedelta(days=2)
        Task.objects.filter(pk=old.pk).update(completed_at=two_days_ago, created_at=two_days_ago)
        previous = ProjectUpdateFactory(project=project, author=lead, body="We shipped the old thing.")
        ProjectUpdate.objects.filter(pk=previous.pk).update(created_at=timezone.now() - datetime.timedelta(days=1))
        finish(project, title="Fresh work")
        with answer(BODY) as urlopen:
            project_updates.run()
        prompt = prompt_of(urlopen)
        assert "Fresh work" in prompt
        assert "Old news" not in prompt
        assert "We shipped the old thing." in prompt

    def test_reads_discussion_moves_and_new_work(self, ai_on, team):
        workspace, project, lead, *_ = team
        task = TaskFactory(project=project, title="Payroll export", status=Task.STATUS_IN_PROGRESS)
        ActivityLog.objects.create(
            workspace=workspace,
            project=project,
            target_type=ActivityLog.TARGET_TASK,
            target_id=task.id,
            actor=lead,
            event_type="task.status_changed",
            payload={"from": "to-do", "to": "in-progress"},
        )
        CommentFactory(task=task, body="We agreed to drop the CSV format.")
        with answer(BODY) as urlopen:
            project_updates.run()
        prompt = prompt_of(urlopen)
        assert "to do → in progress" in prompt
        assert "We agreed to drop the CSV format." in prompt
        assert "New work" in prompt

    def test_health_comes_from_the_milestones_not_the_model(self, ai_on, team):
        workspace, project, *_ = team
        milestone = MilestoneFactory(
            workspace=workspace,
            projects=[project],
            target_date=timezone.localdate() - datetime.timedelta(days=20),
        )
        TaskFactory(project=project, milestone=milestone)
        finish(project)
        with answer("Everything is on track!") as urlopen:
            project_updates.run()
        update = ProjectUpdate.objects.get(kind=ProjectUpdate.KIND_WEEKLY)
        assert update.health == ProjectUpdate.OFF_TRACK
        assert update.facts["health_reasons"][0]["reason"] == "overdue"
        assert "off track" in prompt_of(urlopen)

    def test_a_dead_model_writes_nothing_and_the_next_run_catches_up(self, ai_on, team):
        _, project, *_ = team
        finish(project)
        with unreachable():
            totals = project_updates.run()
        assert totals["stopped"]
        assert not ProjectUpdate.objects.exists()
        cache.clear()
        with answer(BODY):
            project_updates.run()
        assert ProjectUpdate.objects.filter(kind=ProjectUpdate.KIND_WEEKLY).count() == 1

    def test_off_switches(self, ai_on, team):
        workspace, project, *_ = team
        finish(project)
        ai_on.ACTA_AI_UPDATES_ENABLED = False
        with answer(BODY) as urlopen:
            assert project_updates.run()["stopped"] == "off"
        ai_on.ACTA_AI_UPDATES_ENABLED = True
        workspace.ai_enabled = False
        workspace.save()
        with answer(BODY) as urlopen:
            project_updates.run()
        assert not urlopen.called
        assert not ProjectUpdate.objects.exists()

    def test_a_second_run_in_parallel_does_nothing(self, ai_on, team):
        _, project, *_ = team
        finish(project)
        cache.add(project_updates.LOCK_KEY, True, 60)
        with answer(BODY):
            assert project_updates.run()["stopped"] == "locked"
        assert not ProjectUpdate.objects.exists()


class TestRoundup:
    def test_written_once_from_the_weeks_updates(self, ai_on, team):
        workspace, project, *_ = team
        other = ProjectFactory(workspace=workspace, slug_prefix="EDBO")
        finish(project)
        finish(other)
        lines = "\n".join(f"- **P{n}** line" for n in range(7))
        with answer(lines) as urlopen:
            totals = project_updates.run()
        assert totals["weekly"] == 2
        assert totals["roundup"] == 1
        roundup = WorkspaceUpdate.objects.get(workspace=workspace)
        assert len(roundup.body.splitlines()) == 5
        assert roundup.updates.count() == 2
        assert "[EDBO" in prompt_of(urlopen, -1)
        with answer(lines):
            project_updates.run()
        assert WorkspaceUpdate.objects.count() == 1

    def test_no_roundup_when_no_project_was_written_up(self, ai_on, team):
        workspace, *_ = team
        with answer("- x"):
            project_updates.run()
        assert not WorkspaceUpdate.objects.exists()


class TestMilestones:
    def test_a_closed_milestone_is_written_up_once(self, ai_on, team):
        workspace, project, *_ = team
        ai_on.ACTA_AI_UPDATES_HOUR = 24
        milestone = MilestoneFactory(workspace=workspace, projects=[project], closed_at=timezone.now())
        task = TaskFactory(project=project, milestone=milestone, title="Release checklist")
        task.status = Task.STATUS_DONE
        task.save()
        with answer("It shipped.") as urlopen:
            totals = project_updates.run()
        assert totals["milestone"] == 1
        update = ProjectUpdate.objects.get(kind=ProjectUpdate.KIND_MILESTONE_CLOSED)
        assert update.milestone == milestone
        assert update.project == project
        assert "Release checklist" in prompt_of(urlopen)
        with answer("again") as urlopen:
            project_updates.run()
        assert not urlopen.called

    def test_history_is_not_written_up(self, ai_on, team):
        workspace, project, *_ = team
        ai_on.ACTA_AI_UPDATES_HOUR = 24
        MilestoneFactory(
            workspace=workspace,
            projects=[project],
            closed_at=timezone.now() - datetime.timedelta(days=30),
        )
        MilestoneFactory(
            workspace=workspace,
            projects=[project],
            target_date=timezone.localdate() - datetime.timedelta(days=60),
        )
        with answer("x") as urlopen:
            project_updates.run()
        assert not urlopen.called

    def test_a_missed_date_is_off_track(self, ai_on, team):
        workspace, project, *_ = team
        ai_on.ACTA_AI_UPDATES_HOUR = 24
        milestone = MilestoneFactory(
            workspace=workspace,
            projects=[project],
            target_date=timezone.localdate() - datetime.timedelta(days=2),
        )
        TaskFactory(project=project, milestone=milestone)
        with answer("Missed."):
            project_updates.run()
        update = ProjectUpdate.objects.get(kind=ProjectUpdate.KIND_MILESTONE_OVERDUE)
        assert update.health == ProjectUpdate.OFF_TRACK
        assert update.facts["target_date"] == milestone.target_date.isoformat()

    def test_a_moved_date_can_slip_again(self, ai_on, team):
        workspace, project, *_ = team
        ai_on.ACTA_AI_UPDATES_HOUR = 24
        milestone = MilestoneFactory(
            workspace=workspace,
            projects=[project],
            target_date=timezone.localdate() - datetime.timedelta(days=5),
        )
        TaskFactory(project=project, milestone=milestone)
        with answer("Missed."):
            project_updates.run()
        milestone.target_date = timezone.localdate() - datetime.timedelta(days=1)
        milestone.save()
        with answer("Missed again."):
            project_updates.run()
        assert ProjectUpdate.objects.filter(kind=ProjectUpdate.KIND_MILESTONE_OVERDUE).count() == 2

    def test_goes_to_the_project_with_most_of_the_work(self, ai_on, team):
        workspace, project, *_ = team
        ai_on.ACTA_AI_UPDATES_HOUR = 24
        other = ProjectFactory(workspace=workspace, slug_prefix="EDBO")
        milestone = MilestoneFactory(workspace=workspace, projects=[project, other], closed_at=timezone.now())
        TaskFactory(project=other, milestone=milestone)
        TaskFactory(project=other, milestone=milestone)
        TaskFactory(project=project, milestone=milestone)
        with answer("Closed."):
            project_updates.run()
        assert ProjectUpdate.objects.get().project == other

    def test_a_slipping_forecast_warns_once_per_date(self, ai_on, team):
        workspace, project, *_ = team
        ai_on.ACTA_AI_UPDATES_HOUR = 24
        milestone = MilestoneFactory(workspace=workspace, projects=[project])
        TaskFactory(project=project, milestone=milestone)
        warning = {
            "id": milestone.id,
            "name": milestone.name,
            "target_date": milestone.target_date.isoformat(),
            "reason": "past_target",
            "chance": 0.2,
            "p50": (milestone.target_date + datetime.timedelta(days=9)).isoformat(),
            "p85": None,
            "open": 1,
        }
        with mock.patch("apps.milestones.services.forecast_warning", return_value=warning):
            with answer("Likely late.") as urlopen:
                project_updates.run()
            assert "median finish" in prompt_of(urlopen)
            with answer("again") as urlopen:
                project_updates.run()
            assert not urlopen.called
        update = ProjectUpdate.objects.get(kind=ProjectUpdate.KIND_MILESTONE_FORECAST)
        assert update.health == ProjectUpdate.AT_RISK

    def test_a_calm_forecast_is_checked_once_a_day(self, ai_on, team):
        workspace, project, *_ = team
        ai_on.ACTA_AI_UPDATES_HOUR = 24
        MilestoneFactory(workspace=workspace, projects=[project])
        with mock.patch("apps.milestones.services.forecast_warning", return_value=None) as forecast:
            project_updates.run()
            project_updates.run()
        assert forecast.call_count == 1


class TestHealth:
    def test_on_track_without_warnings(self, team):
        _, project, *_ = team
        assert project_updates.project_health(project) == (ProjectUpdate.ON_TRACK, [])

    def test_window_never_reaches_past_four_weeks(self, team):
        _, project, lead, *_ = team
        old = ProjectUpdateFactory(project=project, author=lead)
        ProjectUpdate.objects.filter(pk=old.pk).update(created_at=timezone.now() - datetime.timedelta(days=90))
        now = timezone.now()
        assert project_updates.window_start(project, now) == now - datetime.timedelta(
            days=project_updates.MAX_WINDOW_DAYS,
        )

    def test_an_exhausted_budget_stops_quietly(self, ai_on, team):
        ai_on.ACTA_AI_TIMEOUT = 10_000
        _, project, *_ = team
        finish(project)
        with answer(BODY), mock.patch("apps.ai.project_updates._queue") as queue:
            assert project_updates.run()["stopped"] == "budget"
        assert not ProjectUpdate.objects.exists()
        queue.assert_called_once_with("apps.common.scheduled.write_ai_project_updates")


class TestPages:
    @pytest.fixture
    def page(self, team, client):
        """Log in as the lead of a project that has an AI update and a round-up."""
        workspace, project, lead, *_ = team
        milestone = MilestoneFactory(workspace=workspace, projects=[project], name="Beta")
        update = ProjectUpdate.objects.create(
            project=project,
            kind=ProjectUpdate.KIND_MILESTONE_CLOSED,
            milestone=milestone,
            health=ProjectUpdate.ON_TRACK,
            body="Beta is out.",
        )
        local = timezone.now().astimezone(project_updates.team_zone())
        WorkspaceUpdate.objects.create(
            workspace=workspace,
            week_start=project_updates.week_start(local),
            body="- **HRW** shipped <b>beta</b>",
        )
        client.force_login(lead)
        return client, project, lead, update

    def test_inbox_names_acta_ai_and_pins_the_roundup(self, page):
        client, *_ = page
        html = client.get("/inbox/?tab=updates").content.decode()
        assert "Acta AI" in html
        assert "milestone closed" in html
        assert "Beta is out." in html
        assert "<b>beta</b>" not in html
        assert "Week of" in html

    def test_project_page_names_acta_ai(self, page):
        client, project, *_ = page
        html = client.get(f"/projects/{project.slug_prefix}/").content.decode()
        assert "Acta AI" in html

    def test_the_lead_may_edit_an_ai_update(self, page, team):
        from apps.web.views_projects import _can_modify_update

        client, project, lead, update = page
        _, _, _, member, _ = team
        assert _can_modify_update(lead, update)
        assert not _can_modify_update(member, update)

    def test_inbox_updates_tab_does_not_grow_queries_with_rows(self, page):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        client, project, _, update = page

        def count():
            """Return the queries of one Updates tab render."""
            with CaptureQueriesContext(connection) as ctx:
                client.get("/inbox/?tab=updates")
            return len(ctx.captured_queries)

        count()
        before = count()
        for _ in range(5):
            ProjectUpdate.objects.create(
                project=project,
                kind=ProjectUpdate.KIND_MILESTONE_OVERDUE,
                milestone=update.milestone,
                health=ProjectUpdate.OFF_TRACK,
                body="Late.",
            )
        assert count() == before


class TestWriting:
    def test_bullets_after_a_heading_get_their_blank_line(self):
        text = "**Done**\n- one\n- two\n\n**Next**\n1. three"
        assert project_updates.tidy_markdown(text) == "**Done**\n\n- one\n- two\n\n**Next**\n\n1. three"

    def test_the_model_is_told_to_write_for_non_technical_readers(self, ai_on, team):
        _, project, *_ = team
        finish(project)
        with answer(BODY) as urlopen:
            project_updates.run()
        request = urlopen.call_args_list[0][0][0]
        system = json.loads(request.data.decode())["messages"][0]["content"]
        assert "not technical" in system
        assert "function" in system


def test_a_run_on_answer_is_stored_as_one_bullet_per_label():
    answer = "**Done:** import checks duplicates. **In progress:** export. **Next:** big files."
    with mock.patch("apps.ai.project_updates.client.complete", return_value=answer):
        body = project_updates._write([], 2000)
    assert body.splitlines() == [
        "- **Done:** import checks duplicates.",
        "- **In progress:** export.",
        "- **Next:** big files.",
    ]


class TestSpeedAndRepeats:
    def test_projects_are_written_in_parallel_without_thinking(self, ai_on, team):
        ai_on.ACTA_AI_CONCURRENCY = 2
        workspace, project, *_ = team
        others = [ProjectFactory(workspace=workspace, slug_prefix=f"P{n}") for n in range(3)]
        for each in [project, *others]:
            finish(each)
        with answer("- **Done:** shipped.") as urlopen, mock.patch("apps.ai.project_updates._queue") as queue:
            totals = project_updates.run()
        assert totals["weekly"] == 4
        assert ProjectUpdate.objects.filter(kind=ProjectUpdate.KIND_WEEKLY).count() == 4
        sent = json.loads(urlopen.call_args_list[0][0][0].data.decode())
        assert sent["chat_template_kwargs"]["enable_thinking"] is False
        queue.assert_called_once_with("apps.common.scheduled.send_weekly_update_emails")

    def test_the_same_week_is_never_published_twice(self, ai_on, team):
        _, project, *_ = team
        finish(project)
        draft = project_updates.prepare_weekly(project)
        assert project_updates.publish_weekly(draft, "- **Done:** one.") is not None
        assert project_updates.publish_weekly(draft, "- **Done:** two.") is None
        assert ProjectUpdate.objects.filter(kind=ProjectUpdate.KIND_WEEKLY).count() == 1

    def test_the_command_finishes_everything_and_a_repeat_adds_nothing(self, ai_on, team, settings):
        from django.core.management import call_command

        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        ai_on.ACTA_AI_TIMEOUT = 10_000
        _, project, *_ = team
        finish(project)
        with answer("- **Done:** shipped."):
            call_command("write_ai_updates")
            call_command("write_ai_updates")
        assert ProjectUpdate.objects.filter(kind=ProjectUpdate.KIND_WEEKLY).count() == 1
        assert WorkspaceUpdate.objects.count() == 1

    def test_the_command_refuses_while_a_run_holds_the_lock(self, ai_on, team):
        from django.core.management import CommandError, call_command

        cache.add(project_updates.LOCK_KEY, True, 60)
        with pytest.raises(CommandError):
            call_command("write_ai_updates", no_email=True)
