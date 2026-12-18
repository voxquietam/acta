"""Write the AI project updates that are due now, all the way through.

The scheduled job stops after a few minutes and carries on in the next
one; this command runs until every due update, the round-up and the
week's email are done, for when they are wanted now::

    python manage.py write_ai_updates

Running it twice, or while the scheduled job runs, publishes nothing twice:
a project gets one weekly update a week, a workspace one round-up and one
email.
"""

import math

from django.core.management.base import BaseCommand, CommandError

from apps.ai import project_updates
from apps.projects import digest

#: How long the run lock is held at most; the job waits while it is held.
LOCK_SECONDS = 3600


class Command(BaseCommand):
    """Write every due AI update without a time limit, then send due emails."""

    help = "Write the due AI project updates and round-up now, then send the week's email if it is due."

    def add_arguments(self, parser):
        """Declare ``--no-email``.

        Args:
            parser: The argument parser.
        """
        parser.add_argument(
            "--no-email",
            action="store_true",
            help="Only write the updates; leave the email to its schedule.",
        )

    def handle(self, *args, **options):
        """Write the updates, report the counts and send the email.

        Args:
            *args: Unused.
            **options: Parsed options.

        Raises:
            CommandError: AI is off, or another run holds the lock.
        """
        totals = project_updates.run(deadline=math.inf, lock_seconds=LOCK_SECONDS, chain=False)
        if totals["stopped"] == "off":
            raise CommandError("AI updates are off: set ACTA_AI_MODEL and keep ACTA_AI_UPDATES_ENABLED on.")
        if totals["stopped"] == "locked":
            raise CommandError("Another run is writing updates right now; try again in a few minutes.")
        self.stdout.write(
            f"weekly: {totals['weekly']}, milestone: {totals['milestone']}, roundup: {totals['roundup']}"
            + (f" (stopped: {totals['stopped']})" if totals["stopped"] else ""),
        )
        if not options["no_email"]:
            self.stdout.write(f"emails sent: {digest.run()}")
