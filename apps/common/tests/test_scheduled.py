"""Scheduled-job wrappers + the ``setup_scheduled_jobs`` seeding command."""

from unittest.mock import patch

from django.core.management import call_command

import pytest

from apps.common import scheduled


class TestScheduledWrappers:
    @pytest.mark.parametrize(
        "func, command",
        [
            (scheduled.archive_stale_done_tasks, "archive_stale_done_tasks"),
            (scheduled.gc_orphan_attachments, "gc_orphan_attachments"),
            (scheduled.notify_cycle_events, "notify_cycle_events"),
        ],
    )
    def test_wrapper_calls_its_command(self, func, command):
        with patch("apps.common.scheduled.call_command") as mock:
            func()
        mock.assert_called_once_with(command)


@pytest.mark.django_db
class TestSetupScheduledJobs:
    def test_seeds_every_schedule_idempotently(self):
        from django_q.models import Schedule

        call_command("setup_scheduled_jobs")
        assert set(Schedule.objects.values_list("func", flat=True)) == {
            "apps.common.scheduled.archive_stale_done_tasks",
            "apps.common.scheduled.gc_orphan_attachments",
            "apps.common.scheduled.notify_cycle_events",
            # Added with the recurring-tasks feature (ADR 0028).
            "apps.common.scheduled.materialize_recurring_tasks",
            # Telegram quiet-hours digest — minute cadence rather than daily.
            "apps.common.scheduled.flush_telegram_quiet_digests",
            # Bounds the persisted SSE event table, which nothing else
            # deletes from.
            "apps.common.scheduled.prune_event_stream",
            # Calendar-feed import for calls (ADR 0043), every 10 minutes.
            "apps.common.scheduled.sync_calendar_feeds",
            # Closes agent sessions nobody wrote to for a while (ADR 0045).
            "apps.common.scheduled.close_idle_agent_sessions",
            # AI project updates and the weekly update email (ADR 0009).
            "apps.common.scheduled.write_ai_project_updates",
            "apps.common.scheduled.send_weekly_update_emails",
        }
        minute_funcs = [
            "apps.common.scheduled.flush_telegram_quiet_digests",
            "apps.common.scheduled.sync_calendar_feeds",
            "apps.common.scheduled.close_idle_agent_sessions",
            "apps.common.scheduled.write_ai_project_updates",
            "apps.common.scheduled.send_weekly_update_emails",
        ]
        daily = Schedule.objects.exclude(func__in=minute_funcs)
        assert all(s.schedule_type == Schedule.DAILY for s in daily)
        minute = Schedule.objects.filter(func__in=minute_funcs)
        assert all(s.schedule_type == Schedule.MINUTES for s in minute)
        assert minute.get(func="apps.common.scheduled.sync_calendar_feeds").minutes == 10
        assert minute.get(func="apps.common.scheduled.write_ai_project_updates").minutes == 15
        assert minute.get(func="apps.common.scheduled.send_weekly_update_emails").minutes == 15
        # re-running must not duplicate
        call_command("setup_scheduled_jobs")
        assert Schedule.objects.count() == len(set(Schedule.objects.values_list("func", flat=True)))
