"""Root URL configuration for Acta."""

from django.conf import settings
from django.contrib import admin
from django.contrib.staticfiles.urls import staticfiles_urlpatterns
from django.urls import include, path, re_path

from apps.accounts.views import InviteAwareSignupView
from apps.mcp.oauth import authorization_server_metadata, protected_resource_metadata
from apps.mcp.views import mcp_http
from apps.web.url_scoping import workspace_scoped
from apps.web.urls import urlpatterns as web_urlpatterns
from apps.workspaces.sse import events as sse_events

api_v1_patterns = [
    path("", include("apps.workspaces.urls")),
    path("", include("apps.projects.urls")),
    path("", include("apps.labels.urls")),
    path("", include("apps.tasks.urls")),
    path("", include("apps.comments.urls")),
    path("", include("apps.activity.urls")),
    path("", include("apps.sync.urls")),
]

urlpatterns = [
    path("admin/", admin.site.urls),
    # Custom account routes (language switcher) come before allauth so
    # /accounts/set-language/ is owned by us. The signup view override
    # also lands here so the invite email pre-fills the form on GET
    # before allauth's plain SignupView would.
    path("accounts/", include("apps.accounts.urls", namespace="accounts")),
    path("accounts/signup/", InviteAwareSignupView.as_view(), name="account_signup"),
    path("accounts/", include("allauth.urls")),
    path("api/v1/", include((api_v1_patterns, "api_v1"))),
    # MCP HTTP transport — single endpoint, JSON-RPC over POST. See
    # apps/mcp/views.py for protocol notes; docs/mcp.md for client setup.
    path("mcp/", include("apps.mcp.urls", namespace="mcp")),
    # Same endpoint without the trailing slash. Not cosmetic: clients
    # normalise the configured URL and POST to ``/mcp``, where Django's
    # APPEND_SLASH answers 301 — and a 301 turns a POST into a GET, which
    # this endpoint rejects with 405. The handshake never happened. Serve
    # the slashless spelling directly instead of redirecting it.
    path("mcp", mcp_http, name="mcp_endpoint_noslash"),
    # OAuth discovery. These must sit at the site root — a client that
    # knows only the MCP endpoint URL finds everything else by fetching
    # ``/.well-known/…`` (RFC 9728 / RFC 8414). The second spelling with
    # the resource path appended is the variant some clients try first.
    path(
        ".well-known/oauth-protected-resource",
        protected_resource_metadata,
        name="oauth_protected_resource",
    ),
    path(
        ".well-known/oauth-protected-resource/mcp",
        protected_resource_metadata,
        name="oauth_protected_resource_mcp",
    ),
    path(
        ".well-known/oauth-authorization-server",
        authorization_server_metadata,
        name="oauth_authorization_server",
    ),
    path("telegram/", include("apps.telegram.urls", namespace="telegram")),
    path("integrations/github/", include("apps.github.urls", namespace="github")),
    # Real-time SSE — ONE stream per tab (ADR 0015). The client collects
    # every channel the page needs and asks for them together via repeated
    # ``?channel=`` params; ``WorkspaceChannelManager.can_read_channel``
    # authorises each one, so an unauthorised name in the querystring is
    # refused rather than trusted. django_eventstream's default channel
    # resolution already reads ``?channel=`` when the route carries no
    # ``format-channels`` kwarg. ``sse_events`` wraps the library view only
    # to release the database connection between chunks (ADR 0015,
    # amendment 2026-12-15).
    #
    # Why one stream: HTTP/1.1 allows only ~6 connections per host, and
    # until that amendment each stream also pinned a database connection.
    re_path(r"^events/stream$", sse_events),
    # Legacy single-channel routes, kept so a tab still running the previous
    # bundle keeps receiving events until it reloads. Remove once no client
    # opens them — they are not referenced by any template.
    # Real-time SSE — one stream per workspace. See ADR 0015. The
    # channel name is templated from the URL kwarg so a client
    # connecting to ``/events/workspace/3`` subscribes to the
    # ``workspace-3`` channel; broadcasting from the server uses
    # ``django_eventstream.send_event('workspace-3', ...)``.
    re_path(
        r"^events/workspace/(?P<workspace_id>\d+)$",
        sse_events,
        {"format-channels": ["workspace-{workspace_id}"]},
    ),
    # Per-user notification stream — the ``user-<id>`` channel only the
    # matching user may read (see ``WorkspaceChannelManager``). Carries
    # ``notification.created`` events for the live inbox badge + row.
    re_path(
        r"^events/user/(?P<user_id>\d+)$",
        sse_events,
        {"format-channels": ["user-{user_id}"]},
    ),
    path("", include("apps.web.urls", namespace="web")),
    # Canonical, workspace-scoped routes (ADR 0031):
    # ``/<workspace_slug>/projects/SER/2/``. Generated from the legacy
    # patterns above rather than written twice — see ``workspace_scoped``.
    #
    # Registered LAST on purpose. The workspace segment matches any single
    # path component, so mounting it earlier would swallow ``/projects/``
    # as the workspace named "projects". Reserved root slugs guard the
    # same collision from the other direction.
    path(
        "<slug:workspace>/",
        include((workspace_scoped(web_urlpatterns), "web_ws"), namespace="web_ws"),
    ),
]

if settings.DEBUG:
    urlpatterns += staticfiles_urlpatterns()
