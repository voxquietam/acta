"""MCP Apps: the views tools link to, served over both transports."""

from __future__ import annotations

import asyncio
import json
import re

from django.core.cache import cache
from django.test import Client

import pytest

from apps.accounts.models import ApiToken
from apps.accounts.tests.factories import UserFactory
from apps.mcp import apps_ui
from apps.mcp.server import build_server
from apps.mcp.tools import TOOLS

MCP_URL = "/mcp/"


@pytest.fixture(autouse=True)
def _clear_cache():
    """Keep the rate limiter's counts out of the other tests."""
    cache.clear()
    yield
    cache.clear()


def _rpc(client: Client, token: str, method: str, params: dict | None = None) -> dict:
    """POST one JSON-RPC call to the HTTP transport.

    Args:
        client: The Django test client.
        token: A plain API token.
        method: The JSON-RPC method.
        params: Its params.

    Returns:
        The parsed response envelope.
    """
    response = client.post(
        MCP_URL,
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Token {token}",
    )
    return response.json()


class TestViews:
    def test_every_view_is_self_contained(self):
        """No placeholder left, no network fetch the default CSP would block."""
        for uri in apps_ui.VIEWS:
            html = apps_ui.render(uri)
            assert "/*ACTA_" not in html
            assert "const Acta" in html
            assert "ui/initialize" in html
            assert not re.search(r"<(script|link)[^>]+(src|href)=", html)
            assert "innerHTML" not in html

    def test_the_linked_tools_point_at_existing_views(self):
        linked = {tool.name: (tool.meta or {}).get("ui", {}).get("resourceUri") for tool in TOOLS if tool.meta}
        assert linked == apps_ui.TOOL_VIEWS
        assert set(linked.values()) <= set(apps_ui.VIEWS)
        for tool in TOOLS:
            if tool.meta:
                assert tool.meta["ui/resourceUri"] == tool.meta["ui"]["resourceUri"]

    def test_unknown_uri_is_refused(self):
        with pytest.raises(ValueError):
            apps_ui.read_resource("ui://acta/nope.html")


@pytest.mark.django_db
class TestHttp:
    @pytest.fixture
    def token(self):
        """A plain API token for a fresh user."""
        _row, plain = ApiToken.generate(user=UserFactory(), name="apps")
        return plain

    def test_initialize_announces_resources_and_the_extension(self, client, token):
        caps = _rpc(client, token, "initialize", {"protocolVersion": "2025-11-25"})["result"]["capabilities"]
        assert "resources" in caps
        assert apps_ui.MIME_TYPE in caps["extensions"][apps_ui.EXTENSION_ID]["mimeTypes"]

    def test_tools_list_carries_the_view_link(self, client, token):
        tools = {row["name"]: row for row in _rpc(client, token, "tools/list")["result"]["tools"]}
        assert tools["acta_get"]["_meta"]["ui"]["resourceUri"] == "ui://acta/task.html"
        assert "_meta" not in tools["acta_task_save"]

    def test_resources_list_and_read(self, client, token):
        listed = _rpc(client, token, "resources/list")["result"]["resources"]
        assert {row["uri"] for row in listed} == set(apps_ui.VIEWS)
        assert all(row["mimeType"] == apps_ui.MIME_TYPE for row in listed)
        content = _rpc(client, token, "resources/read", {"uri": "ui://acta/proposal.html"})["result"]["contents"][0]
        assert content["mimeType"] == apps_ui.MIME_TYPE
        assert "Apply selected" in content["text"]
        assert "_meta" in content
        assert _rpc(client, token, "resources/templates/list")["result"] == {"resourceTemplates": []}

    def test_unknown_resource_is_an_error(self, client, token):
        body = _rpc(client, token, "resources/read", {"uri": "ui://acta/nope.html"})
        assert body["error"]["code"] == -32002

    def test_resources_need_a_token(self, client):
        response = client.post(
            MCP_URL,
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "resources/list"}),
            content_type="application/json",
        )
        assert response.status_code == 401


class TestStdio:
    def test_resources_are_registered(self):
        from mcp.types import ListResourcesRequest, ReadResourceRequest, ReadResourceRequestParams

        server = build_server()
        listed = asyncio.run(
            server.request_handlers[ListResourcesRequest](ListResourcesRequest(method="resources/list"))
        )
        assert {str(row.uri) for row in listed.root.resources} == set(apps_ui.VIEWS)
        read = asyncio.run(
            server.request_handlers[ReadResourceRequest](
                ReadResourceRequest(
                    method="resources/read",
                    params=ReadResourceRequestParams(uri="ui://acta/focus.html"),
                ),
            ),
        )
        content = read.root.contents[0]
        assert content.mimeType == apps_ui.MIME_TYPE
        assert "Do first" in content.text
        assert content.meta == apps_ui.resource_meta()
