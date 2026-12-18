"""Schedulable wrappers around the recurring management commands.

django-q2 schedules target an importable callable by dotted path, so each
recurring maintenance command gets a thin wrapper here. Seed the schedules
with ``manage.py setup_scheduled_jobs``; edit their timing in the admin
(Django Q → Scheduled tasks). See docs/operations.md.
"""

from django.core.management import call_command


def archive_stale_done_tasks() -> None:
    """Archive done tasks past their workspace's auto-archive threshold."""
    call_command("archive_stale_done_tasks")


def prune_event_stream() -> None:
    """Delete SSE events past the window a client could still replay."""
    call_command("prune_event_stream")


def gc_orphan_attachments() -> None:
    """Delete attachment files no longer referenced by any record."""
    call_command("gc_orphan_attachments")


def notify_cycle_events() -> None:
    """Fan out cycle start / ending-soon notifications for the day."""
    call_command("notify_cycle_events")


def flush_telegram_quiet_digests() -> None:
    """Send a batched digest to each account whose quiet window just closed."""
    call_command("flush_telegram_quiet_digests")


def materialize_recurring_tasks() -> None:
    """Spawn tasks from recurring-task rules whose occurrence is due."""
    call_command("materialize_recurring_tasks")


def close_idle_agent_sessions() -> None:
    """Finish agent sessions that have gone quiet (ADR 0045)."""
    from apps.agents.services import close_idle_sessions

    close_idle_sessions()


def sync_calendar_feeds() -> None:
    """Import calls from every active member calendar feed."""
    from apps.meetings.calendar_sync import sync_all_feeds

    sync_all_feeds()


def write_ai_project_updates() -> None:
    """Publish the AI project updates that are due: weekly, milestone, round-up."""
    from apps.ai.project_updates import run

    run()


def send_weekly_update_emails() -> None:
    """Email the week's project updates to the people who asked for it."""
    from apps.projects.digest import run

    run()
