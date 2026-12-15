"""Print a fresh Ed25519 key for ``POWERSYNC_JWT_PRIVATE_KEY``."""

from django.core.management.base import BaseCommand

from apps.sync.tokens import generate_private_key_pem


class Command(BaseCommand):
    """Generate the signing key for PowerSync tokens."""

    help = "Print a new Ed25519 private key as a one-line POWERSYNC_JWT_PRIVATE_KEY=... entry for .env"

    def handle(self, *args, **options):
        """Write the ``.env`` line to stdout.

        Args:
            *args: Unused positional arguments.
            **options: Unused command options.
        """
        pem = generate_private_key_pem().strip().replace("\n", "\\n")
        self.stdout.write(f'POWERSYNC_JWT_PRIVATE_KEY="{pem}"')
