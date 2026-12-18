"""Agent sessions, their work log, and the questions agents put to people.

An :class:`AgentSession` is one stretch of work an AI client did through
the MCP server: a Claude Code conversation, a Claude Desktop chat. Every
activity-log row written during it points back at it
(``ActivityLog.agent_session``), which is what makes "show me what the
agent did" and "undo all of it" possible. The agent can also describe its
work on the session — a plan, steps, test results, a summary — as
:class:`AgentSessionEntry` rows, shown on the task apart from the
comments people write.

An :class:`AgentDecision` is a question an agent could not answer on its
own. It lands in the person's inbox; the answer goes back to the agent
the next time it checks. See docs/decisions/0045-agent-sessions.md.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _


class AgentSession(models.Model):
    """One stretch of work an AI agent did on a person's behalf."""

    STATUS_RUNNING = "running"
    STATUS_DONE = "done"
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (STATUS_RUNNING, _("Running")),
        (STATUS_DONE, _("Done")),
        (STATUS_FAILED, _("Failed")),
        (STATUS_CANCELLED, _("Cancelled")),
    ]
    FINISHED_STATUSES = [
        STATUS_DONE,
        STATUS_FAILED,
        STATUS_CANCELLED,
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="agent_sessions",
        help_text="Person the agent works for: the owner of the API token it calls with",
    )
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="agent_sessions",
        help_text="Workspace the session worked in, taken from its task or its first change",
    )
    task = models.ForeignKey(
        "tasks.Task",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_sessions",
        help_text="Task the agent said it is working on, if it said",
    )
    token = models.ForeignKey(
        "accounts.ApiToken",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_sessions",
        help_text="API token the agent called with",
    )
    connection = models.CharField(
        max_length=64,
        blank=True,
        db_index=True,
        help_text="MCP connection id (Mcp-Session-Id, or one per stdio process) that tells parallel agents apart",
    )
    client = models.CharField(
        max_length=80,
        blank=True,
        help_text="Name of the MCP client, from the API token or the client's own handshake",
    )
    title = models.CharField(
        max_length=200,
        blank=True,
        help_text="What the agent set out to do, in its own words",
    )
    status = models.CharField(
        max_length=12,
        choices=STATUS_CHOICES,
        default=STATUS_RUNNING,
        db_index=True,
        help_text="running until the agent finishes it or it goes idle; then done, failed or cancelled",
    )
    implicit = models.BooleanField(
        default=False,
        help_text="Opened by the server on the agent's first change rather than by the agent itself",
    )
    plan = models.JSONField(
        default=list,
        blank=True,
        help_text="The agent's plan as a checklist: a list of {text, done}",
    )
    summary = models.TextField(
        blank=True,
        help_text="What the agent says it did, in Markdown, written when it finishes",
    )
    started_at = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        help_text="When the session opened",
    )
    last_activity_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When the agent last changed something or wrote to the log; decides when a session is idle",
    )
    finished_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the session was finished, by the agent or by going idle",
    )
    reverted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When a person undid the session's changes",
    )
    reverted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_sessions_reverted",
        help_text="Person who undid the session's changes",
    )

    class Meta:
        verbose_name = _("Agent session")
        verbose_name_plural = _("Agent sessions")
        ordering = [
            "-started_at",
            "-id",
        ]
        indexes = [
            models.Index(
                fields=[
                    "workspace",
                    "-started_at",
                ],
            ),
            models.Index(
                fields=[
                    "token",
                    "status",
                    "-last_activity_at",
                ],
            ),
        ]

    def __str__(self) -> str:
        """Return ``#<id> <title or client>``."""
        return f"#{self.pk} {self.title or self.client or 'agent'}"

    @property
    def is_running(self) -> bool:
        """Whether the session is still open."""
        return self.status == self.STATUS_RUNNING

    @property
    def display_title(self) -> str:
        """Return the title, falling back to the task's or a generic one.

        Returns:
            Text for a list row.
        """
        if self.title:
            return self.title
        if self.task_id:
            return f"{self.task.slug} {self.task.title}"
        return str(_("Changes made by %(client)s") % {"client": self.client or "MCP"})


class AgentSessionEntry(models.Model):
    """One line of an agent's work log: a step, a test run, a PR, the result."""

    KIND_STEP = "step"
    KIND_NOTE = "note"
    KIND_PR = "pr"
    KIND_COMMIT = "commit"
    KIND_TEST = "test"
    KIND_RESULT = "result"
    KIND_ERROR = "error"
    KIND_QUESTION = "question"
    KIND_ANSWER = "answer"
    KIND_CHOICES = [
        (KIND_STEP, _("Step")),
        (KIND_NOTE, _("Note")),
        (KIND_PR, _("Pull request")),
        (KIND_COMMIT, _("Commit")),
        (KIND_TEST, _("Tests")),
        (KIND_RESULT, _("Result")),
        (KIND_ERROR, _("Error")),
        (KIND_QUESTION, _("Question")),
        (KIND_ANSWER, _("Answer")),
    ]
    #: Kinds an agent may write through ``acta_session action=log``; the
    #: question and answer rows come from ``ask`` and from the person.
    LOGGABLE_KINDS = [
        KIND_STEP,
        KIND_NOTE,
        KIND_PR,
        KIND_COMMIT,
        KIND_TEST,
        KIND_RESULT,
        KIND_ERROR,
    ]

    session = models.ForeignKey(
        AgentSession,
        on_delete=models.CASCADE,
        related_name="entries",
        help_text="Session this line belongs to",
    )
    kind = models.CharField(
        max_length=12,
        choices=KIND_CHOICES,
        default=KIND_NOTE,
        help_text="What the line records: step, note, pr, commit, test, result, error, question or answer",
    )
    text = models.TextField(
        help_text="The line itself, in Markdown",
    )
    url = models.URLField(
        max_length=500,
        blank=True,
        help_text="Link that goes with the line: a pull request, a commit, a CI run",
    )
    ok = models.BooleanField(
        null=True,
        blank=True,
        help_text="For a test run or a step: whether it passed. Empty when it does not apply",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When the line was written",
    )

    class Meta:
        verbose_name = _("Agent work log entry")
        verbose_name_plural = _("Agent work log")
        ordering = [
            "created_at",
            "id",
        ]

    def __str__(self) -> str:
        """Return ``<kind>: <first 60 characters>``."""
        return f"{self.kind}: {self.text[:60]}"


