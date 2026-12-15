"""Keep :class:`~apps.accounts.models.PublicProfile` in step with users."""

from django.conf import settings
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import PublicProfile


@receiver(post_save, sender=settings.AUTH_USER_MODEL, dispatch_uid="accounts.public_profile")
def refresh_public_profile(sender, instance, raw=False, **kwargs):
    """Project a saved user into its public profile.

    Args:
        sender: The user model.
        instance: The user that was saved.
        raw: True while loading fixtures, when related rows may not exist yet.
        **kwargs: Remaining signal arguments, unused.
    """
    if raw:
        return
    PublicProfile.refresh_for(instance)
