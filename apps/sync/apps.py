from django.apps import AppConfig


class SyncConfig(AppConfig):
    """App config for the local-first sync spike (PowerSync token issuer)."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.sync"
    label = "sync"
