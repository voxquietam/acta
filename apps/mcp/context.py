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

#: Surface for writes that are neither web nor MCP (the GitHub webhook).
SOURCE: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "acta_write_source",
    default=None,
)

#: The agent behind the current MCP call, for :mod:`apps.agents.services`.
AGENT_SCOPE: contextvars.ContextVar[object | None] = contextvars.ContextVar(
    "acta_agent_scope",
    default=None,
)


@contextlib.contextmanager
def mcp_request_scope(client: str = "", *, user=None, token=None, connection: str = ""):
    """Mark the current task/thread as serving a MCP request.

    Use as ``with mcp_request_scope(client=token.name): ...`` around any
    code path that calls into ORM mutations whose SSE broadcasts should
    reach the originating user's browser tab and whose activity rows
    should say they came from an agent.

    With ``user`` and ``token`` the scope also identifies the agent, so
    the rows it writes join its :class:`apps.agents.models.AgentSession`
    (opened on the first change when the agent did not open one).

    Args:
        client: Name of the client making the call — the API token's
            name, which for an OAuth connector is the client name the
            connector registered with ("Claude", "Cursor").
        user: The token's owner.
        token: The :class:`ApiToken` the call authenticated with.
        connection: The MCP connection id — the ``Mcp-Session-Id`` the
            client echoes back, or one id per stdio process. Tells two
            agents sharing one token apart.
    """
    from apps.agents.services import AgentScope

    mcp_token = IS_MCP_REQUEST.set(True)
    client_token = MCP_CLIENT.set((client or "")[:80])
    scope = AgentScope(user=user, token=token, connection=connection or "", client=client) if user else None
    agent_token = AGENT_SCOPE.set(scope)
    try:
        yield scope
    finally:
        AGENT_SCOPE.reset(agent_token)
        MCP_CLIENT.reset(client_token)
        IS_MCP_REQUEST.reset(mcp_token)


@contextlib.contextmanager
def source_scope(via: str, client: str = ""):
    """Mark writes in the block as coming from an integration, not a person.

    Used by the GitHub webhook so the commits and pull requests it turns
    into status changes are logged ``via="github"``.

    Args:
        via: One of ``ActivityLog.VIA_*``.
        client: Free-form origin, such as the repository's full name.
    """
    token = SOURCE.set((via, (client or "")[:80]))
    try:
        yield
    finally:
        SOURCE.reset(token)


def current_via() -> str:
    """Return the surface the current write is coming through.

    Returns:
        ``"mcp"`` inside :func:`mcp_request_scope`, the integration's name
        inside :func:`source_scope`, ``"web"`` otherwise.
    """
    if IS_MCP_REQUEST.get():
        return "mcp"
    source = SOURCE.get()
    return source[0] if source else "web"


def current_client() -> str:
    """Return the MCP client name for the current write, if any.

    Returns:
        The client name inside :func:`mcp_request_scope` or
        :func:`source_scope`, else ``""``.
    """
    if IS_MCP_REQUEST.get():
        return MCP_CLIENT.get()
    source = SOURCE.get()
    return source[1] if source else ""
