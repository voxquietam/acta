from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.utils.translation import gettext_lazy as _


class Meeting(models.Model):
    """A logged call or meeting — a first-class record, not a task.

    Captures that time was spent talking: when it happened, how long it
    ran, who took part, free-form notes, and which tasks it touched. The
    duration lives on the meeting as a whole; a linked task surfaces the
    meeting in its detail view and rolls up the minutes for context (a
    single meeting linked to N tasks shows its full duration on each — the
    rollup is a "time spent around this task" signal, not per-task billing,
    so aggregate totals are computed over ``Meeting`` rows, never by summing
    across tasks). See docs/decisions/0030-meetings.md.

    A meeting is either logged by hand (``source="manual"``) or imported
    from a member's calendar feed (``source="ical"``, see
    :class:`CalendarFeed` and docs/decisions/0043-calendar-import.md). An
    imported meeting is the same row: notes, tasks, project and comments
    added in Acta are never touched by later syncs.
    """

    SOURCE_MANUAL = "manual"
    SOURCE_ICAL = "ical"
    SOURCE_CHOICES = [
        (SOURCE_MANUAL, _("Logged in Acta")),
        (SOURCE_ICAL, _("Calendar")),
    ]

    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="meetings",
        help_text="Workspace the meeting belongs to; meetings are workspace-level and may link tasks across projects",
    )
    project = models.ForeignKey(
        "projects.Project",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="meetings",
        help_text="Optional project tag; cleared (not deleted) if the project is removed",
    )
    title = models.CharField(
        max_length=200,
        help_text="Short title shown in the calls list and on linked tasks",
    )
    happened_at = models.DateTimeField(
        help_text="When the call took place",
    )
    duration_minutes = models.PositiveIntegerField(
        validators=[
            MinValueValidator(1),
        ],
        help_text="Time spent on the call, in minutes; the whole-meeting duration that rolls up to linked tasks",
    )
    participants = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="meetings_attended",
        help_text="Workspace members who took part in the call",
    )
    notes = models.TextField(
        blank=True,
        help_text="Free-form Markdown notes or outcomes from the call",
    )
    tasks = models.ManyToManyField(
        "tasks.Task",
        blank=True,
        related_name="meetings",
        help_text="Tasks this call relates to; the meeting appears on each linked task's detail view",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="meetings_created",
        help_text="Who logged the meeting; null if that user was later deleted",
    )
    source = models.CharField(
        max_length=10,
        choices=SOURCE_CHOICES,
        default=SOURCE_MANUAL,
        help_text="Where the meeting came from: logged by hand or imported from a calendar feed",
    )
    external_uid = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="Calendar event UID plus occurrence start for imported meetings; empty for manual ones",
    )
    external_url = models.URLField(
        max_length=1000,
        blank=True,
        default="",
        help_text="Video-call join link (Zoom, Meet, Teams, ...) found in the calendar event",
    )
    calendar_feed = models.ForeignKey(
        "meetings.CalendarFeed",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="meetings",
        help_text="Calendar feed that imported this meeting; null for manual meetings or a removed feed",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When the meeting record was created",
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        help_text="When the meeting record was last edited",
    )

    class Meta:
        verbose_name = _("Meeting")
        verbose_name_plural = _("Meetings")
        ordering = [
            "-happened_at",
        ]
        indexes = [
            models.Index(
                fields=[
                    "workspace",
                    "-happened_at",
                ],
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "workspace",
                    "external_uid",
                ],
                condition=~models.Q(external_uid=""),
                name="meeting_unique_external_uid_per_workspace",
            ),
        ]

    def __str__(self) -> str:
        """Return the title and the date/time the call happened."""
        return f"{self.title} · {self.happened_at:%Y-%m-%d %H:%M}"

    @property
    def was_edited(self) -> bool:
        """Return True if the meeting was edited after it was created.

        Mirrors :attr:`apps.projects.models.ProjectUpdate.was_edited`: the
        ``auto_now_add`` / ``auto_now`` timestamps differ by microseconds on
        the initial INSERT, so a one-second tolerance avoids flagging a
        freshly logged meeting as ``(edited)``.

        Returns:
            True iff ``updated_at`` is more than one second after
            ``created_at``.
        """
        if self.created_at is None or self.updated_at is None:
            return False
        return (self.updated_at - self.created_at).total_seconds() > 1

    def human_duration(self) -> str:
        """Return the duration as a compact ``Hh Mm`` string.

        Examples: ``"45m"``, ``"1h"``, ``"1h 30m"``. Used in the calls
        list and on the linked-task rollup.

        Returns:
            A short human-readable duration label.
        """
        hours, minutes = divmod(self.duration_minutes, 60)
        if hours and minutes:
            return _("%(h)sh %(m)sm") % {"h": hours, "m": minutes}
        if hours:
            return _("%(h)sh") % {"h": hours}
        return _("%(m)sm") % {"m": minutes}


