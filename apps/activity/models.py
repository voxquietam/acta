from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _


def default_via() -> str:
    """Return the surface the row being written came through.

    A field default rather than a ``log_event`` argument so every writer
    gets it for free — including the ``bulk_create`` paths in
    :mod:`apps.tasks.bulk` and :mod:`apps.tasks.events`, which build
    :class:`ActivityLog` instances directly. Django calls a callable
    default when the instance is constructed, which is inside the request
    that is doing the writing.

    Returns:
        ``"mcp"`` inside an MCP tool call, ``"web"`` otherwise.
    """
    from apps.mcp.context import current_via

    return current_via()


def default_client() -> str:
    """Return the MCP client's name for the row being written.

    Returns:
        The API token's name inside an MCP tool call, ``""`` otherwise.
    """
    from apps.mcp.context import current_client

    return current_client()


def default_agent_session() -> int | None:
    """Return the agent session the row being written belongs to.

    Inside an MCP call this is the caller's running
    :class:`apps.agents.models.AgentSession`, opened on the spot when the
    agent did not open one, so every change an agent makes can be listed
    and undone as a unit. Outside an MCP call it is ``None``.

    Returns:
        The session's primary key, or ``None``.
    """
    from apps.agents.services import current_session_id

    return current_session_id()


class ActivityLog(models.Model):
    """Append-only event log for the workspace.

    The single source of truth for "who did what, when". Backed by a unified
    JSONB ``payload`` per event so new event types do not require schema
    changes. See docs/decisions/0011-activity-log.md for the design
    rationale and the anti-Kaneo rules baked into this model.
    """

    TARGET_TASK = "task"
    TARGET_COMMENT = "comment"
    TARGET_PROJECT = "project"
    TARGET_WORKSPACE = "workspace"
    TARGET_MEMBER = "member"
    TARGET_ATTACHMENT = "attachment"
    TARGET_MEETING = "meeting"
    TARGET_MILESTONE = "milestone"

    VIA_WEB = "web"
    VIA_MCP = "mcp"
    VIA_GITHUB = "github"
    VIA_CHOICES = [
        (VIA_WEB, _("Web")),
        (VIA_MCP, _("MCP")),
        (VIA_GITHUB, _("GitHub")),
    ]

    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="activity",
        help_text="Workspace this event occurred in. Denormalized for fast feed filtering",
    )
    project = models.ForeignKey(
        "projects.Project",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="activity",
        help_text="Project this event relates to, if applicable",
    )

    target_type = models.CharField(
        max_length=20,
        help_text=(
            "Kind of object the event is about: task, comment, project, workspace, member, "
            "attachment, meeting, or milestone"
        ),
    )
    target_id = models.PositiveBigIntegerField(
        help_text="ID of the target object. Not a foreign key — the row survives target deletion",
    )

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="activity",
        help_text=(
            "User who performed the action. Always set from request.user — never inferred. "
            "Null for system-initiated events"
        ),
    )
    event_type = models.CharField(
        max_length=40,
        help_text="Event category, e.g. task.status_changed, comment.created, member.role_changed",
    )
    payload = models.JSONField(
        default=dict,
        blank=True,
        help_text="Event-specific details as JSON: diffs, denormalized snapshots, metadata",
    )
    bulk_id = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        help_text="Shared by all events emitted from a single bulk operation. Null for one-off events",
    )

    via = models.CharField(
        max_length=12,
        choices=VIA_CHOICES,
        default=default_via,
        help_text=(
            "Surface the change came through: web for the app and its REST API, mcp for an AI agent "
            "calling the MCP server, github for a commit or pull request. The actor is the same person "
            "for web and mcp"
        ),
    )
    client = models.CharField(
        max_length=80,
        blank=True,
        default=default_client,
        help_text=(
            "Name of the MCP client that made the change (the API token's name), or the repository for "
            "github; empty for web changes"
        ),
    )
    agent_session = models.ForeignKey(
        "agents.AgentSession",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=default_agent_session,
        related_name="activity",
        help_text="Agent session that made the change; empty for changes made by people or integrations",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        help_text="When the event was recorded. Always sort timelines by this column, never by id",
    )

    class Meta:
        verbose_name = _("Activity log entry")
        verbose_name_plural = _("Activity log")
        indexes = [
            models.Index(
                fields=[
                    "workspace",
                    "-created_at",
                ],
            ),
            models.Index(
                fields=[
                    "target_type",
                    "target_id",
                    "-created_at",
                ],
            ),
        ]
        ordering = [
            # ``id`` breaks the tie: rows written inside one transaction
            # (a bulk action, an import) share a timestamp, and without a
            # second key the order is whatever the database felt like —
            # which shows up as a feed that reshuffles and a paginated
            # list that repeats or skips a row at the page boundary.
            "-created_at",
            "-id",
        ]

    def __str__(self) -> str:
        """Return ``<event_type> · <target_type>:<target_id> · <date>``."""
        return f"{self.event_type} · {self.target_type}:{self.target_id} · {self.created_at:%Y-%m-%d %H:%M}"
