"""The weekly email of project updates.

One email per person and workspace, only to people who asked, only the
projects they chose and may read, numbers counted from the tasks, and
never the same week twice.
"""

import datetime

from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import pytest

from apps.accounts.models import User
from apps.accounts.tests.factories import UserFactory
from apps.ai import project_updates
from apps.projects import digest
from apps.projects.models import ProjectUpdate, UpdateDigest, WorkspaceUpdate
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.models import WorkspaceMember
from apps.workspaces.tests.factories import WorkspaceFactory


@pytest.fixture(autouse=True)
def fresh_cache():
    """Start every test with an empty cache."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def slot_passed(settings):
    """Put the weekly slot at midnight of today, with no chat model configured."""
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.ACTA_AI_MODEL = ""
    settings.ACTA_AI_UPDATES_TIME_ZONE = "Europe/Kyiv"
    local = timezone.now().astimezone(project_updates.team_zone())
    settings.ACTA_AI_UPDATES_WEEKDAY = local.weekday()
    settings.ACTA_AI_UPDATES_HOUR = 0
    return settings


@pytest.fixture
def team(db):
    """A workspace with a public and a members-only project, and three readers."""
    workspace = WorkspaceFactory(slug="ksu")
    lead = UserFactory(username="lead", email="lead@example.com", update_digest=User.DIGEST_MINE)
    reader = UserFactory(username="reader", email="reader@example.com", update_digest=User.DIGEST_ALL)
    quiet = UserFactory(username="quiet", email="quiet@example.com")
    for user in (lead, reader, quiet):
        WorkspaceMember.objects.create(user=user, workspace=workspace)
    hrw = ProjectFactory(workspace=workspace, slug_prefix="HRW", name="HR Worker", lead=lead)
    secret = ProjectFactory(
        workspace=workspace,
        slug_prefix="SEC",
        name="Secret",
        notify_members_only=True,
        _seed_owner_as_member=[],
    )
    other = ProjectFactory(workspace=workspace, slug_prefix="ST", name="Staffing", _seed_owner_as_member=[])
    return workspace, hrw, secret, other, lead, reader, quiet


def finish(project, title="Work"):
    """Create a task and move it to done now."""
    task = TaskFactory(project=project, title=title)
    task.status = Task.STATUS_DONE
    task.save()
    return task


def by_recipient():
    """Return the sent emails keyed by their single recipient."""
    return {message.to[0]: message for message in mail.outbox}


class TestSending:
    def test_one_email_per_person_with_only_what_they_chose(self, slot_passed, team):
        workspace, hrw, secret, other, *_ = team
        finish(hrw, "Hire flow")
        finish(secret, "Hidden thing")
        finish(other, "Payroll")
        ProjectUpdate.objects.create(project=hrw, health=ProjectUpdate.AT_RISK, body="**Done**\n\n- hiring")
        assert digest.run() == 2
        emails = by_recipient()
        assert set(emails) == {"lead@example.com", "reader@example.com"}
        lead_html = emails["lead@example.com"].alternatives[0][0]
        reader_html = emails["reader@example.com"].alternatives[0][0]
        assert "HR Worker" in lead_html and "Staffing" not in lead_html
        assert "HR Worker" in reader_html and "Staffing" in reader_html
        assert "Secret" not in reader_html
        assert "<strong>Done</strong>" in reader_html
        assert "need attention" in emails["reader@example.com"].subject

    def test_never_twice_in_a_week(self, slot_passed, team):
        _, hrw, *_ = team
        finish(hrw)
        digest.run()
        digest.run()
        assert len(mail.outbox) == 2
        assert UpdateDigest.objects.get().recipients == 2

    def test_not_before_the_slot(self, slot_passed, team):
        _, hrw, *_ = team
        slot_passed.ACTA_AI_UPDATES_HOUR = 24
        finish(hrw)
        assert digest.run() == 0
        assert not UpdateDigest.objects.exists()

    def test_a_quiet_week_sends_nothing(self, slot_passed, team):
        assert digest.run() == 0
        assert not mail.outbox

    def test_waits_for_the_ai_roundup_while_ai_is_on(self, slot_passed, team):
        workspace, hrw, *_ = team
        slot_passed.ACTA_AI_ENABLED = True
        slot_passed.ACTA_AI_MODEL = "m"
        slot_passed.ACTA_AI_URL = "http://llm.test/v1"
        workspace.ai_enabled = True
        workspace.save()
        finish(hrw)
        local = timezone.now().astimezone(project_updates.team_zone())
        if local.hour < digest.ROUNDUP_GRACE_HOURS:
            pytest.skip("inside the grace window either way")
        slot_passed.ACTA_AI_UPDATES_HOUR = local.hour
        assert digest.run() == 0
        WorkspaceUpdate.objects.create(
            workspace=workspace,
            week_start=project_updates.week_start(local),
            body="- **HRW** fine",
        )
        assert digest.run() == 2
        assert "HRW" in mail.outbox[0].alternatives[0][0]


class TestNumbers:
    def test_counted_from_the_tasks(self, team):
        _, hrw, *_ = team
        finish(hrw)
        TaskFactory(project=hrw, status=Task.STATUS_IN_PROGRESS)
        TaskFactory(project=hrw, due_date=timezone.localdate() - datetime.timedelta(days=1))
        now = timezone.now()
        stats = digest.week_stats([hrw], now - datetime.timedelta(days=1), now, timezone.localdate())[hrw.id]
        assert stats["created"] == 3
        assert stats["closed"] == 1
        assert stats["in_progress"] == 1
        assert stats["overdue"] == 1

    def test_rows_do_not_grow_queries_with_projects(self, team):
        workspace, hrw, secret, other, *_ = team
        now = timezone.now()

        def count():
            """Return the queries one week_rows call costs."""
            with CaptureQueriesContext(connection) as ctx:
                digest.week_rows(workspace, now - datetime.timedelta(days=7), now, timezone.localdate())
            return len(ctx.captured_queries)

        finish(hrw)
        before = count()
        for n in range(4):
            project = ProjectFactory(workspace=workspace, slug_prefix=f"N{n}A")
            finish(project)
            ProjectUpdate.objects.create(project=project, health=ProjectUpdate.ON_TRACK, body="ok")
        assert count() == before


class TestSettings:
    def test_the_choice_is_saved(self, client, team):
        *_, quiet = team
        client.force_login(quiet)
        client.post("/accounts/settings/", {"update_digest": "all"})
        quiet.refresh_from_db()
        assert quiet.update_digest == User.DIGEST_ALL
        client.post("/accounts/settings/", {"update_digest": "nonsense"})
        quiet.refresh_from_db()
        assert quiet.update_digest == User.DIGEST_ALL

    def test_preview_renders_without_sending(self, client, settings, team):
        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        workspace, hrw, *_, reader, _ = team
        finish(hrw, "Hire flow")
        client.force_login(reader)
        client.get("/ksu/inbox/")
        html = client.get("/accounts/settings/update-digest/preview/").content.decode()
        assert "HR Worker" in html
        assert not mail.outbox


class TestTaskLinks:
    def test_known_keys_become_mentions_and_the_rest_stays(self, team):
        from apps.projects.linking import link_task_keys

        workspace, hrw, *_ = team
        task = TaskFactory(project=hrw)
        foreign = TaskFactory(project=ProjectFactory(slug_prefix="ZZ"))
        text = f"Done {task.slug}; `{task.slug}` stays; [{task.slug}](task:{task.id}) stays; {foreign.slug}; HRW-999"
        linked = link_task_keys(text, workspace)
        assert linked.startswith(f"Done [{task.slug}](task:{task.id});")
        assert f"`{task.slug}`" in linked
        assert linked.count(f"(task:{task.id})") == 2
        assert f"{foreign.slug};" in linked and "HRW-999" in linked

    def test_the_email_links_tasks_to_their_full_address(self, slot_passed, team):
        from apps.projects.linking import link_task_keys

        workspace, hrw, *_ = team
        task = finish(hrw)
        ProjectUpdate.objects.create(
            project=hrw,
            health=ProjectUpdate.ON_TRACK,
            body=link_task_keys(f"- shipped {task.slug}", workspace),
        )
        digest.run()
        html = by_recipient()["reader@example.com"].alternatives[0][0]
        assert f'href="https://actaspace.com/ksu/projects/HRW/{task.number}/"' in html


class TestCommand:
    def test_sends_to_one_person_any_time(self, settings, team):
        from django.core.management import call_command

        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        workspace, hrw, *_, quiet = team
        finish(hrw, "Hire flow")
        call_command("send_update_digest", workspace="ksu", to=["quiet"])
        call_command("send_update_digest", workspace="ksu", to=["quiet"])
        assert [message.to for message in mail.outbox] == [["quiet@example.com"], ["quiet@example.com"]]
        assert "HR Worker" in mail.outbox[0].alternatives[0][0]
        assert not UpdateDigest.objects.exists()

    def test_dry_run_prints_and_sends_nothing(self, settings, team, capsys):
        from django.core.management import call_command

        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        workspace, hrw, *_ = team
        finish(hrw, "Hire flow")
        call_command("send_update_digest", workspace="ksu", to=["reader"], dry_run=True)
        assert "Subject:" in capsys.readouterr().out
        assert not mail.outbox


@pytest.fixture
def ai_on(settings):
    """Configure a chat model, with the weekly slot on Friday at 16:00 in Kyiv."""
    settings.ACTA_AI_ENABLED = True
    settings.ACTA_AI_MODEL = "test-model"
    settings.ACTA_AI_URL = "http://model.invalid/v1"
    settings.ACTA_AI_UPDATES_ENABLED = True
    settings.ACTA_AI_UPDATES_TIME_ZONE = "Europe/Kyiv"
    settings.ACTA_AI_UPDATES_WEEKDAY = 4
    settings.ACTA_AI_UPDATES_HOUR = 16
    return settings


def kyiv(day: int, hour: int) -> datetime.datetime:
    """Return 2026-12-<day> at ``hour`` in Kyiv (the 14th is a Monday)."""
    return datetime.datetime(2026, 12, day, hour, tzinfo=project_updates.team_zone())


class TestPreviewNote:
    def test_before_the_slot_it_says_when_the_ai_writes(self, ai_on, team):
        workspace = team[0]
        workspace.ai_enabled = True
        note = digest.preview_note(workspace, kyiv(18, 15), None)
        assert "Friday" in note
        assert "16:00" in note

    def test_after_the_slot_it_says_the_ai_is_writing(self, ai_on, team):
        workspace = team[0]
        workspace.ai_enabled = True
        assert "writing" in digest.preview_note(workspace, kyiv(18, 17), None)

    def test_with_ai_off_it_says_there_is_no_summary(self, ai_on, team):
        workspace = team[0]
        workspace.ai_enabled = False
        assert "off" in digest.preview_note(workspace, kyiv(18, 17), None)

    def test_nothing_once_the_summary_is_there(self, ai_on, team):
        workspace = team[0]
        workspace.ai_enabled = True
        roundup = WorkspaceUpdate(workspace=workspace, week_start=datetime.date(2026, 12, 14), body="- ok")
        assert digest.preview_note(workspace, kyiv(18, 17), roundup) == ""

    def test_the_preview_shows_it_and_a_manual_send_does_not(self, settings, team, capsys):
        from django.core.management import call_command

        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        settings.ACTA_AI_MODEL = ""
        workspace, hrw, *_ = team
        finish(hrw, "Hire flow")
        note = digest.preview_note(workspace, timezone.now(), None)
        _subject, text, html = digest.preview(team[-2], workspace)
        assert note in text
        call_command("send_update_digest", workspace="ksu", to=["reader"])
        assert note not in mail.outbox[0].body
        assert note in capsys.readouterr().err


class TestStatLine:
    def test_zeros_are_left_out(self, team):
        workspace, hrw, *_ = team
        finish(hrw, "Hire flow")
        rows = digest.week_rows(
            workspace,
            timezone.now() - datetime.timedelta(days=1),
            timezone.now(),
            timezone.localdate(),
        )
        _subject, text, _html = digest.render(
            team[-2],
            workspace,
            rows,
            None,
            timezone.localdate(),
            timezone.now(),
        )
        line = next(row for row in text.splitlines() if "closed" in row and "====" not in row)
        assert "+0" not in line
        assert not line.startswith(",")
