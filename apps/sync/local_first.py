"""Server half of the local-first All Tasks prototype (S8, ADR 0042).

The browser keeps the user's workspaces in a local SQLite database that
PowerSync fills (ADR 0040). The task table of ADR 0039 then reads its rows
from that database instead of ``?panel=rows``. Everything here is what the
browser cannot derive from synced rows: who the user is, which workspace
the page shows, URL shapes, translated strings and the class names the
server-side lookup tables would have used.

The prototype is opt-in per browser: ``?beta=1`` on All Tasks sets a
cookie, ``?beta=0`` clears it. Without a signing key it never turns on.
"""

from django.templatetags.static import static
from django.urls import reverse
from django.utils.translation import gettext

from apps.projects.icons import ICON_COLOR_CLASSES
from apps.tasks.models import Task
from apps.web.task_rows import URL_NUMBER_PLACEHOLDER, build_payload

from . import tokens

#: Cookie that remembers the opt-in, so HTMX partials and filter swaps
#: (which drop the query string) stay on the same data source.
COOKIE_NAME = "acta_local_first"

#: Placeholders the client swaps for real values in URL templates. Both are
#: valid for the ``slug`` and ``str`` converters the routes use.
WORKSPACE_PLACEHOLDER = "ws-placeholder"
PREFIX_PLACEHOLDER = "PFXPLACEHOLDER"


def wants_local_first(request) -> bool:
    """Whether this request should render All Tasks from the local database.

    ``?beta=1`` / ``?beta=0`` win over the cookie, so the switch takes effect
    on the very request that flips it.

    Args:
        request: The active request.

    Returns:
        True when sync is configured and the browser opted in.
    """
    if not tokens.is_enabled():
        return False
    flag = request.GET.get("beta")
    if flag in ("0", "1"):
        return flag == "1"
    return request.COOKIES.get(COOKIE_NAME) == "1"


def persist_choice(request, response) -> None:
    """Store or clear the opt-in cookie when ``?beta=`` asks for it.

    Args:
        request: The active request.
        response: The response to set the cookie on.
    """
    flag = request.GET.get("beta")
    if flag == "1" and tokens.is_enabled():
        response.set_cookie(
            COOKIE_NAME,
            "1",
            max_age=60 * 60 * 24 * 365,
            samesite="Lax",
        )
    elif flag == "0":
        response.delete_cookie(COOKIE_NAME)


def client_config(request, workspace) -> dict:
    """Return what the local-first table needs besides the synced rows.

    The constant part of the rows payload (version, column order, month
    names, today, avatar URL) comes from :func:`build_payload` over an empty
    queryset, so it can never drift from what ``?panel=rows`` sends.

    Args:
        request: The active request; ``request.user`` is the viewer.
        workspace: The active workspace the page shows.

    Returns:
        A JSON-serialisable dict, read by ``static_src/js/local_first.js``.
    """
    base = build_payload(Task.objects.none())
    base.pop("rows")
    for lookup in ("users", "projects", "labels", "epics", "milestones", "cycles"):
        base.pop(lookup)
    task_url = reverse(
        "web_ws:task_detail",
        kwargs={
            "workspace": WORKSPACE_PLACEHOLDER,
            "slug_prefix": PREFIX_PLACEHOLDER,
            "number": URL_NUMBER_PLACEHOLDER,
        },
    )
    menu_url = reverse(
        "web:task_context_menu",
        kwargs={
            "slug_prefix": PREFIX_PLACEHOLDER,
            "number": URL_NUMBER_PLACEHOLDER,
        },
    )
    milestone_url = reverse(
        "web_ws:milestone_detail",
        kwargs={
            "workspace": WORKSPACE_PLACEHOLDER,
            "pk": URL_NUMBER_PLACEHOLDER,
        },
    )
    return {
        "payload": base,
        "userId": request.user.id,
        "workspaceId": workspace.id if workspace else None,
        "tokenUrl": reverse("api_v1:sync-token"),
        "logoutUrl": reverse("account_logout"),
        "workerUrl": static("local_first/worker/worker.js"),
        "urls": {
            "task": task_url,
            "menu": menu_url,
            "milestone": milestone_url,
            "workspace": WORKSPACE_PLACEHOLDER,
            "prefix": PREFIX_PLACEHOLDER,
        },
        "iconClasses": ICON_COLOR_CLASSES,
        "cycleName": gettext("Cycle %(number)s"),
    }
