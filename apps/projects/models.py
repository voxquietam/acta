from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import F
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _

SLUG_PREFIX_VALIDATOR = RegexValidator(
    regex=r"^[A-Z]{2,6}$",
    message=_("Slug prefix must be 2–6 uppercase Latin letters."),
)


class Project(models.Model):
    """A project inside a workspace. Owns tasks, updates, and a slug counter.

    Slug prefixes (e.g. ``HRW``) are immutable in practice — changing them
    would invalidate every ``HRW-49``-style reference scattered across
    comments, descriptions, and historical activity log entries.
    See docs/decisions/0007-data-model-task-project.md.
    """

    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="projects",
        help_text="Workspace this project belongs to",
    )
    name = models.CharField(
        max_length=120,
        help_text="Display name of the project",
    )
    icon = models.CharField(
        max_length=40,
        blank=True,
        help_text="Lucide icon name shown next to the project in the sidebar and lists. Optional",
    )
    icon_color = models.CharField(
        max_length=12,
        blank=True,
        help_text=(
            "Accent colour token for the project icon. One of the curated palette keys "
            "(``blue``, ``violet``, ``amber``, ``emerald``, ``rose``, ``sky``, ``orange``, ``zinc``). "
            "Empty string falls back to the neutral subtle-foreground tint"
        ),
    )

    @property
    def icon_color_class(self) -> str:
        """Return the Tailwind text-colour class for the picker token.

        Falls back to ``text-subtle-foreground`` (the neutral tint) on
        empty / unknown values. Keeps templates terse — ``{{
        project.icon_color_class }}`` is the only thing they need to
        render the icon's accent.
        """
        from apps.projects.icons import color_class

        return color_class(self.icon_color)

    description = models.TextField(
        blank=True,
        help_text="Project description in Markdown. Optional",
    )
    definition_of_done = models.TextField(
        blank=True,
        help_text="Markdown rules every task of the project must meet before it is done, shown with each task's spec",
    )
    slug_prefix = models.CharField(
        max_length=6,
        validators=[
            SLUG_PREFIX_VALIDATOR,
        ],
        help_text=("Short uppercase identifier used in task references, e.g. HRW in HRW-49. " "Immutable in practice"),
    )
    lead = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="led_projects",
        help_text="Single user responsible for the project's direction. Implicit member",
    )
    members = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="project_memberships",
        help_text=(
            "Contributors who work on the project. Opt-in list used for 'My Projects' filters "
            "and the subscriber set for project updates. Not enforced on Task.assignee — any "
            "workspace member can still be assigned a task"
        ),
    )
    next_task_number = models.PositiveIntegerField(
        default=1,
        help_text="Counter for the next task to be created in this project. Auto-incremented",
    )
    archived = models.BooleanField(
        default=False,
        help_text="Archived projects are hidden by default but retain their tasks and history",
    )
    notify_members_only = models.BooleanField(
        default=False,
        help_text=(
            "When true, project status updates fan out only to ``members`` (plus the ``lead``) "
            "instead of every workspace member. Off by default to preserve the existing "
            "workspace-wide audience; admins can flip it on private boards"
        ),
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When the project was created",
    )

    class Meta:
        verbose_name = _("Project")
        verbose_name_plural = _("Projects")
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "workspace",
                    "slug_prefix",
                ],
                name="projects_unique_workspace_slug_prefix",
            ),
        ]

    def __str__(self) -> str:
        """Return the project slug prefix and name, e.g. ``HRW · Home Work``."""
        return f"{self.slug_prefix} · {self.name}"

    def clean(self):
        """Validate that ``lead`` (if set) is a member of the workspace.

        The ``members`` M2M set is validated at the serializer / admin
        layer instead — Django can't introspect M2M before the project
        row exists.
        """
        super().clean()
        if self.lead_id and self.workspace_id:
            is_workspace_member = self.workspace.members.filter(pk=self.lead_id).exists()
            if not is_workspace_member:
                raise ValidationError({"lead": _("Lead must be a member of the project's workspace.")})

    def allocate_task_number(self) -> int:
        """Reserve and return the next task number for this project.

        Acquires a row-level lock on the project row via
        ``SELECT FOR UPDATE`` so concurrent task creations serialize
        without colliding on the same number. Numbers are monotonic and
        never reused — deleting a task does not free its number.

        Caller MUST be inside ``transaction.atomic()``; the lock is held
        until the surrounding transaction commits.

        Returns:
            The newly reserved task number.

        Raises:
            Project.DoesNotExist: If the project row was deleted while
                this transaction was preparing to lock it.
        """
        locked = Project.objects.select_for_update().get(pk=self.pk)
        number = locked.next_task_number
        Project.objects.filter(pk=self.pk).update(
            next_task_number=F("next_task_number") + 1,
        )
        return number

    def allocate_task_numbers(self, count: int) -> list[int]:
        """Reserve and return ``count`` consecutive task numbers.

        Bulk variant of :meth:`allocate_task_number` for batch operations
        (project moves, future bulk imports). Atomically increments the
        counter by ``count`` so a single ``SELECT FOR UPDATE`` plus one
        ``UPDATE`` reserves the whole range — no per-row locking.

        Caller MUST be inside ``transaction.atomic()``; the lock is held
        until the surrounding transaction commits.

        Args:
            count: Number of consecutive task numbers to reserve. Must be
                positive.

        Returns:
            A list of length ``count`` with the reserved numbers in
            ascending order.

        Raises:
            ValueError: If ``count`` is not positive.
            Project.DoesNotExist: If the project row was deleted while
                this transaction was preparing to lock it.
        """
        if count <= 0:
            raise ValueError("count must be positive")
        locked = Project.objects.select_for_update().get(pk=self.pk)
        start = locked.next_task_number
        Project.objects.filter(pk=self.pk).update(
            next_task_number=F("next_task_number") + count,
        )
        return list(range(start, start + count))


