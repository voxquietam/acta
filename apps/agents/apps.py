from django.apps import AppConfig


class AgentsConfig(AppConfig):
    """Work done by AI agents: sessions, their work log, and questions for people.

    See docs/decisions/0045-agent-sessions.md.
    """

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.agents"
    label = "agents"
    verbose_name = "AI agents"
