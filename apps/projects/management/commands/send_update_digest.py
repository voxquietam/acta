"""Send or print the weekly email of project updates by hand.

Examples::

    # what Vox would get this week, printed, nothing sent
    python manage.py send_update_digest --workspace ksu24 --to vox --dry-run
    # send this week's email to one person now (any day, as often as you like)
    python manage.py send_update_digest --workspace ksu24 --to vox
    # the real weekly send to everyone who opted in (still once per week)
    python manage.py send_update_digest --workspace ksu24 --all
"""

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import User
from apps.projects import digest
from apps.workspaces.models import Workspace


class Command(BaseCommand):
    help = "Send or print the weekly email of project updates for one workspace."

    def add_arguments(self, parser):
        """Declare the options."""
        parser.add_argument(
            "--workspace",
            required=True,
            help="Workspace slug",
        )
        parser.add_argument(
            "--to",
            action="append",
            default=[],
            help=(
                "Username or email to send this week's email to; repeat for several. "
                "Ignores the opt-in and the once-a-week guard"
            ),
        )
        parser.add_argument(
            "--all",
            action="store_true",
            help="Do the real weekly send to everyone who opted in, once per week",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print the subject and the text version instead of sending",
        )

    def handle(self, *args, **options):
        """Render the email for each recipient and send or print it."""
        workspace = Workspace.objects.filter(slug=options["workspace"]).first()
        if workspace is None:
            raise CommandError(f"No workspace {options['workspace']!r}.")
        if options["all"]:
            if options["dry_run"]:
                for person in digest.recipients(workspace):
                    self.stdout.write(f"would send to {person.username} <{person.email}>")
                return
            sent = digest.send_week(workspace)
            self.stdout.write(
                f"sent {sent} email(s)" if sent else "nothing sent: already sent this week, or nobody to send to"
            )
            return
        if not options["to"]:
            raise CommandError("Pass --to <username|email> (repeatable) or --all.")
        for target in options["to"]:
            person = User.objects.filter(Q(username__iexact=target) | Q(email__iexact=target)).first()
            address = person.email if person is not None and person.email else target
            reader = person or workspace.owner
            if "@" not in address:
                raise CommandError(f"{target!r} has no email address.")
            subject, text, html = digest.preview(reader, workspace, with_note=options["dry_run"])
            if options["dry_run"]:
                self.stdout.write(f"To: {address}\nSubject: {subject}\n\n{text}")
                continue
            message = EmailMultiAlternatives(
                subject=subject,
                body=text,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[address],
            )
            message.attach_alternative(html, "text/html")
            message.send()
            self.stdout.write(f"sent to {address}")
        note = digest.preview_note(workspace, timezone.now(), digest.this_week_roundup(workspace))
        if note and not options["dry_run"]:
            self.stderr.write(f"note: {note}")
