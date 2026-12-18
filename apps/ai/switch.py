"""Whether the AI extras may show, for the server and for a workspace.

Three gates, all of which must be open: the server has a chat model
configured and not killed by ``ACTA_AI_ENABLED=0``; the workspace has not
turned the extras off; and the circuit breaker does not say the host is
down. Any closed gate keeps every AI element off a freshly rendered page —
no error, no empty box — and the rest of the page is exactly what it would
be on a deployment that never had a model. A panel already on the page
when the host goes down says so in one muted line instead of vanishing.
A merely throttled gateway ("busy") keeps the extras on: the background
jobs wait it out.
"""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _

from apps.ai import client

#: Every AI feature a person can switch off for themself in Settings →
#: Account, as ``(key, label, what it is)``. The keys are stored in
#: ``User.ai_off``; the workspace switch and the server still win.
FEATURES = [
    (
        "tldr",
        _("TL;DR"),
        _("A short summary at the top of long tasks and epics."),
    ),
    (
        "discussion",
        _("Discussion summary"),
        _("What was decided in a long comment thread."),
    ),
    (
        "milestone",
        _("Milestone summary and risk"),
        _("A short summary of an open milestone and, when it is at risk, what slows it."),
    ),
    (
        "create",
        _("Suggestions when creating a task"),
        _("Where the new task probably belongs and why the look-alikes look alike."),
    ),
    (
        "search",
        _("Search in plain words"),
        _('"Find with AI" in the command palette turns a request into filters.'),
    ),
    (
        "dashboard",
        _("Dashboard cards"),
        _("Hidden links between projects, what the work was about, goal vs actual work."),
    ),
    (
        "before_start",
        _("Before you start"),
        _("Questions to settle and splits for your next tasks in My Work."),
    ),
    (
        "prep",
        _("How similar work was done before"),
        _("A brief from similar finished tasks, on a task's page."),
    ),
    (
        "inbox",
        _("Inbox cards"),
        _("Urgent by the wording, questions probably for you, decisions missing from tasks."),
    ),
]

#: The feature keys alone.
FEATURE_KEYS = {key for key, _label, _hint in FEATURES}

#: Status keys the settings card renders.
STATUS_OFF_SERVER = "server_off"
STATUS_OFF_WORKSPACE = "workspace_off"
STATUS_DOWN = "down"
STATUS_ON = "on"


def allowed_for(workspace) -> bool:
    """Return whether the server and ``workspace`` have the AI extras on at all.

    Unlike :func:`enabled_for` this ignores the circuit breaker, so a panel
    that is already waiting can explain an outage instead of vanishing.

    Args:
        workspace: A ``Workspace`` or ``None``.

    Returns:
        True when the server has a model and the workspace has not turned it off.
    """
    if workspace is None or not getattr(workspace, "ai_enabled", False):
        return False
    return client.configured()


def enabled_for(workspace) -> bool:
    """Return whether AI elements may render for ``workspace`` right now.

    Args:
        workspace: A ``Workspace`` or ``None``.

    Returns:
        True only when every gate is open.
    """
    return allowed_for(workspace) and not client.is_down()


def feature_on(user, key: str) -> bool:
    """Return whether ``user`` has kept the AI feature ``key`` on.

    Args:
        user: The reader; anonymous users have every feature on.
        key: One of ``FEATURE_KEYS``.

    Returns:
        False when the user switched it off in their settings.
    """
    off = getattr(user, "ai_off", None) or []
    return key not in off


def status(workspace) -> str:
    """Return one key describing why AI is or is not on, for the settings card.

    Args:
        workspace: The workspace being configured.

    Returns:
        One of the ``STATUS_*`` keys.
    """
    if not client.configured():
        return STATUS_OFF_SERVER
    if not workspace.ai_enabled:
        return STATUS_OFF_WORKSPACE
    if client.is_down():
        return STATUS_DOWN
    return STATUS_ON
