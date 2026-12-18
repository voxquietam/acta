"""App config for the server-side AI extras."""

from django.apps import AppConfig


class AiConfig(AppConfig):
    """Optional chat-model features for the web UI; see ADR 0047."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.ai"
    verbose_name = "AI"