class ProjectUpdate(models.Model):
    """A Linear-style manual status post on a project.

    See docs/decisions/0009-project-updates.md. Not auto-tracked in the
    activity log — the updates themselves are the audit trail for this
    surface.
    """

    ON_TRACK = "on_track"
    AT_RISK = "at_risk"
    OFF_TRACK = "off_track"
    COMPLETED = "completed"
    HEALTH_CHOICES = [
        (ON_TRACK, _("On track")),
        (AT_RISK, _("At risk")),
        (OFF_TRACK, _("Off track")),
        (COMPLETED, _("Completed")),
    ]

    KIND_MANUAL = "manual"
    KIND_WEEKLY = "weekly"
    KIND_MILESTONE_CLOSED = "milestone_closed"
    KIND_MILESTONE_OVERDUE = "milestone_overdue"
    KIND_MILESTONE_FORECAST = "milestone_forecast"
    KIND_CHOICES = [
        (KIND_MANUAL, _("Written by a person")),
        (KIND_WEEKLY, _("Weekly update")),
        (KIND_MILESTONE_CLOSED, _("Milestone closed")),
        (KIND_MILESTONE_OVERDUE, _("Milestone missed its date")),
        (KIND_MILESTONE_FORECAST, _("Milestone forecast slipped")),
    ]
    MILESTONE_KINDS = [
        KIND_MILESTONE_CLOSED,
        KIND_MILESTONE_OVERDUE,
        KIND_MILESTONE_FORECAST,
    ]

    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="updates",
        help_text="Project this status update is about",
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="project_updates",
        help_text="User who wrote the update",
    )
    health = models.CharField(
        max_length=12,
        choices=HEALTH_CHOICES,
        help_text="Current health signal of the project, judged by the author or computed by Acta for AI updates",
    )
    body = models.TextField(
        help_text="Update body in Markdown",
    )
    stats = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Frozen task-counter snapshot when the author opted into "
            "'Include stats since last update' at compose time. Empty dict "
            "when the toggle was off. Shape: ``{since, until, closed, "
            "in_progress, in_review, planned, ready}``; the snapshot stays "
            "correct even after underlying tasks change or are deleted"
        ),
    )
    kind = models.CharField(
        max_length=20,
        choices=KIND_CHOICES,
        default=KIND_MANUAL,
        help_text=(
            "Who wrote the update and why: a person (manual), or Acta's AI for the weekly round-up "
            "or a milestone that closed, passed its date or whose forecast slipped"
        ),
    )
    milestone = models.ForeignKey(
        "milestones.Milestone",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="project_updates",
        help_text="Milestone a milestone update is about; empty for every other kind",
    )
    facts = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "What Acta computed when its AI wrote the update: the window it covers, why the health "
            "was set as it was, the milestone date it reacted to. Empty on updates people write"
        ),
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When the update was posted",
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        help_text="When the update was last edited",
    )

    class Meta:
        verbose_name = _("Project update")
        verbose_name_plural = _("Project updates")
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
        """Return project, health, and date for the update."""
        return f"{self.project} · {self.health} · {self.created_at:%Y-%m-%d}"

    @property
    def by_ai(self) -> bool:
        """Return True when Acta's AI wrote the update rather than a person."""
        return self.kind != self.KIND_MANUAL

    @property
    def display_body(self) -> str:
        """Return the body as it is shown: AI updates get one bullet per labelled point.

        People's own layout is left alone; only AI bodies, which may hold
        every label in one paragraph, are re-split.
        """
        if not self.by_ai:
            return self.body
        from apps.projects.formatting import split_labelled_bullets

        return split_labelled_bullets(self.body)

    @property
    def is_milestone_update(self) -> bool:
        """Return True for an update written because a milestone closed or slipped."""
        return self.kind in self.MILESTONE_KINDS

    @property
    def was_edited(self) -> bool:
        """Return True if the update was edited after it was posted.

        Mirrors :attr:`apps.comments.models.Comment.was_edited`: the
        ``auto_now_add`` / ``auto_now`` timestamps differ by microseconds
        on the initial INSERT, so a one-second tolerance avoids marking a
        freshly posted update as ``(edited)``.

        Returns:
            True iff ``updated_at`` is more than one second after
            ``created_at``.
        """
        if self.created_at is None or self.updated_at is None:
            return False
        return (self.updated_at - self.created_at).total_seconds() > 1

    @cached_property
    def top_level_comments(self):
        """Return this update's top-level comments, replies prefetched.

        Replies (one level deep) come back via each comment's ``replies``
        relation. Authors are eager-loaded so the thread renders without
        an extra query per row.

        Cached on the instance (and materialized to a list) so the web
        layer can decorate the very objects the template will render —
        e.g. attaching ``reaction_summary`` once, with no second query
        per comment when the template re-reads the thread.

        Returns:
            A list of top-level :class:`apps.comments.models.Comment`
            rows ordered oldest-first, each reply-prefetched.
        """
        return list(
            self.comments.filter(parent__isnull=True)
            .select_related("author")
            .prefetch_related("replies__author")
            .order_by("created_at")
        )


