"""Endpoints for the PowerSync spike: token issuer and public key set."""

from django.conf import settings
from django.http import Http404, JsonResponse
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_GET

from rest_framework.response import Response
from rest_framework.views import APIView

from . import tokens


class SyncTokenView(APIView):
    """Hand the signed-in user a short-lived token for the sync service."""

    def get(self, request):
        """Issue a token for ``request.user``.

        Args:
            request: The DRF request; session or API-token authenticated.

        Returns:
            ``{"token", "expires_at", "endpoint"}``, where ``endpoint`` is the
            PowerSync URL the client connects to.

        Raises:
            Http404: If no signing key is configured.
        """
        if not tokens.is_enabled():
            raise Http404
        token, expires_at = tokens.issue_token(request.user)
        return Response(
            {
                "token": token,
                "expires_at": expires_at.isoformat(),
                "endpoint": settings.POWERSYNC_URL,
            },
        )


@require_GET
@cache_control(
    public=True,
    max_age=300,
)
def jwks_view(request):
    """Publish the public signing key for PowerSync to verify tokens with.

    Args:
        request: The HTTP request; no authentication, the document is public.

    Returns:
        The JWKS as JSON.

    Raises:
        Http404: If no signing key is configured.
    """
    if not tokens.is_enabled():
        raise Http404
    return JsonResponse(tokens.jwks())
