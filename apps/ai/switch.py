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

from apps.ai import client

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
