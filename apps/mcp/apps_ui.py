"""MCP Apps views: the cards Claude Desktop draws for Acta's tool results.

MCP Apps (the ``io.modelcontextprotocol/ui`` extension) lets a tool name
an HTML resource; a host that supports it fetches the resource with
``resources/read`` and renders it in a sandboxed iframe next to the
tool's result. The view gets the result over ``postMessage`` and can
call Acta's tools back through the host. Hosts without the extension
ignore the ``_meta`` key and show the JSON text as before, so the text
result stays the source of truth.

The views are plain HTML files in ``apps/mcp/ui`` with the shared CSS
and the hand-written bridge inlined at read time: no build step, no CDN,
nothing the default MCP Apps CSP would block. See
docs/decisions/0046-mcp-phase-3.md.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

#: The extension id a server announces and a tool's ``_meta`` refers to.
EXTENSION_ID = "io.modelcontextprotocol/ui"

#: MIME type hosts require on an MCP Apps resource.
MIME_TYPE = "text/html;profile=mcp-app"

_DIR = Path(__file__).resolve().parent / "ui"

#: ``uri -> (file, name, description)`` of every view.
VIEWS = {
    "ui://acta/task.html": (
        "task.html",
        "Acta task card",
        "A task with its plan, done criteria, epic and status picker; also milestones and briefs",
    ),
    "ui://acta/list.html": (
        "list.html",
        "Acta search results",
        "Tasks, duplicate candidates, comments or milestones as a table",
    ),
    "ui://acta/focus.html": (
        "focus.html",
        "Acta focus",
        "What to do first and why, what is free to pick up, milestones at risk",
    ),
    "ui://acta/proposal.html": (
        "proposal.html",
        "Acta proposal review",
        "Proposed task changes with before/after and Apply selected / Reject",
    ),
}

#: Which view each tool opens.
TOOL_VIEWS = {
    "acta_get": "ui://acta/task.html",
    "acta_search": "ui://acta/list.html",
    "acta_focus": "ui://acta/focus.html",
    "acta_proposal": "ui://acta/proposal.html",
}


def tool_meta(tool_name: str) -> dict[str, Any] | None:
    """Return the ``_meta`` that links a tool to its view, if it has one.

    Both spellings are sent: ``ui.resourceUri`` is the current one and
    ``ui/resourceUri`` the one hosts released before the extension was
    final still read.

    Args:
        tool_name: The tool's catalogue name.

    Returns:
        The ``_meta`` dict, or ``None`` for a tool without a view.
    """
    uri = TOOL_VIEWS.get(tool_name)
    if uri is None:
        return None
    return {
        "ui": {
            "resourceUri": uri,
        },
        "ui/resourceUri": uri,
    }


@lru_cache(maxsize=None)
def render(uri: str) -> str:
    """Return a view's HTML with the shared CSS and bridge inlined.

    Args:
        uri: A ``ui://acta/...`` resource URI.

    Returns:
        The self-contained HTML document.

    Raises:
        KeyError: When no view has that URI.
    """
    filename = VIEWS[uri][0]
    html = (_DIR / filename).read_text(encoding="utf-8")
    css = (_DIR / "_base.css").read_text(encoding="utf-8")
    bridge = (_DIR / "_bridge.js").read_text(encoding="utf-8")
    return html.replace("/*ACTA_CSS*/", css).replace("/*ACTA_BRIDGE*/", bridge)


def list_resources() -> list[dict[str, Any]]:
    """Return the views as ``resources/list`` entries.

    Returns:
        One resource per view.
    """
    return [
        {
            "uri": uri,
            "name": name,
            "description": description,
            "mimeType": MIME_TYPE,
        }
        for uri, (_file, name, description) in VIEWS.items()
    ]


def resource_meta() -> dict[str, Any]:
    """Return the ``_meta`` each view's content carries.

    The views load nothing from the network and call Acta only through
    the host, so the default (empty) CSP fits and none is declared.

    Returns:
        The content ``_meta`` dict.
    """
    return {
        "ui": {
            "prefersBorder": False,
        },
    }


def read_resource(uri: str) -> dict[str, Any]:
    """Return a view as a ``resources/read`` result.

    Args:
        uri: The resource URI the host asked for.

    Returns:
        ``{"contents": [...]}`` with the HTML text.

    Raises:
        ValueError: When no view has that URI.
    """
    if uri not in VIEWS:
        raise ValueError(f"Unknown resource: {uri!r}")
    return {
        "contents": [
            {
                "uri": uri,
                "mimeType": MIME_TYPE,
                "text": render(uri),
                "_meta": resource_meta(),
            },
        ],
    }
