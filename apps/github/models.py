"""A commit or pull request linked to a task because it mentions the task's key."""

from django.db import models
from django.utils.translation import gettext_lazy as _


class CodeLink(models.Model):
    """One commit or pull request that names a task, as last seen."""

    KIND_COMMIT = "commit"
    KIND_PR = "pr"
    KIND_CHOICES = [
        (KIND_COMMIT, _("Commit")),
        (KIND_PR, _("Pull request")),
    ]

    STATE_PUSHED = "pushed"
    STATE_LANDED = "landed"
    STATE_DRAFT = "draft"
    STATE_OPEN = "open"
    STATE_MERGED = "merged"
    STATE_CLOSED = "closed"
    STATE_CHOICES = [
        (STATE_PUSHED, _("Pushed")),
        (STATE_LANDED, _("Landed")),
        (STATE_DRAFT, _("Draft")),
        (STATE_OPEN, _("Open")),
        (STATE_MERGED, _("Merged")),
        (STATE_CLOSED, _("Closed")),
    ]

    task = models.ForeignKey(
        "tasks.Task",
        on_delete=models.CASCADE,
        related_name="code_links",
        help_text="Task the commit or pull request mentions",
    )
    kind = models.CharField(
        max_length=8,
        choices=KIND_CHOICES,
        help_text="commit or pr",
    )
    repo = models.CharField(
        max_length=200,
        blank=True,
        help_text="Repository's full name, owner/name",
    )
    ref = models.CharField(
        max_length=64,
        help_text="Commit SHA or pull request number",
    )
    url = models.URLField(
        max_length=500,
        help_text="Link to the commit or pull request on GitHub",
    )
    title = models.CharField(
        max_length=300,
        blank=True,
        help_text="Commit subject line or pull request title",
    )
    branch = models.CharField(
        max_length=200,
        blank=True,
        help_text="Branch the commit was pushed to, or the pull request's head branch",
    )
    state = models.CharField(
        max_length=8,
        choices=STATE_CHOICES,
        help_text="pushed or landed for a commit; draft, open, merged or closed for a pull request",
    )
    author = models.CharField(
        max_length=100,
        blank=True,
        help_text="GitHub login or name of whoever wrote it",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When the link was first seen",
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        help_text="When the link was last updated from GitHub",
    )

    class Meta:
        verbose_name = _("Code link")
        verbose_name_plural = _("Code links")
        ordering = [
            "-updated_at",
            "-id",
        ]
        indexes = [
            models.Index(
                fields=[
                    "task",
                    "kind",
                ],
            ),
        ]

    def __str__(self) -> str:
        """Return ``<repo> <ref>``."""
        return f"{self.repo} {self.ref}"

    @property
    def short_ref(self) -> str:
        """Return ``#12`` for a pull request or the first seven SHA characters."""
        return f"#{self.ref}" if self.kind == self.KIND_PR else self.ref[:7]
