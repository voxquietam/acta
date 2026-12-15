"""Public profile projection replicated by the sync service (ADR 0040, 0042)."""

import pytest

from apps.accounts.models import PublicProfile
from apps.accounts.tests.factories import UserFactory

pytestmark = pytest.mark.django_db


def test_new_user_gets_a_profile_without_secrets():
    """Creating a user writes the projection, and it holds no secret column."""
    user = UserFactory(
        first_name="Ada",
        last_name="Lovelace",
    )
    profile = PublicProfile.objects.get(user=user)
    assert profile.display_name == "Ada Lovelace"
    assert profile.username == user.username
    assert profile.avatar_color == user.avatar_color
    assert profile.avatar_version == ""
    assert profile.is_active is True
    columns = {field.column for field in PublicProfile._meta.concrete_fields}
    assert columns == {
        "user_id",
        "display_name",
        "username",
        "avatar_color",
        "avatar_version",
        "is_active",
    }


def test_rename_and_deactivation_reach_the_profile():
    """Visible changes to the user are copied on save."""
    user = UserFactory()
    user.first_name = "Grace"
    user.last_name = "Hopper"
    user.is_active = False
    user.save()
    profile = PublicProfile.objects.get(user=user)
    assert profile.display_name == "Grace Hopper"
    assert profile.is_active is False


def test_save_without_visible_change_does_not_write(django_assert_num_queries):
    """A sign-in (``last_login``) costs one read, not a write to a published table."""
    user = UserFactory()
    with django_assert_num_queries(1):
        PublicProfile.refresh_for(user)


def test_profile_goes_with_the_user():
    """Deleting the user deletes its projection."""
    user = UserFactory()
    user.delete()
    assert not PublicProfile.objects.filter(user_id=user.pk).exists()


def test_partial_save_of_unrelated_fields_costs_no_profile_query(django_assert_num_queries):
    """A save limited to fields the profile does not show skips the projection."""
    user = UserFactory()
    user.last_login = None
    with django_assert_num_queries(1):
        user.save(
            update_fields=[
                "last_login",
            ]
        )


def test_partial_save_of_a_shown_field_reaches_the_profile():
    """A save limited to a shown field still refreshes the projection."""
    user = UserFactory()
    user.first_name = "Grace"
    user.save(
        update_fields=[
            "first_name",
        ]
    )
    assert PublicProfile.objects.get(user=user).display_name.startswith("Grace")