class CalendarFeed(models.Model):
    """A member's calendar subscription (iCal / ICS URL) that feeds calls.

    The user pastes the secret iCal address of a calendar (Google, Outlook,
    Apple, Yandex, ...). A django-q job fetches it every few minutes and
    turns the events that look like calls into :class:`Meeting` rows of the
    chosen workspace. See docs/decisions/0043-calendar-import.md.
    """

    MODE_VIDEO = "video"
    MODE_VIDEO_OR_COLLEAGUES = "video_or_colleagues"
    MODE_ALL = "all"
    MODE_CHOICES = [
        (MODE_VIDEO, _("Only events with a video link")),
        (MODE_VIDEO_OR_COLLEAGUES, _("Video link or a colleague invited")),
        (MODE_ALL, _("Every timed event")),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="calendar_feeds",
        help_text="Member whose calendar this is; imported calls list them as a participant",
    )
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="calendar_feeds",
        help_text="Workspace the imported calls land in",
    )
    name = models.CharField(
        max_length=80,
        blank=True,
        help_text="Optional label shown in settings, e.g. Work calendar",
    )
    url = models.URLField(
        max_length=2000,
        help_text="Secret iCal (ICS) address of the calendar; treat it like a password",
    )
    mode = models.CharField(
        max_length=24,
        choices=MODE_CHOICES,
        default=MODE_VIDEO_OR_COLLEAGUES,
        help_text="Which calendar events count as calls",
    )
    ignore_keywords = models.TextField(
        blank=True,
        help_text="Comma- or newline-separated words; events whose title contains one are skipped",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Paused feeds are not fetched",
    )
    last_synced_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the feed was last fetched successfully",
    )
    last_error = models.CharField(
        max_length=500,
        blank=True,
        help_text="Error from the last fetch attempt; empty when it succeeded",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When the feed was added",
    )

    class Meta:
        verbose_name = _("Calendar feed")
        verbose_name_plural = _("Calendar feeds")
        ordering = [
            "created_at",
        ]

    def __str__(self) -> str:
        """Return the label (or host) and the owner."""
        return f"{self.display_name} · {self.user}"

    @property
    def display_name(self) -> str:
        """Return the label, falling back to the feed's host name.

        Returns:
            The user-given name, or the URL host when no name is set.
        """
        if self.name:
            return self.name
        from urllib.parse import urlsplit

        return urlsplit(self.url).hostname or self.url

    def keyword_list(self) -> list[str]:
        """Return the lower-cased ignore keywords.

        Returns:
            Non-empty keywords split on commas and newlines.
        """
        raw = self.ignore_keywords.replace("\n", ",")
        return [k.strip().lower() for k in raw.split(",") if k.strip()]


class DismissedCalendarEvent(models.Model):
    """An imported calendar occurrence a member deleted from Acta.

    Deleting an imported call records its ``external_uid`` here so the next
    sync does not bring it back.
    """

    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="dismissed_calendar_events",
        help_text="Workspace the dismissed call belonged to",
    )
    external_uid = models.CharField(
        max_length=500,
        help_text="Calendar event UID plus occurrence start of the deleted call",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When the call was deleted",
    )

    class Meta:
        verbose_name = _("Dismissed calendar event")
        verbose_name_plural = _("Dismissed calendar events")
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "workspace",
                    "external_uid",
                ],
                name="dismissed_event_unique_per_workspace",
            ),
        ]

    def __str__(self) -> str:
        """Return the dismissed UID."""
        return self.external_uid


class CallsExportToken(models.Model):
    """Secret token behind a member's read-only ICS feed of Acta calls.

    The URL ``/calls/feed/<token>.ics`` lets any calendar app subscribe to
    the calls the member takes part in, in one workspace. Regenerating the
    token invalidates the old URL.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="calls_export_tokens",
        help_text="Member whose calls the feed lists",
    )
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="calls_export_tokens",
        help_text="Workspace whose calls the feed lists",
    )
    token = models.CharField(
        max_length=64,
        unique=True,
        help_text="Random URL-safe secret that authenticates the feed URL",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When the token was generated",
    )

    class Meta:
        verbose_name = _("Calls export token")
        verbose_name_plural = _("Calls export tokens")
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "user",
                    "workspace",
                ],
                name="calls_export_token_one_per_member",
            ),
        ]

    def __str__(self) -> str:
        """Return the owner and workspace."""
        return f"{self.user} · {self.workspace_id}"
