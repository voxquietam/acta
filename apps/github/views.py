"""The GitHub webhook endpoint.

GitHub posts ``push`` and ``pull_request`` events here. The body is
checked against ``ACTA_GITHUB_WEBHOOK_SECRET`` (HMAC-SHA256, the
``X-Hub-Signature-256`` header) before anything is read; without a
configured secret the endpoint does not exist. ``?workspace=<slug>`` on
the URL keeps key lookups inside one workspace, for teams whose project
prefixes repeat across workspaces.
"""

from __future__ import annotations

import hashlib
import hmac
import json

from django.conf import settings
from django.http import Http404, HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .services import handle_pull_request, handle_push


def signature_ok(secret: str, body: bytes, header: str) -> bool:
    """Return whether ``header`` is GitHub's signature of ``body`` under ``secret``.

    Args:
        secret: The shared webhook secret.
        body: The raw request body.
        header: The ``X-Hub-Signature-256`` value, ``sha256=<hex>``.

    Returns:
        ``True`` when it matches.
    """
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header or "")


@csrf_exempt
@require_POST
def github_webhook(request: HttpRequest) -> JsonResponse:
    """Receive one GitHub webhook delivery.

    Args:
        request: The delivery.

    Returns:
        ``200`` with what was linked and moved, ``202`` for events that are
        not handled, ``401`` on a bad signature, ``400`` on a bad body.

    Raises:
        Http404: When no webhook secret is configured.
    """
    secret = getattr(settings, "ACTA_GITHUB_WEBHOOK_SECRET", "")
    if not secret:
        raise Http404
    if not signature_ok(secret, request.body, request.headers.get("X-Hub-Signature-256", "")):
        return JsonResponse({"error": "bad signature"}, status=401)
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "body is not JSON"}, status=400)
    event = request.headers.get("X-GitHub-Event", "")
    workspace = request.GET.get("workspace") or None
    if event == "push":
        return JsonResponse(handle_push(payload, workspace))
    if event == "pull_request":
        return JsonResponse(handle_pull_request(payload, workspace))
    return JsonResponse({"ignored": event or "unknown event"}, status=202)
