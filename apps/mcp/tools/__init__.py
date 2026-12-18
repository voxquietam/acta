"""Tool registry for the Acta MCP server.

``TOOLS`` is what ``tools/list`` shows a client and ``CALLABLES`` is
what ``tools/call`` accepts: the catalogue in
:mod:`apps.mcp.tools.catalog`, tools grouped by object and outcome
(docs/decisions/0044-mcp-2.md). The first catalogue's one-tool-per-button
names (``acta_task_create``, ``acta_tasks_list``, ``acta_ping``, ...) were
kept callable through phase 2 and removed in phase 3
(docs/decisions/0046-mcp-phase-3.md); their handlers in
:mod:`apps.mcp.tools.read` and :mod:`apps.mcp.tools.write` remain as the
functions the catalogue delegates to.

Each tool is a sync callable taking ``(user, arguments)`` and returning
a JSON-serialisable payload. The transports wrap the call in
``sync_to_async`` so Django ORM access stays sync.
"""

from __future__ import annotations

from apps.mcp import apps_ui
from apps.mcp.tools import catalog

#: The catalogue, with the MCP Apps view each tool opens linked through
#: ``_meta`` (:mod:`apps.mcp.apps_ui`). Hosts without MCP Apps ignore it.
TOOLS = [
    tool.model_copy(update={"meta": apps_ui.tool_meta(tool.name)}) if apps_ui.tool_meta(tool.name) else tool
    for tool in catalog.TOOLS
]

CALLABLES = dict(catalog.CALLABLES)


#: Tool name → the arguments its ``inputSchema`` declares, for the tools
#: that close their schema. Built once; the catalogue is static.
ALLOWED_ARGS = {
    tool.name: set((tool.inputSchema or {}).get("properties", {}))
    for tool in TOOLS
    if (tool.inputSchema or {}).get("additionalProperties") is False
}


def reject_unknown_arguments(name, args):
    """Refuse a call carrying arguments the tool does not declare.

    Every schema says ``additionalProperties: False``. The MCP SDK
    enforces that on the stdio transport, but the HTTP transport in
    :mod:`apps.mcp.views` dispatches straight from ``CALLABLES`` — so
    over HTTP an unknown key used to reach the handler, be ignored, and
    the call still answered with success. A caller cannot tell a no-op
    from a success, so it must not be given one.

    Args:
        name: The tool being called.
        args: The arguments the client sent.

    Raises:
        ValueError: Naming the unknown arguments and what the tool takes.
    """
    allowed = ALLOWED_ARGS.get(name)
    if allowed is None:
        return
    unknown = sorted(set(args) - allowed)
    if not unknown:
        return
    raise ValueError(
        f"{name} does not take {', '.join(unknown)}. " f"It takes: {', '.join(sorted(allowed)) or '(no arguments)'}.",
    )


__all__ = ["TOOLS", "CALLABLES", "ALLOWED_ARGS", "reject_unknown_arguments"]