class AgentDecision(models.Model):
    """A question an agent put to a person, and the person's answer."""

    STATUS_OPEN = "open"
    STATUS_ANSWERED = "answered"
    STATUS_WITHDRAWN = "withdrawn"
    STATUS_CHOICES = [
        (STATUS_OPEN, _("Waiting for an answer")),
        (STATUS_ANSWERED, _("Answered")),
        (STATUS_WITHDRAWN, _("Withdrawn")),
    ]

    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="agent_decisions",
        help_text="Workspace the question belongs to",
    )
    session = models.ForeignKey(
        AgentSession,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="decisions",
        help_text="Agent session that asked",
    )
    task = models.ForeignKey(
        "tasks.Task",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_decisions",
        help_text="Task the question is about, if any",
    )
    asked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="agent_decisions_asked",
        help_text="Person whose agent asked: the owner of the API token",
    )
    addressed_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_decisions_received",
        help_text="Person who should answer; the asker when the agent named nobody",
    )
    question = models.TextField(
        help_text="The question, in Markdown",
    )
    options = models.JSONField(
        default=list,
        blank=True,
        help_text="Answers the agent offers as buttons; free text is always allowed too",
    )
    status = models.CharField(
        max_length=12,
        choices=STATUS_CHOICES,
        default=STATUS_OPEN,
        db_index=True,
        help_text="open until answered or withdrawn",
    )
    answer = models.TextField(
        blank=True,
        help_text="The person's answer: the option they chose or what they wrote",
    )
    answered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_decisions_answered",
        help_text="Person who answered",
    )
    answered_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the question was answered or withdrawn",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        help_text="When the agent asked",
    )

    class Meta:
        verbose_name = _("Agent question")
        verbose_name_plural = _("Agent questions")
        ordering = [
            "-created_at",
            "-id",
        ]
        indexes = [
            models.Index(
                fields=[
                    "addressed_to",
                    "status",
                    "-created_at",
                ],
            ),
        ]

    def __str__(self) -> str:
        """Return ``#<id> <first 60 characters of the question>``."""
        return f"#{self.pk} {self.question[:60]}"


class AgentProposal(models.Model):
    """A batch of task changes an agent proposes and a person approves.

    Proposal mode (ADR 0046): instead of re-planning fifty tasks at once,
    an agent files the changes as one proposal with a diff. The person
    reviews it in their own AI client (or in its MCP Apps card) and
    applies all of it, part of it, or none. Nothing touches the tasks
    until then.
    """

    STATUS_OPEN = "open"
    STATUS_APPLIED = "applied"
    STATUS_PARTIAL = "partial"
    STATUS_REJECTED = "rejected"
    STATUS_WITHDRAWN = "withdrawn"
    STATUS_CHOICES = [
        (STATUS_OPEN, _("Waiting for review")),
        (STATUS_APPLIED, _("Applied")),
        (STATUS_PARTIAL, _("Partly applied")),
        (STATUS_REJECTED, _("Rejected")),
        (STATUS_WITHDRAWN, _("Withdrawn")),
    ]

    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="agent_proposals",
        help_text="Workspace every task of the proposal belongs to",
    )
    session = models.ForeignKey(
        AgentSession,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="proposals",
        help_text="Agent session that proposed the changes",
    )
    task = models.ForeignKey(
        "tasks.Task",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_proposals",
        help_text="Task the proposal is about as a whole, such as the epic being planned",
    )
    proposed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="agent_proposals_made",
        help_text="Person whose agent proposed: the owner of the API token",
    )
    addressed_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_proposals_received",
        help_text="Person who should review it; the proposer when the agent named nobody",
    )
    title = models.CharField(
        max_length=200,
        help_text="What the proposal does, in a line",
    )
    summary = models.TextField(
        blank=True,
        help_text="Why the agent proposes it, in Markdown",
    )
    items = models.JSONField(
        default=list,
        help_text="The changes: a list of {op, slug, args, before, status, result, error}",
    )
    status = models.CharField(
        max_length=12,
        choices=STATUS_CHOICES,
        default=STATUS_OPEN,
        db_index=True,
        help_text="open until applied, rejected or withdrawn",
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_proposals_decided",
        help_text="Person who applied, rejected or withdrew it",
    )
    decided_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When it was applied, rejected or withdrawn",
    )
    note = models.TextField(
        blank=True,
        help_text="What the reviewer said when deciding",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        help_text="When the agent proposed it",
    )

    class Meta:
        verbose_name = _("Agent proposal")
        verbose_name_plural = _("Agent proposals")
        ordering = [
            "-created_at",
            "-id",
        ]
        indexes = [
            models.Index(
                fields=[
                    "addressed_to",
                    "status",
                    "-created_at",
                ],
            ),
        ]

    def __str__(self) -> str:
        """Return ``#<id> <title>``."""
        return f"#{self.pk} {self.title}"
