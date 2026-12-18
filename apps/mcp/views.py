"""HTTP transport for the Acta MCP server.

Companion to :mod:`apps.mcp.server`'s stdio transport. stdio is the
admin-local path (one ``ACTA_API_TOKEN`` env var, no public network).
This view is the prod-shared path: any user with an API token from
``/accounts/settings/`` can point their MCP client at
``https://actaspace.com/mcp/`` and authenticate with the
``Authorization: Token <secret>`` header — no SSH, no wrapper script.

Wire protocol: a minimal subset of MCP Streamable HTTP in JSON-response
mode. Each POST is one JSON-RPC envelope; the response is one
JSON-RPC envelope back with ``Content-Type: application/json``. We
don't keep sessions between requests — every request reauthenticates,
so token revocation in the UI takes effect on the next call.

We deliberately skip the full SDK transport
(:class:`mcp.server.streamable_http_manager.StreamableHTTPSessionManager`):
its session lifecycle + SSE streaming buy nothing for short, sync tools
(every Acta tool resolves in well under one HTTP timeout). If we ever
add a streaming tool we can swap to the SDK transport without changing
the URL.
"""

from __future__ import annotations

import json
from typing import Any
import uuid

from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from asgiref.sync import sync_to_async

from apps.agents.services import finalize_scope
from apps.mcp import apps_ui
from apps.mcp.auth import (
    AuthenticatedSession,
    AuthenticationError,
    RateLimitExceeded,
    authenticate_secret,
    enforce_rate_limit,
)
from apps.mcp.context import mcp_request_scope
from apps.mcp.prompts import PROMPTS, SERVER_INSTRUCTIONS, get_prompt
from apps.mcp.server import ACTA_MCP_VERSION
from apps.mcp.tools import CALLABLES, TOOLS, reject_unknown_arguments

# Protocol versions this endpoint speaks, newest first. ``initialize``
# answers with the client's own version when it is one of these and with
# the newest otherwise, which is the negotiation the spec describes and
# the one ``mcp_serve`` (stdio) gets from the SDK. Nothing here depends on
# a session, so the stateless 2026 revision is a matter of adding it.
MCP_PROTOCOL_VERSIONS = [
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
]
MCP_PROTOCOL_VERSION = MCP_PROTOCOL_VERSIONS[0]


@csrf_exempt
async def mcp_http(request: HttpRequest) -> JsonResponse:
    """Single-endpoint MCP JSON-RPC handler.

    Method routing (per MCP spec):
      - ``initialize``           handshake; returns server info + capabilities
      - ``ping``                 keepalive; returns ``{}``
      - ``tools/list``           catalogue
      - ``tools/call``           invoke one tool, return content
      - ``prompts/list``         the workflows in :mod:`apps.mcp.prompts`
      - ``prompts/get``          expand one of them for the caller
      - ``resources/list|read``  the MCP Apps views in :mod:`apps.mcp.apps_ui`
      - ``notifications/*``      fire-and-forget; we ack with 202

    Auth runs before parsing the body so a malformed but unauthenticated
    request still gets a clean 401 instead of leaking parser internals.

    Non-POST verbs get a 405 whose *body* explains itself. Django's
    stock ``require_http_methods`` returns an empty one, and the two
    clients that hit this route routinely — a browser opening the URL,
    and ``mcp-remote`` probing for an SSE stream — then had nothing to
    show but a bare status code, which is how a mis-set bridge flag
    turns into a silent hang.
    """
    if request.method != "POST":
        response = JsonResponse(
            _error(
                None,
                -32600,
                f"{request.method} not supported. This endpoint speaks MCP over HTTP POST only: "
                "send a JSON-RPC body with an 'Authorization: Token <secret>' header. "
                "There is no SSE stream here — bridges such as mcp-remote need --transport http-only.",
            ),
            status=405,
        )
        response["Allow"] = "POST"
        return response

    # Two schemes, one credential store: ``Token`` for a secret the user
    # pasted into a client config, ``Bearer`` for one this server issued
    # over OAuth to a Custom Connector. Both look up the same ApiToken.
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Token "):
        secret = auth_header.removeprefix("Token ").strip()
    elif auth_header.startswith("Bearer "):
        secret = auth_header.removeprefix("Bearer ").strip()
    else:
        # RFC 9728: an unauthenticated request must advertise where to go
        # and get authorised. This header is exactly how Claude Desktop
        # discovers the OAuth flow from nothing but the endpoint URL.
        response = JsonResponse(
            _error(
                None,
                -32001,
                "Missing or malformed Authorization header. Expected 'Token <secret>' "
                "for a hand-issued token, or 'Bearer <secret>' from the OAuth flow.",
            ),
            status=401,
        )
        resource = request.build_absolute_uri("/.well-known/oauth-protected-resource")
        response["WWW-Authenticate"] = f'Bearer resource_metadata="{resource}"'
        return response

    try:
        session = await sync_to_async(authenticate_secret)(secret)
    except AuthenticationError as exc:
        return JsonResponse(_error(None, -32001, str(exc)), status=401)

    try:
        await sync_to_async(enforce_rate_limit)(session.token)
    except RateLimitExceeded as exc:
        return JsonResponse(_error(None, -32002, str(exc)), status=429)

    try:
        msg = json.loads(request.body or b"{}")
    except json.JSONDecodeError as exc:
        return JsonResponse(_error(None, -32700, f"Parse error: {exc.msg}"), status=400)

    method = msg.get("method")
    params = msg.get("params") or {}
    req_id = msg.get("id")

    # Notifications carry no ``id`` per JSON-RPC 2.0 and don't expect a
    # response body. Ack with 202 to keep the client moving.
    if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
        return JsonResponse({}, status=202)

    # Mark every ORM write under this request as MCP-driven so SSE
    # payloads carry ``via_mcp`` and the browser's self-filter applies
    # the swap instead of dropping the event. The connection id groups
    # the writes into the agent's session (apps.agents.services).
    connection = request.headers.get("Mcp-Session-Id", "")[:64]
    if method == "initialize" and not connection:
        connection = uuid.uuid4().hex
    with mcp_request_scope(
        client=session.token.name,
        user=session.user,
        token=session.token,
        connection=connection,
    ) as scope:
        response = JsonResponse(await _dispatch(session, method, params, req_id))
        await sync_to_async(finalize_scope)(scope)
    if method == "initialize":
        # Clients echo this header on every later request of the
        # connection, which is how two Claude Code windows sharing one
        # token get separate agent sessions. Nothing is stored against
        # it and an unknown id is never refused, so the transport stays
        # stateless (and ready for the sessionless 2026 revision).
        response["Mcp-Session-Id"] = connection
    return response


