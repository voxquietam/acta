"""Tool registry for the Acta MCP server.

``TOOLS`` is what ``tools/list`` shows a client: the MCP 2.0 catalogue
in :mod:`apps.mcp.tools.catalog`, thirteen tools grouped by object and
outcome (docs/decisions/0044-mcp-2.md).

``CALLABLES`` is what ``tools/call`` accepts. It holds the catalogue
plus every tool name of the first catalogue (``acta_task_create``,
``acta_tasks_list``, ...) from :mod:`apps.mcp.tools.read` and
:mod:`apps.mcp.tools.write`. Those are no longer listed, so a model
never sees them, but a script or a saved client config that calls one
by name keeps working while it moves to the new names.

Each tool is a sync callable taking ``(user, arguments)`` and returning
a JSON-serialisable payload. The transports wrap the call in
``sync_to_async`` so Django ORM access stays sync.
"""

from __future__ import annotations

from apps.mcp.tools import catalog, read, write

TOOLS = list(catalog.TOOLS)

#: The first catalogue, kept callable by name but not listed.
LEGACY_TOOLS = read.TOOLS + write.TOOLS

CALLABLES = {**read.CALLABLES, **write.CALLABLES, **catalog.CALLABLES}


#: Tool name → the arguments its ``inputSchema`` declares, for the tools
#: that close their schema. Built once; the catalogue is static.
ALLOWED_ARGS = {
    tool.name: set((tool.inputSchema or {}).get("properties", {}))
    for tool in [*LEGACY_TOOLS, *TOOLS]
    if (tool.inputSchema or {}).get("additionalProperties") is False
}


def reject_unknown_arguments(name, args):
    """Refuse a call carrying arguments the tool does not declare.

    Every schema says ``additionalProperties: False``. The MCP SDK
    enforces that on the stdio transport, but the HTTP transport in
    :mod:`apps.mcp.views` dispatches straight from ``CALLABLES`` — so
    over HTTP an unknown key used to reach the handler, be ignored, and
    the call still answered with success. That is the worst answer
    available: ``acta_task_update`` with ``kind="epic"`` reported a
    conversion it had not performed. A caller cannot tell a no-op from
    a success, so it must not be given one.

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


__all__ = ["TOOLS", "LEGACY_TOOLS", "CALLABLES", "ALLOWED_ARGS", "reject_unknown_arguments"]
