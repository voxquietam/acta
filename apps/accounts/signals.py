"""Keep :class:`~apps.accounts.models.PublicProfile` in step with users."""

from django.conf import settings
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import PublicProfile

PROFILE_SOURCE_FIELDS = frozenset(
    {
        "first_name",
        "last_name",
        "username",
        "avatar",
        "is_active",
    }
)


@receiver(post_save, sender=settings.AUTH_USER_MODEL, dispatch_uid="accounts.public_profile")
def refresh_public_profile(sender, instance, raw=False, update_fields=None, **kwargs):
    """Project a saved user into its public profile.

    Args:
        sender: The user model.
        instance: The user that was saved.
        raw: True while loading fixtures, when related rows may not exist yet.
        update_fields: Fields named by a partial save; when none of them
            feeds the profile, the save is skipped without a query.
        **kwargs: Remaining signal arguments, unused.
    """
    if raw:
        return
    if update_fields is not None and not PROFILE_SOURCE_FIELDS.intersection(update_fields):
        return
    PublicProfile.refresh_for(instance)