async def _dispatch(session: AuthenticatedSession, method: str | None, params: dict, req_id: Any) -> dict:
    """Route one JSON-RPC method to its handler.

    Unknown methods return a JSON-RPC ``-32601 Method not found`` so
    forward-compatible clients can fall back gracefully.
    """
    if method == "initialize":
        asked = params.get("protocolVersion")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": asked if asked in MCP_PROTOCOL_VERSIONS else MCP_PROTOCOL_VERSION,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "prompts": {"listChanged": False},
                    "resources": {"listChanged": False},
                    "extensions": {
                        apps_ui.EXTENSION_ID: {
                            "mimeTypes": [
                                apps_ui.MIME_TYPE,
                            ],
                        },
                    },
                },
                "serverInfo": {"name": "acta", "title": "Acta", "version": ACTA_MCP_VERSION},
                "instructions": SERVER_INSTRUCTIONS,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": [t.model_dump(exclude_none=True, by_alias=True) for t in TOOLS]},
        }

    if method == "tools/call":
        return await _call_tool(session, params, req_id)

    if method == "prompts/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"prompts": [p.model_dump(exclude_none=True, by_alias=True) for p in PROMPTS]},
        }

    if method == "prompts/get":
        try:
            result = await sync_to_async(get_prompt)(session.user, params.get("name"), params.get("arguments"))
        except ValueError as exc:
            return _error(req_id, -32602, str(exc))
        return {"jsonrpc": "2.0", "id": req_id, "result": result.model_dump(exclude_none=True, by_alias=True)}

    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": apps_ui.list_resources()}}

    if method == "resources/templates/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": []}}

    if method == "resources/read":
        try:
            result = apps_ui.read_resource(params.get("uri") or "")
        except ValueError as exc:
            return _error(req_id, -32002, str(exc))
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    return _error(req_id, -32601, f"Method not found: {method!r}")


async def _call_tool(session: AuthenticatedSession, params: dict, req_id: Any) -> dict:
    """Invoke one tool from CALLABLES."""
    name = params.get("name")
    arguments = params.get("arguments") or {}

    handler = CALLABLES.get(name)
    if handler is None:
        return _error(req_id, -32602, f"Unknown tool: {name!r}")

    # -32602 is "invalid params", which is what an argument the tool does
    # not declare is. Letting it through and ignoring it answered success
    # for work never done.
    try:
        reject_unknown_arguments(name, arguments)
    except ValueError as exc:
        return _error(req_id, -32602, str(exc))

    try:
        payload = await sync_to_async(handler)(session.user, arguments)
    except Exception as exc:
        # Surface tool errors as ``isError=True`` results per MCP spec
        # so the LLM can react (retry with different args, give up,
        # ask the user) instead of the whole transport failing.
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": str(exc)}],
                "isError": True,
            },
        }
    return _tool_result(req_id, payload)


def _tool_result(req_id: Any, payload: Any) -> dict:
    """Wrap a tool payload in MCP's ``CallToolResult`` shape."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "content": [
                {"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str)},
            ],
            "isError": False,
        },
    }


def _error(req_id: Any, code: int, message: str) -> dict:
    """Build a JSON-RPC error envelope."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }
