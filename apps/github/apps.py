from django.apps import AppConfig


class GithubConfig(AppConfig):
    """Commits and pull requests that mention a task key, linked to the task.

    See docs/decisions/0045-agent-sessions.md.
    """

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.github"
    label = "github"
    verbose_name = "GitHub"
