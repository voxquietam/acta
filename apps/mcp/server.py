"""MCP server bootstrap for Acta (stdio transport).

Builds the :class:`mcp.server.Server` instance and registers the
tools, the prompts and the server instructions. Wired up by
``manage.py mcp_serve`` so Django settings are loaded before any model
import. The HTTP transport in :mod:`apps.mcp.views` serves the same
catalogue.

Tool catalogue lives in :mod:`apps.mcp.tools`, prompts and instructions
in :mod:`apps.mcp.prompts`, the MCP Apps views in :mod:`apps.mcp.apps_ui`.
"""

from __future__ import annotations

import json
from typing import Any
import uuid

from asgiref.sync import sync_to_async
from mcp.server import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.types import GetPromptResult, Prompt, Resource, TextContent, Tool

from acta.version import get_version
from apps.agents.services import finalize_scope
from apps.mcp import apps_ui
from apps.mcp.auth import AuthenticationError, RateLimitExceeded, authenticate_from_env, enforce_rate_limit
from apps.mcp.context import mcp_request_scope
from apps.mcp.prompts import PROMPTS, SERVER_INSTRUCTIONS, get_prompt
from apps.mcp.tools import CALLABLES, TOOLS, reject_unknown_arguments

ACTA_MCP_VERSION = get_version()


def build_server() -> Server:
    """Build the MCP server with Acta's tools registered.

    The server itself is stateless — each tool call re-authenticates
    the calling client (via the same ``ACTA_API_TOKEN`` env var so
    token revocation takes effect immediately). Authentication errors
    are surfaced to the client as tool-call errors with a clear
    message so a misconfigured MCP client config can be debugged
    without server logs.
    """
    server = Server("acta", version=ACTA_MCP_VERSION, instructions=SERVER_INSTRUCTIONS)
    # One stdio process is one client connection: its writes form one
    # agent session at a time (apps.agents.services).
    connection = uuid.uuid4().hex

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        """Return the catalogue of MCP tools Acta exposes."""
        return list(TOOLS)

    @server.list_prompts()
    async def list_prompts() -> list[Prompt]:
        """Return the workflows Acta offers as prompts."""
        return list(PROMPTS)

    @server.get_prompt()
    async def get_prompt_handler(name: str, arguments: dict[str, str] | None) -> GetPromptResult:
        """Expand one prompt for the authenticated caller.

        Args:
            name: The prompt's name.
            arguments: Its arguments as the client sent them.

        Returns:
            The expanded prompt.
        """
        session = await sync_to_async(_safe_authenticate)()
        return await sync_to_async(get_prompt)(session.user, name, arguments)

    @server.list_resources()
    async def list_resources() -> list[Resource]:
        """Return the MCP Apps views the tools link to."""
        return [Resource.model_validate(row) for row in apps_ui.list_resources()]

    @server.read_resource()
    async def read_resource(uri) -> list[ReadResourceContents]:
        """Return one MCP Apps view's HTML.

        Args:
            uri: The ``ui://acta/...`` URI the host asked for.

        Returns:
            The view's HTML with the MCP Apps MIME type and ``_meta``.
        """
        content = apps_ui.read_resource(str(uri))["contents"][0]
        return [
            ReadResourceContents(
                content=content["text"],
                mime_type=content["mimeType"],
                meta=content["_meta"],
            ),
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any] | None) -> list[TextContent]:
        """Dispatch a tool call. Authenticates per-call.

        Args:
            name: Tool name from the tool catalogue.
            arguments: JSON-shaped arguments declared in the tool's
                ``inputSchema``. ``None`` is normalised to ``{}``.

        Returns:
            A list of :class:`TextContent` items — currently a single
            JSON-encoded response per call.

        Raises:
            Exception: Re-raised with a user-friendly message when
                authentication fails or the tool name is unknown.
                MCP clients surface this as the tool-call error.
        """
        session = await sync_to_async(_safe_authenticate)()
        args = arguments or {}

        handler = CALLABLES.get(name)
        if handler is None:
            raise ValueError(f"Unknown tool: {name!r}")
        reject_unknown_arguments(name, args)

        # Tool callables hit Django ORM (sync), so jump out of the
        # async loop for the DB pass. The result is JSON-serialisable
        # (list of dicts) and serialised back in this coroutine. The
        # ``mcp_request_scope`` flag marks the SSE broadcasts so the
        # originating user's browser tab applies the swap (instead of
        # dropping it as a "self" event from a different MCP client).
        with mcp_request_scope(
            client=session.token.name,
            user=session.user,
            token=session.token,
            connection=connection,
        ) as scope:
            payload = await sync_to_async(handler)(session.user, args)
            await sync_to_async(finalize_scope)(scope)
        return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, default=str))]

    return server


def _safe_authenticate():
    """Wrap auth + rate-limit so failures read as actionable tool errors.

    Both errors get a distinct prefix so the LLM (or the client log
    user) can tell auth-misconfig apart from quota-exhaustion. The
    rate-limit pass runs ONLY when auth succeeds — otherwise we'd
    rate-limit nameless attackers, which doesn't add security since
    the auth check itself is the bottleneck.
    """
    try:
        session = authenticate_from_env()
    except AuthenticationError as exc:
        raise RuntimeError(f"Acta MCP authentication failed: {exc}") from exc
    try:
        enforce_rate_limit(session.token)
    except RateLimitExceeded as exc:
        raise RuntimeError(f"Acta MCP rate limit: {exc}") from exc
    return session