class WorkspaceUpdate(models.Model):
    """A short AI-written round-up of a workspace's week, built from its project updates.

    One per workspace and week. It is pinned above the project updates in
    the Inbox Updates tab and never notifies anyone: the project updates it
    summarises already did. See docs/decisions/0009-project-updates.md.
    """

    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="weekly_updates",
        help_text="Workspace the round-up covers",
    )
    week_start = models.DateField(
        help_text="Monday of the week the round-up covers, in the team's time zone",
    )
    body = models.TextField(
        help_text="The round-up in Markdown, a few lines long",
    )
    updates = models.ManyToManyField(
        ProjectUpdate,
        blank=True,
        related_name="workspace_updates",
        help_text="Project updates the round-up was written from",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When the round-up was written",
    )

    class Meta:
        verbose_name = _("Workspace weekly round-up")
        verbose_name_plural = _("Workspace weekly round-ups")
        ordering = [
            "-week_start",
            "-id",
        ]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "workspace",
                    "week_start",
                ],
                name="projects_unique_workspace_update_week",
            ),
        ]

    def __str__(self) -> str:
        """Return the workspace slug and the week it covers."""
        return f"{self.workspace.slug} · {self.week_start.isoformat()}"

    @property
    def display_body(self) -> str:
        """Return the round-up with one bullet per labelled point, as it is shown."""
        from apps.projects.formatting import split_labelled_bullets

        return split_labelled_bullets(self.body)


class UpdateDigest(models.Model):
    """The weekly email of project updates, sent once per workspace and week.

    The row is written before the emails go out, so a crash or a second
    worker never sends the same week twice; a failed send is not retried.
    See docs/decisions/0009-project-updates.md.
    """

    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="update_digests",
        help_text="Workspace whose week was emailed",
    )
    week_start = models.DateField(
        help_text="Monday of the week the email covers, in the team's time zone",
    )
    recipients = models.PositiveIntegerField(
        default=0,
        help_text="How many people the email was sent to",
    )
    sent_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When the emails were sent",
    )

    class Meta:
        verbose_name = _("Weekly updates email")
        verbose_name_plural = _("Weekly updates emails")
        ordering = [
            "-week_start",
            "-id",
        ]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "workspace",
                    "week_start",
                ],
                name="projects_unique_update_digest_week",
            ),
        ]

    def __str__(self) -> str:
        """Return the workspace slug and the week emailed."""
        return f"{self.workspace.slug} · {self.week_start.isoformat()}"
