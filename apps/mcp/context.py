"""Per-request context for the MCP transports.

Set by the MCP request entrypoints (HTTP view + stdio command) for the
duration of a single tool call, and read in two places:

* :func:`apps.tasks.events.broadcast_task_events` and
  :func:`apps.activity.services.log_event` mark SSE payloads as
  ``via_mcp``. The browser uses that flag to skip the "ignore self"
  filter — a MCP-driven write came from a *different* client (Claude
  Desktop, Cursor, curl) so the browser tab needs to apply the swap
  even when the acting user is the one logged in.
* :class:`apps.activity.models.ActivityLog` stamps every row written
  under the scope with ``via="mcp"`` and the client's name, so the log
  can answer "what did the agent do" long after the request is gone.

Implemented as :class:`contextvars.ContextVar` so per-request state
doesn't leak between concurrent ASGI requests sharing the worker.
"""

from __future__ import annotations

import contextlib
import contextvars

IS_MCP_REQUEST: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "acta_is_mcp_request",
    default=False,
)

MCP_CLIENT: contextvars.ContextVar[str] = contextvars.ContextVar(
    "acta_mcp_client",
    default="",
)


@contextlib.contextmanager
def mcp_request_scope(client: str = ""):
    """Mark the current task/thread as serving a MCP request.

    Use as ``with mcp_request_scope(client=token.name): ...`` around any
    code path that calls into ORM mutations whose SSE broadcasts should
    reach the originating user's browser tab and whose activity rows
    should say they came from an agent.

    Args:
        client: Name of the client making the call — the API token's
            name, which for an OAuth connector is the client name the
            connector registered with ("Claude", "Cursor").
    """
    mcp_token = IS_MCP_REQUEST.set(True)
    client_token = MCP_CLIENT.set((client or "")[:80])
    try:
        yield
    finally:
        MCP_CLIENT.reset(client_token)
        IS_MCP_REQUEST.reset(mcp_token)


def current_via() -> str:
    """Return the surface the current write is coming through.

    Returns:
        ``"mcp"`` inside :func:`mcp_request_scope`, ``"web"`` otherwise.
    """
    return "mcp" if IS_MCP_REQUEST.get() else "web"


def current_client() -> str:
    """Return the MCP client name for the current write, if any.

    Returns:
        The client name inside :func:`mcp_request_scope`, else ``""``.
    """
    return MCP_CLIENT.get() if IS_MCP_REQUEST.get() else ""
