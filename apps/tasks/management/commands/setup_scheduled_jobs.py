"""Seed the recurring django-q schedules (idempotent).

Run once per environment after ``migrate`` (it's in the deploy checklist).
Creates a daily schedule for each maintenance job if it doesn't already
exist; existing schedules are left untouched, so re-running on every deploy
never clobbers timings an admin has since edited in the UI.
"""

import datetime

from django.core.management.base import BaseCommand
from django.utils import timezone

# (schedule name, dotted callable, (hour, minute) of the daily run).
_JOBS = [
    ("archive stale done tasks", "apps.common.scheduled.archive_stale_done_tasks", (3, 30)),
    ("gc orphan attachments", "apps.common.scheduled.gc_orphan_attachments", (4, 0)),
    ("prune event stream", "apps.common.scheduled.prune_event_stream", (4, 15)),
    ("notify cycle events", "apps.common.scheduled.notify_cycle_events", (6, 0)),
    ("materialize recurring tasks", "apps.common.scheduled.materialize_recurring_tasks", (5, 0)),
]

# Minute-cadence schedules (django-q ``MINUTES`` cycle). Used for the
# Telegram quiet-hours digest: it has to fire close to when a user's
# window closes, so a daily slot doesn't fit. ``minutes`` is the
# period between runs.
_MINUTE_JOBS = [
    ("flush telegram quiet digests", "apps.common.scheduled.flush_telegram_quiet_digests", 5),
    ("sync calendar feeds", "apps.common.scheduled.sync_calendar_feeds", 10),
    ("close idle agent sessions", "apps.common.scheduled.close_idle_agent_sessions", 15),
    ("write ai project updates", "apps.common.scheduled.write_ai_project_updates", 15),
    ("send weekly update emails", "apps.common.scheduled.send_weekly_update_emails", 15),
]


class Command(BaseCommand):
    help = "Create the daily Django-Q schedules for recurring jobs (idempotent)."

    def handle(self, *args, **options):
        """Create any missing daily schedule, reporting what was added."""
        from django_q.models import Schedule

        now = timezone.localtime()
        for name, func, (hour, minute) in _JOBS:
            next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if next_run <= now:
                next_run += datetime.timedelta(days=1)
            _schedule, created = Schedule.objects.get_or_create(
                name=name,
                defaults={
                    "func": func,
                    "schedule_type": Schedule.DAILY,
                    "repeats": -1,
                    "next_run": next_run,
                },
            )
            verb = "created" if created else "exists"
            self.stdout.write(f"{verb}: {name} (daily ~{hour:02d}:{minute:02d})")

        for name, func, minutes in _MINUTE_JOBS:
            _schedule, created = Schedule.objects.get_or_create(
                name=name,
                defaults={
                    "func": func,
                    "schedule_type": Schedule.MINUTES,
                    "minutes": minutes,
                    "repeats": -1,
                    "next_run": now + datetime.timedelta(minutes=minutes),
                },
            )
            verb = "created" if created else "exists"
            self.stdout.write(f"{verb}: {name} (every {minutes} min)")
